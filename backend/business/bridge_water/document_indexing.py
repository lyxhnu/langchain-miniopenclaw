"""Agent 知识接入层。将一次已归档的 PDF 加载、切分、编码并核验 Milvus 的可见片段。"""
import hashlib
import json
from pathlib import Path

from filelock import FileLock

from .archive_loader import load_document
from .document_chunks import write_chunks
from .document_embeddings import artifact_directory, bailian_client, build_index
from .document_vector_store import COLLECTION, import_artifacts, open_store
from .repository import find_archived_document

BACKEND = Path(__file__).resolve().parents[2]


def cache_directory(doc):
    """优先续用当前尝试的持久缓存，其次复用与归档匹配的教学产物。"""
    document_id = doc["id"]
    current = BACKEND / "storage" / "document-index" / str(document_id) / f"attempt-{doc['parse_attempt']}"
    if current.is_dir():
        return current

    root = BACKEND / "tmp" / f"document-{document_id}"
    fallback = None
    for manifest in sorted(root.glob("*/volumes.json"), reverse=True):
        source = manifest.parent
        if not (source / "pages.jsonl").is_file():
            continue
        try:
            meta = json.loads(manifest.read_text(encoding="utf-8"))
            if (not isinstance(meta, dict) or meta.get("batchId") != doc["mineru_batch_id"]
                    or meta.get("sourceSha256") != doc["sha256"]):
                continue
            fingerprint = hashlib.sha256((source / "chunks.jsonl").read_bytes()).hexdigest()
        except (OSError, ValueError):
            continue
        target = artifact_directory(source, fingerprint)
        if (target / "index.json").is_file() and (target / "vectors.npy").is_file():
            return source
        if fallback is None:
            fallback = source
    return fallback or current


def index_document(document_id, attempt, progress):
    """执行已领取版本并返回可见片段数、指纹；progress 在各阶段及已落盘批次后回传。"""
    doc = find_archived_document(document_id)
    if (not doc or doc["parse_attempt"] != attempt or doc["upload_status"] != "READY"
            or doc["parse_status"] != "SUCCEEDED" or not doc["result_key"]):
        raise ValueError("文档缺少匹配的成功归档")
    source = cache_directory(doc)
    source.parent.mkdir(parents=True, exist_ok=True)
    # 同一台机器上重复投递也只生成一份本地缓存，进程退出时文件锁自动释放。
    with FileLock(str(source) + ".lock", timeout=45):
        if not source.exists():
            load_document(document_id, source, expected_attempt=attempt)
        progress("SPLITTING", 0, 0)
        chunks = source / "chunks.jsonl"
        if not chunks.exists():
            write_chunks(source)
        raw = chunks.read_bytes()
        rows = [json.loads(line) for line in raw.splitlines()]
        if not rows or any(row["document_id"] != document_id or row["source_sha256"] != doc["sha256"] for row in rows):
            raise ValueError("片段来源与归档原件不匹配")
        fingerprint = hashlib.sha256(raw).hexdigest()
        total = len(rows)
        progress("EMBEDDING", 0, total)
        target = artifact_directory(source, fingerprint)
        if not target.is_dir():
            with bailian_client() as api:
                build_index(api, source, rows, fingerprint, on_progress=lambda n, size: progress("EMBEDDING", n, size))
        progress("EMBEDDING", total, total)
        progress("WRITING", 0, total)
        with open_store() as store:
            written = import_artifacts(store, source, on_progress=lambda n, size: progress("WRITING", n, size))
            visible = store.query(COLLECTION, filter=f'document_id == {document_id} and chunks_sha256 == "{fingerprint}"',
                                  output_fields=["count(*)"], consistency_level="Strong", timeout=30)
            if written != total or visible[0]["count(*)"] != total:
                raise RuntimeError("Milvus 可见行数与归档片段数不一致")
        return total, fingerprint
