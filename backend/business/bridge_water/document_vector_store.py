"""Agent 知识检索层。准备 Milvus 集合，将已有百炼向量和条款出处入库，供跨文档检索。"""
import argparse
import hashlib
import json
import logging
import os
import sys
from contextlib import contextmanager
from pathlib import Path

import numpy as np
from pymilvus import DataType, MilvusClient, MilvusException

# 支持在 IDEA 中直接右键运行此文件，也支持 FastAPI 按业务包导入。
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from business.bridge_water.document_embeddings import DIMENSION, MODEL, artifact_directory, bailian_client, encode
from business.bridge_water.repository import is_configured, searchable_document_ids
from config import get_settings

COLLECTION = "pdf_chunks_bailian_v4_1024"
INDEX = "idx_embedding_cosine"
FIELD_TYPES = {
    "chunk_id": (DataType.VARCHAR, {"max_length": 192, "is_primary": True}),
    "document_id": (DataType.INT64, {}),
    "source_sha256": (DataType.VARCHAR, {"max_length": 64}),
    "chunks_sha256": (DataType.VARCHAR, {"max_length": 64}),
    "embedding": (DataType.FLOAT_VECTOR, {"dim": DIMENSION}),
    "text": (DataType.VARCHAR, {"max_length": 4096}),
    "context": (DataType.VARCHAR, {"max_length": 2048}),
    "clause": (DataType.VARCHAR, {"max_length": 64, "nullable": True}),
    "item": (DataType.VARCHAR, {"max_length": 32, "nullable": True}),
    "commentary": (DataType.BOOL, {}),
    "pdf_page": (DataType.INT32, {}),
    "data_id": (DataType.VARCHAR, {"max_length": 64}),
    "volume_page": (DataType.INT32, {}),
    "context_pdf_page": (DataType.INT32, {"nullable": True}),
    "context_data_id": (DataType.VARCHAR, {"max_length": 64, "nullable": True}),
    "context_volume_page": (DataType.INT32, {"nullable": True}),
}
SOURCE_FIELDS = [name for name in FIELD_TYPES if name not in ("embedding", "chunks_sha256")]


def check_schema(description):
    """校验 Milvus 集合字段结构。

    参数 description 是 Milvus 返回的集合描述。字段类型、主键或约束不兼容时抛出 ValueError。
    """
    fields = {field["name"]: field for field in description["fields"]}
    if set(fields) != set(FIELD_TYPES) or description["auto_id"] or description["enable_dynamic_field"]:
        raise ValueError(f"{COLLECTION} 的字段清单或主键设置与项目不兼容")
    for name, (datatype, options) in FIELD_TYPES.items():
        field = fields[name]
        if (field["type"] != datatype or
                any(bool(field.get(key)) != options.get(key, False) for key in ("is_primary", "nullable")) or
                any(int(field["params"].get(key, 0)) != options[key] for key in ("dim", "max_length") if key in options)):
            raise ValueError(f"{COLLECTION}.{name} 的类型、容量或约束不兼容")


def ensure_collection(client):
    """准备 Milvus 片段集合和向量索引。

    参数 client 是已切换到目标库的 Milvus 客户端。创建或校验集合与 FLAT 余弦索引后加载集合。
    """
    if not client.has_collection(COLLECTION, timeout=10):
        schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
        for name, (datatype, options) in FIELD_TYPES.items():
            schema.add_field(name, datatype, **options)
        try:
            client.create_collection(COLLECTION, schema=schema, timeout=30)
        except MilvusException:
            # 多 worker 同时首次启动时，接受另一进程刚建成的集合，随后仍校验结构。
            if not client.has_collection(COLLECTION, timeout=10):
                raise
    check_schema(client.describe_collection(COLLECTION, timeout=10))
    if INDEX not in client.list_indexes(COLLECTION, timeout=10):
        params = client.prepare_index_params()
        params.add_index("embedding", index_name=INDEX, index_type="FLAT", metric_type="COSINE")
        try:
            client.create_index(COLLECTION, params, timeout=60)
        except MilvusException:
            if INDEX not in client.list_indexes(COLLECTION, timeout=10):
                raise
    index = client.describe_index(COLLECTION, INDEX, timeout=10)
    if (index["field_name"], index["index_type"], index["metric_type"]) != ("embedding", "FLAT", "COSINE"):
        raise ValueError(f"{INDEX} 的向量字段或检索度量与项目不兼容")
    client.load_collection(COLLECTION, timeout=60)


