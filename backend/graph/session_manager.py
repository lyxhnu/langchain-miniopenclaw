"""Agent 会话存储层。用 SQLite 保存活动消息、页面引用、工具记录和历史归档。"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator


class SessionNotFound(LookupError):
    """指定会话不存在或已删除。"""


class SessionBusy(RuntimeError):
    """写锁等待超时，调用方可稍后重试。"""


class SessionConflict(RuntimeError):
    """压缩所基于的会话快照已经过期。"""


@dataclass(frozen=True)
class CompressionSnapshot:
    """压缩开始时的一致快照，供模型调用完成后比较版本。"""

    revision: int
    messages: list[dict[str, Any]]


def _is_busy(exc: sqlite3.OperationalError) -> bool:
    """识别 SQLite 写锁冲突，兼容项目使用的 Python 3.10。"""
    detail = str(exc).lower()
    return "locked" in detail or "busy" in detail


class SessionManager:
    def __init__(self, base_dir: Path) -> None:
        """按应用目录定位数据库并在首次启动时建表。"""
        self.db_path = base_dir / "storage" / "sessions.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            self._enable_wal(db)
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                schema = Path(__file__).with_name("session_schema.sql").read_text(encoding="utf-8")
                db.executescript(f"BEGIN IMMEDIATE;\n{schema}\nCOMMIT;")
            elif version == 1:
                # 写锁内重查版本，多个服务进程启动时只迁移一次。
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("PRAGMA user_version").fetchone()[0] == 1:
                        db.execute("ALTER TABLE messages ADD COLUMN business_route_json TEXT")
                        db.execute("PRAGMA user_version = 2")
            elif version != 2:
                raise RuntimeError(f"不支持的会话数据库版本 {version}")

    @staticmethod
    def _enable_wal(db: sqlite3.Connection) -> None:
        """多个进程同时首次打开数据库时，短暂等待占用日志模式的连接。"""
        deadline = time.monotonic() + 5
        while True:
            try:
                mode = db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
            else:
                if mode != "wal":
                    raise RuntimeError(f"无法为会话数据库启用 WAL，当前日志模式为 {mode}")
                return

    def _connect(self) -> sqlite3.Connection:
        """在本次执行线程建立连接，开启外键并等待短时写锁。"""
        db = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """用短事务维护一致读和原子写，结束时关闭本次连接。"""
        try:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        except sqlite3.OperationalError as exc:
            if _is_busy(exc):
                raise SessionBusy("会话数据库繁忙，请稍后重试。") from exc
            raise

    @staticmethod
    def _session(db: sqlite3.Connection, session_id: str) -> sqlite3.Row:
        """在当前事务中读取会话行。"""
        row = db.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            raise SessionNotFound("会话不存在，请新建会话。")
        return row

    @staticmethod
    def _record(row: sqlite3.Row, messages: list[dict[str, Any]]) -> dict[str, Any]:
        """恢复页面和 Agent 共用的会话结构。"""
        record = {key: row[key] for key in ("id", "title", "scenario", "created_at", "updated_at", "compressed_context")}
        return dict(record, messages=messages)

    @staticmethod
    def _message(row: sqlite3.Row) -> dict[str, Any]:
        """把存储列解码回消息字段，供 SSE 后的历史回放复用。"""
        message = {"role": row["role"], "content": row["content"]}
        for name in ("tool_calls", "page_reference", "business_route"):
            raw = row[name + "_json"]
            if raw is not None:
                message[name] = json.loads(raw)
        return message

    def create_session(self, title: str = "新会话") -> dict[str, Any]:
        """创建空会话，首问到达后再绑定场景。"""
        session_id, now = uuid.uuid4().hex, time.time()
        with self._transaction(write=True) as db:
            db.execute("INSERT INTO sessions(id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                       (session_id, title, now, now))
            return self._record(self._session(db, session_id), [])

    def list_sessions(self) -> list[dict[str, Any]]:
        """按更新时间查询侧栏列表，用消息索引统计活动消息条数。"""
        with self._transaction() as db:
            rows = db.execute("""
                SELECT s.id, s.title, s.created_at, s.updated_at,
                    (SELECT COUNT(*) FROM messages WHERE session_id = s.id) AS message_count
                FROM sessions AS s
                ORDER BY s.updated_at DESC, s.id
            """).fetchall()
        return [dict(row) for row in rows]

    def _load_record(self, db: sqlite3.Connection, session_id: str) -> dict[str, Any]:
        """在同一事务中读取会话元数据、摘要与按序消息。"""
        row = self._session(db, session_id)
        messages = db.execute("SELECT * FROM messages WHERE session_id = ? ORDER BY seq", (session_id,))
        return self._record(row, [self._message(item) for item in messages])

    def load_session_record(self, session_id: str) -> dict[str, Any]:
        """返回会话元数据和消息的一致读快照。"""
        with self._transaction() as db:
            return self._load_record(db, session_id)

    def bind_scenario(self, record: dict[str, Any], scenario: str) -> None:
        """只允许首次绑定；并发请求采用数据库中已选定的场景。"""
        if record["scenario"] is not None:
            return
        with self._transaction(write=True) as db:
            changed = db.execute("""
                UPDATE sessions SET scenario = ?, updated_at = ?, revision = revision + 1
                WHERE id = ? AND scenario IS NULL
            """, (scenario, time.time(), record["id"]))
            if changed.rowcount:
                record["scenario"] = scenario
            else:
                record["scenario"] = self._session(db, record["id"])["scenario"]

    def load_session(self, session_id: str) -> list[dict[str, Any]]:
        """返回原始活动消息列表，包含工具记录与卡片引用。"""
        return self.load_session_record(session_id)["messages"]

    def load_session_for_agent(self, session_id: str, *, record: dict[str, Any] | None = None) -> list[dict[str, str]]:
        """将压缩摘要和相邻助手文本合并成模型可用的历史消息。"""
        if record is None:
            record = self.load_session_record(session_id)
        merged: list[dict[str, str]] = []

        compressed_context = record.get("compressed_context", "").strip()
        if compressed_context:
            merged.append(
                {
                    "role": "assistant",
                    "content": f"[以下是之前对话的摘要]\n{compressed_context}",
                }
            )

        for message in record.get("messages", []):
            role = message.get("role", "")
            content = str(message.get("content", "") or "")
            if role == "assistant" and merged and merged[-1]["role"] == "assistant":
                if content:
                    if merged[-1]["content"]:
                        merged[-1]["content"] += "\n\n" + content
                    else:
                        merged[-1]["content"] = content
                continue

            merged.append({"role": role, "content": content})

        return [item for item in merged if item["role"] in {"user", "assistant"}]

    def _append_messages(self, session_id: str, messages: list[dict[str, Any]], turn_id: str) -> bool:
        """在同一写锁内分配序号、写消息和推进版本，已提交批次可重复调用。"""
        with self._transaction(write=True) as db:
            row = self._session(db, session_id)
            if db.execute("SELECT 1 FROM messages WHERE session_id = ? AND turn_id = ? LIMIT 1",
                          (session_id, turn_id)).fetchone():
                return False
            start = row["next_seq"]
            for offset, message in enumerate(messages):
                args = [session_id, start + offset, message["role"], message["content"]]
                for name in ("tool_calls", "page_reference", "business_route"):
                    value = message.get(name)
                    args.append(json.dumps(value, ensure_ascii=False) if value is not None else None)
                db.execute("""
                    INSERT INTO messages(session_id, seq, role, content, tool_calls_json,
                                         page_reference_json, business_route_json, turn_id, turn_seq)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (*args, turn_id, offset))
            db.execute("""
                UPDATE sessions SET next_seq = ?, updated_at = ?, revision = revision + 1 WHERE id = ?
            """, (start + len(messages), time.time(), session_id))
        return start == 0

    def save_turn(self, session_id: str, user_content: str, assistant_segments: list[dict[str, Any]],
                  turn_id: str, *, page_reference: dict[str, Any] | None = None,
                  business_route: dict[str, str] | None = None) -> bool:
        """原子提交整轮消息，返回是否为此会话首次提交。"""
        user = {"role": "user", "content": user_content}
        if page_reference is not None:
            user["page_reference"] = page_reference
        if business_route is not None:
            user["business_route"] = business_route
        replies = [dict(role="assistant", content=segment["content"], tool_calls=segment.get("tool_calls") or None)
                   for segment in assistant_segments]
        return self._append_messages(session_id, [user, *replies], turn_id)

    def save_message(self, session_id: str, role: str, content: str,
                     tool_calls: list[dict[str, Any]] | None = None,
                     page_reference: dict[str, Any] | None = None) -> dict[str, Any]:
        """追加一条消息，保持原消息结构供已有调用方使用。"""
        message: dict[str, Any] = {"role": role, "content": content}
        if page_reference is not None:
            message["page_reference"] = page_reference
        if tool_calls:
            message["tool_calls"] = tool_calls
        self._append_messages(session_id, [message], uuid.uuid4().hex)
        return message

    def get_history(self, session_id: str) -> dict[str, Any]:
        """供前端读取完整会话和原始工具回包。"""
        return self.load_session_record(session_id)

    def rename_session(self, session_id: str, title: str) -> dict[str, Any]:
        """更新标题和版本，并返回与该次改名一致的会话记录。"""
        with self._transaction(write=True) as db:
            db.execute("""
                UPDATE sessions SET title = ?, updated_at = ?, revision = revision + 1 WHERE id = ?
            """, (title.strip() or "新会话", time.time(), session_id))
            return self._load_record(db, session_id)

    def set_title(self, session_id: str, title: str) -> dict[str, Any]:
        """沿用改名路径保存自动生成的标题。"""
        return self.rename_session(session_id, title)

    def delete_session(self, session_id: str) -> None:
        """删除活动会话及其活动消息，归档按原主键保留。"""
        with self._transaction(write=True) as db:
            db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    def prepare_compression(self, session_id: str) -> CompressionSnapshot:
        """取得选定消息前缀和会话版本，随后释放连接再调用模型。"""
        with self._transaction() as db:
            revision = self._session(db, session_id)["revision"]
            count = db.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,)).fetchone()[0]
            if count < 4:
                return CompressionSnapshot(revision, [])
            rows = db.execute("SELECT * FROM messages WHERE session_id = ? ORDER BY seq LIMIT ?",
                              (session_id, max(4, count // 2)))
            return CompressionSnapshot(revision, [self._message(row) for row in rows])

    def compress_history(self, session_id: str, summary: str, n_messages: int,
                         *, expected_revision: int | None = None) -> dict[str, int]:
        """版本匹配时原子归档消息、追加摘要并删除活动前缀。"""
        with self._transaction(write=True) as db:
            row = self._session(db, session_id)
            if expected_revision is not None and row["revision"] != expected_revision:
                raise SessionConflict("会话在生成摘要期间已更新，请刷新后重新压缩。")
            rows = db.execute("SELECT * FROM messages WHERE session_id = ? ORDER BY seq LIMIT ?",
                              (session_id, max(n_messages, 0))).fetchall()
            if rows:
                now = time.time()
                archive = [self._message(item) for item in rows]
                db.execute("INSERT INTO session_archives(session_id, archived_at, messages_json) VALUES (?, ?, ?)",
                           (session_id, now, json.dumps(archive, ensure_ascii=False)))
                db.execute("DELETE FROM messages WHERE session_id = ? AND seq <= ?", (session_id, rows[-1]["seq"]))
                previous = row["compressed_context"].strip()
                append = f"{previous}\n---\n{summary.strip()}" if previous else summary.strip()
                db.execute("""
                    UPDATE sessions SET compressed_context = ?, updated_at = ?, revision = revision + 1 WHERE id = ?
                """, (append, now, session_id))
            remaining = db.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,)).fetchone()[0]
        return {"archived_count": len(rows), "remaining_count": remaining}

    def get_compressed_context(self, session_id: str) -> str:
        """读取独立保存的累计摘要。"""
        with self._transaction() as db:
            return self._session(db, session_id)["compressed_context"]
