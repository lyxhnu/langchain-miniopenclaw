"""Agent 知识表示层。调用阿里百炼编码条款与问题，按向量行号回查片段、条款和原件页。"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import numpy as np
from filelock import FileLock

# IDEA 直接运行文件时也从同一 backend 加载配置和业务模块。
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from business.bridge_water.document_chunks import source_directory, write_chunks
from config import get_settings

MODEL = "text-embedding-v4"
DIMENSION = 1024
BATCH_SIZE = 10
API_PATH = "/api/v1/services/embeddings/text-embedding/text-embedding"


def artifact_directory(source, fingerprint):
    """计算片段版本对应的向量产物目录。

    参数 source 是文档产物目录，fingerprint 是片段文件的 SHA-256。
    返回包含模型、维度和指纹的目录路径。
    """
    return source / f"bailian-{MODEL}-{DIMENSION}-v1-{fingerprint}"


def bailian_client():
    """创建阿里百炼向量化客户端。

    读取并校验当前模型、服务地址及凭证，返回可用 with 管理连接的 HTTP 客户端。
    """
    settings = get_settings()
    if settings.embedding_provider != "bailian" or settings.embedding_model != MODEL:
        raise ValueError("请在 backend/.env 配置 EMBEDDING_PROVIDER=bailian 和 EMBEDDING_MODEL=text-embedding-v4")
    if not settings.embedding_api_key:
        raise ValueError("请在 backend/.env 填写 DASHSCOPE_API_KEY 或 EMBEDDING_API_KEY")
    url = urlsplit(settings.embedding_base_url)
    host = url.hostname or ""
    if url.scheme != "https" or not (host.endswith(".maas.aliyuncs.com") or
                                     host in {"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com",
                                              "dashscope-us.aliyuncs.com"}):
        raise ValueError("请将 EMBEDDING_BASE_URL 设置为百炼业务空间的 HTTPS 地址")
    return httpx.Client(base_url=f"https://{host}", timeout=45,
                        headers={"Authorization": f"Bearer {settings.embedding_api_key}"})


def encode(client, texts, text_type):
    """将条款或查询文本编码为 Dense 向量。

    参数 client 是百炼 HTTP 客户端，texts 是一批待编码文本。
    text_type 取 document 或 query。返回按输入次序排列的归一化矩阵和本次计量的 Token 数。
    """
    payload = {"model": MODEL, "input": {"texts": texts},
               "parameters": {"dimension": DIMENSION, "text_type": text_type, "output_type": "dense"}}
    for attempt in range(3):
        response = client.post(API_PATH, json=payload)
        if response.status_code not in (429, 500, 502, 503, 504) or attempt == 2:
            break
        time.sleep(2 ** attempt)
    response.raise_for_status()
    body = response.json()
    # 原生 HTTP 使用 output.embeddings / text_index，部分业务空间也返回 index。
    items = body.get("output", body)["embeddings"]
    positions = [entry.get("text_index", entry.get("index")) for entry in items]
    if any(type(i) is not int for i in positions) or sorted(positions) != list(range(len(texts))):
        raise ValueError("百炼返回的输入序号缺失或重复")
    values = np.asarray([entry["embedding"] for entry in items], dtype=np.float32)
    if values.shape != (len(texts), DIMENSION) or not np.isfinite(values).all():
        raise ValueError("百炼返回的向量维数或数值异常")
    norms = np.linalg.norm(values, axis=1, keepdims=True)
    if np.any(norms == 0) or not np.isfinite(norms).all():
        raise ValueError("百炼返回的向量无法归一化")
    return (values / norms)[np.argsort(positions)], body["usage"]["total_tokens"]


def build_index(client, source, rows, fingerprint, *, on_progress=None):
    """构建并发布本地文档向量矩阵。

    参数 client 是百炼客户端，source 是产物目录，rows 是当前版本的切片列表，fingerprint 为切片指纹。
    分批编码父条条件与正文，附带 on_progress 时回传已完成行数和总行数。
    支持从已保存的批次进度续跑，返回完整产物的目录路径。
    """
    target = artifact_directory(source, fingerprint)
    chunk_ids = [row["chunk_id"] for row in rows]
    if len(set(chunk_ids)) != len(chunk_ids):
        raise ValueError("片段 ID 重复，无法回查来源")
    # 同一片段版本只允许一个构建进程；中断后的下一次运行接续已确认的批次。
    with FileLock(str(target) + ".lock"):
        if not target.exists():
            work = target.with_suffix(".partial")
            work.mkdir(exist_ok=True)
            checkpoint = work / "progress.json"
            start, tokens = 0, 0
            if checkpoint.exists():
                progress = json.loads(checkpoint.read_text(encoding="utf-8"))
                start, tokens = progress["next_row"], progress["document_tokens"]
            matrix = np.lib.format.open_memmap(work / "vectors.npy", mode="r+" if start else "w+",
                                               dtype=np.float32, shape=(len(rows), DIMENSION))
            for i in range(start, len(rows), BATCH_SIZE):
                batch = rows[i:i + BATCH_SIZE]
                texts = ["\n".join(filter(None, (row["context"], row["text"]))) for row in batch]
                vectors, used = encode(client, texts, "document")
                end = i + len(batch)
                matrix[i:end] = vectors
                matrix.flush()
                tokens += used
                pending = work / "progress.tmp"
                pending.write_text(json.dumps({"next_row": end, "document_tokens": tokens}), encoding="utf-8")
                pending.replace(checkpoint)
                if on_progress:
                    on_progress(end, len(rows))
            del matrix
            meta = dict(provider="bailian", model=MODEL, dimension=DIMENSION, chunks_sha256=fingerprint,
                        chunk_ids=chunk_ids, document_tokens=tokens)
            (work / "index.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            work.rename(target)
            (target / "progress.json").unlink(missing_ok=True)
    return target


def embed_document(source, question):
    """用 NumPy 对单份文档试检索。

    参数 source 是文档产物目录，question 是测试问题。
    复用已有向量矩阵并编码查询，返回 (向量目录, 矩阵形状, 前三个候选及分数)。
    """
    if not question.strip():
        raise ValueError("检索问题为空")
    chunks = source / "chunks.jsonl"
    if not chunks.is_file():
        write_chunks(source)
    raw = chunks.read_bytes()
    rows = [json.loads(line) for line in raw.splitlines()]
    if not rows:
        raise ValueError("没有可编码的片段")
    with bailian_client() as client:
        target = build_index(client, source, rows, hashlib.sha256(raw).hexdigest())
        query, _ = encode(client, [question], "query")
    matrix = np.load(target / "vectors.npy", mmap_mode="r", allow_pickle=False)
    if matrix.shape != (len(rows), DIMENSION):
        raise ValueError("文档矩阵形状与片段数量或模型维数不符")
    scores = matrix @ query[0]
    hits = [(rows[i], float(scores[i])) for i in np.argsort(-scores, kind="stable")[:3]]
    return target, matrix.shape, hits


def main():
    """运行文档 10 的向量化与单题检索示例。

    支持指定文档 ID 和测试问题。终端输出矩阵形状、命中条款及 PDF 物理页。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--document-id", type=int, default=10)
    parser.add_argument("--question", default="沉井采用吸泥吹砂下沉时，井内外水位和向井内补水有什么要求？")
    args = parser.parse_args()
    directory, shape, hits = embed_document(source_directory(args.document_id), args.question)
    print(f"文档 {args.document_id} 的向量形状 {shape}，输出目录 {directory}")
    for row, score in hits:
        print(f"{score:.4f} 物理页 {row['pdf_page']} 卷 {row['data_id']} 第 {row['volume_page']} 页 "
              f"条 {row['clause']} 项 {row['item']} {row['text'][:72]}")


if __name__ == "__main__":
    main()