@contextmanager
def open_store():
    """打开并准备 Milvus 业务库。

    从环境配置取得库名和连接信息。必要时创建数据库，准备好集合后交出客户端。
    供 with 语句使用，退出时关闭客户端。
    """
    get_settings()
    database = os.environ.get("MILVUS_DATABASE", "bridge_rag_dev")
    client = MilvusClient(uri=os.environ.get("MILVUS_URI", "http://127.0.0.1:19530"),
                          token=os.environ.get("MILVUS_TOKEN", ""), timeout=5)
    try:
        if database not in client.list_databases(timeout=10):
            try:
                client.create_database(database, timeout=15)
            except MilvusException:
                if database not in client.list_databases(timeout=10):
                    raise
        client.use_database(database, timeout=10)
        ensure_collection(client)
        yield client
    finally:
        client.close()


def initialize_store():
    """在 FastAPI 启动时初始化 Milvus。

    调用 open_store 准备数据库、集合和索引。向量服务不可用时记录告警。
    """
    logger = logging.getLogger("uvicorn.error")
    try:
        with open_store():
            logger.info("Milvus 就绪：%s / %s", os.getenv("MILVUS_DATABASE", "bridge_rag_dev"), COLLECTION)
    except (MilvusException, ValueError) as exc:
        logger.warning("Milvus 初始化失败，文档检索暂不可用：%s", exc)


def read_artifacts(source):
    """读取并校验本地向量化产物。

    参数 source 是包含 chunks.jsonl 及其向量目录的路径。
    核对模型、片段指纹、向量矩阵与字段映射，返回 (片段列表, 向量矩阵, 片段指纹)。
    """
    raw = (source / "chunks.jsonl").read_bytes()
    fingerprint = hashlib.sha256(raw).hexdigest()
    folder = artifact_directory(source, fingerprint)
    meta = json.loads((folder / "index.json").read_text(encoding="utf-8"))
    if (meta["provider"], meta["model"], meta["dimension"], meta["chunks_sha256"]) != (
            "bailian", MODEL, DIMENSION, fingerprint):
        raise ValueError("百炼模型、维度或片段文件指纹与索引不符")
    rows = [json.loads(line) for line in raw.splitlines()]
    ids = [row["chunk_id"] for row in rows]
    if not rows or ids != meta["chunk_ids"] or len(set(ids)) != len(ids):
        raise ValueError("片段为空、ID 重复或向量行序不符")
    vectors = np.load(folder / "vectors.npy", mmap_mode="r", allow_pickle=False)
    if (vectors.shape != (len(rows), DIMENSION) or vectors.dtype != np.float32 or
            not np.isfinite(vectors).all() or not np.allclose(np.linalg.norm(vectors, axis=1), 1, atol=1e-4)):
        raise ValueError("向量形状、类型或归一化校验失败")
    for row in rows:
        for name in SOURCE_FIELDS:
            value = row[name]
            datatype, options = FIELD_TYPES[name]
            if value is None and options.get("nullable"):
                continue
            if datatype == DataType.VARCHAR:
                valid = isinstance(value, str) and len(value.encode("utf-8")) <= options["max_length"]
            elif datatype == DataType.BOOL:
                valid = type(value) is bool
            else:
                bits = 31 if datatype == DataType.INT32 else 63
                valid = type(value) is int and -(1 << bits) <= value < (1 << bits)
            if not valid:
                raise ValueError(f"片段字段 {name} 的值不符合 Milvus 定义")
    if len({(row["document_id"], row["source_sha256"]) for row in rows}) != 1:
        raise ValueError("同一份产物内出现多个文档或原件版本")
    return rows, vectors, fingerprint


