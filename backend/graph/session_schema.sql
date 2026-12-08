-- Agent 会话存储层。字段注释随 SQLite 初始化脚本维护。
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY NOT NULL,                    -- 会话 UUID，供聊天、历史和侧栏定位。
    title TEXT NOT NULL,                            -- 侧栏显示的会话标题。
    scenario TEXT,                                  -- 首轮绑定的场景，如 bridge_water；空值表示尚未绑定。
    compressed_context TEXT NOT NULL DEFAULT '',    -- 历次压缩累计生成的上下文摘要。
    created_at REAL NOT NULL,                       -- 会话创建时的 Unix 秒时间戳。
    updated_at REAL NOT NULL,                       -- 会话最近更新的 Unix 秒时间戳，用于侧栏排序。
    next_seq INTEGER NOT NULL DEFAULT 0,             -- 下一条活动消息的逻辑序号，压缩后仍递增。
    revision INTEGER NOT NULL DEFAULT 0              -- 会话变更版本，用于识别过期的压缩快照。
);
CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions(updated_at DESC, id);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,                         -- SQLite 分配的内部行标识。
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE, -- 所属活动会话主键。
    seq INTEGER NOT NULL,                           -- 会话内递增序号，历史按此排序。
    role TEXT NOT NULL,                             -- 消息角色，例如 user 或 assistant。
    content TEXT NOT NULL,                          -- 用户原话或助手正文，支持 Markdown 文本。
    tool_calls_json TEXT,                           -- 工具调用列表的 JSON，含输入、回包及条款引证。
    page_reference_json TEXT,                       -- 本轮核对的井号、页码、卡片编号及预警主键。
    business_route_json TEXT,                       -- 工程助手本轮选择的业务和分类来源，记录在用户消息。
    turn_id TEXT NOT NULL,                          -- 一次写入批次的 UUID；同轮各消息共享此值。
    turn_seq INTEGER NOT NULL,                      -- 轮内位置，用户消息为 0，助手片段顺序递增。
    UNIQUE (session_id, seq),
    UNIQUE (session_id, turn_id, turn_seq)
);

-- 历史归档独立保留，活动会话删除后仍可按原会话 ID 核查。
CREATE TABLE IF NOT EXISTS session_archives (
    id INTEGER PRIMARY KEY,                         -- SQLite 分配的归档批次主键。
    session_id TEXT NOT NULL,                       -- 被压缩的原会话 UUID。
    archived_at REAL NOT NULL,                      -- 归档提交时的 Unix 秒时间戳。
    messages_json TEXT NOT NULL                     -- 归档消息列表 JSON，按原顺序保存回包和页面引用。
);
CREATE INDEX IF NOT EXISTS idx_archives_session ON session_archives(session_id, archived_at);

PRAGMA user_version = 2;