def import_artifacts(client, source, *, on_progress=None):
    """将已生成的向量与条款按片段主键写入 Milvus。

    参数 client 是 Milvus 客户端，source 是本地产物目录。
    可选 on_progress 在每批成功后接收 (累计写入数, 总片段数)。返回本次写入的总片段数。
    """
    rows, vectors, fingerprint = read_artifacts(source)
    # 手动导入可重放同一版本；新版切分需单独切换，避免旧子项在库中残留。
    document_id = rows[0]["document_id"]
    previous = client.query(COLLECTION, filter=f'document_id == {document_id} and chunks_sha256 != "{fingerprint}"',
                            output_fields=["chunks_sha256"], limit=1, consistency_level="Strong", timeout=10)
    if previous:
        raise ValueError(f"文档 {document_id} 已有另一版片段，请核对索引版本后再导入")
    for start in range(0, len(rows), 256):
        batch = []
        for i in range(start, min(start + 256, len(rows))):
            entity = {name: rows[i][name] for name in SOURCE_FIELDS}
            entity.update(chunks_sha256=fingerprint, embedding=vectors[i])
            batch.append(entity)
        result = client.upsert(COLLECTION, batch, timeout=45)
        if result["upsert_count"] != len(batch):
            raise RuntimeError(f"第 {start + 1} 行开始的批次未完整写入")
        if on_progress:
            on_progress(start + len(batch), len(rows))
    return len(rows)


def search_chunks(client, question, *, document_id=None, limit=3):
    """执行 Dense 文本查询。

    参数 client 是 Milvus 客户端，question 是要编码的检索文本，document_id 可限定单份文档。
    用已发布文档状态过滤候选，返回最多 limit 条 (片段, 余弦分数)。
    """
    if not question.strip():
        raise ValueError("检索问题为空")
    if document_id is not None and type(document_id) is not int:
        raise ValueError("document_id 需要整数")
    get_settings()
    published = searchable_document_ids(document_id) if is_configured() else None
    if published == []:
        return []
    with bailian_client() as api:
        query, _ = encode(api, [question], "query")
    return search_vector(client, query[0], document_id=document_id, limit=limit, published=published)


def search_vector(client, vector, *, document_id=None, limit=3, published=None, scope=""):
    """用已有查询向量搜索 Milvus。

    参数 client 是 Milvus 客户端，vector 是查询向量，limit 限定返回数量。
    document_id、published 和 scope 用于限定文档或指定业务过滤表达式。
    返回按余弦相似度排序的 (片段, 分数)，片段保留条号、正文页码和父条页码。
    """
    if document_id is not None and type(document_id) is not int:
        raise ValueError("document_id 需要整数")
    where = "" if document_id is None else f"document_id == {document_id}"
    if published is not None:
        where = "document_id in [" + ",".join(str(int(i)) for i in published) + "]"
    if scope:
        where = f"({where}) and ({scope})" if where else scope
    hits = client.search(COLLECTION, data=[vector], anns_field="embedding", limit=limit,
                         filter=where,
                         output_fields=SOURCE_FIELDS, search_params={"metric_type": "COSINE"},
                         consistency_level="Strong", timeout=30)
    return [(hit["entity"], float(hit["distance"])) for hit in hits[0]]


def main():
    """运行 Milvus 导入与检索示例。

    命令支持 import、search 和 demo。默认 demo 会导入配置的本地文档产物并检索示例问题。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", default="demo", choices=("import", "search", "demo"))
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[2] /
                        "tmp/document-10/20261130-152819-412426")
    parser.add_argument("--question", default="沉井采用吸泥吹砂下沉时，井内外水位和向井内补水有什么要求？")
    parser.add_argument("--document-id", type=int, help="可选，仅检索指定文档")
    args = parser.parse_args()
    with open_store() as client:
        if args.action in ("import", "demo"):
            print(f"已写入 {import_artifacts(client, args.source)} 个片段")
        if args.action in ("search", "demo"):
            for row, score in search_chunks(client, args.question, document_id=args.document_id):
                print(f"{score:.4f} 文档 {row['document_id']} 条 {row['clause']} 项 {row['item']} "
                      f"原 PDF 第 {row['pdf_page']} 页，父条页 {row['context_pdf_page']}\n{row['text']}")


if __name__ == "__main__":
    main()
