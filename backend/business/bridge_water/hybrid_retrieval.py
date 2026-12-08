"""Agent 检索层。复用 Milvus 中已发布的条款，在进程内构建 BM25 并融合两路排名。"""

import json
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from math import log1p
from pathlib import Path
from threading import Lock
from time import monotonic

# IDEA 直接运行时从后端目录解析业务包。
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from business.bridge_water.document_embeddings import bailian_client, encode
from business.bridge_water.document_vector_store import COLLECTION, SOURCE_FIELDS, search_vector
from business.bridge_water.repository import is_configured, searchable_document_versions

_TERMS = re.compile(r"\d+(?:\.\d+)+|[a-z0-9]+|[\u3400-\u9fff]+")
_cache_lock = Lock()
_cached = None


def _terms(text):
    """生成检索词项。

    参数 text 是查询或条款文本。先统一全角字符和大小写，再保留完整条号。
    逐个产出词项。连续汉字切成相邻双字词，如“沉井水位”生成“沉井、井水、水位”。
    """
    for match in _TERMS.finditer(unicodedata.normalize("NFKC", text).lower()):
        unit = match.group()
        if "\u3400" <= unit[0] <= "\u9fff" and len(unit) > 1:
            yield from (unit[i:i + 2] for i in range(len(unit) - 1))
        else:
            yield unit


class BM25Index:
    """BM25 关键词召回索引。

    在内存中维护词项到片段行号与词频的倒排表，以及片段长度。
    查询时结合词项稀有程度与长度归一化计算相关分数。
    """

    def __init__(self, rows):
        """构建 BM25 倒排索引。

        参数 rows 是已通过候选过滤的片段列表。索引条号、子项号、正文及父条上下文。
        构建后保存片段、词频、片段长度和平均长度，搜索时据此计算 IDF 与 BM25 分数。
        """
        self.rows = rows
        self.postings = defaultdict(list)
        self.lengths = []
        for index, row in enumerate(rows):
            fields = (row.get("clause"), row.get("item"), row["text"], row.get("context"))
            counts = Counter(_terms(" ".join(part for part in fields if part)))
            self.lengths.append(sum(counts.values()))
            for term, frequency in counts.items():
                self.postings[term].append((index, frequency))
        self.average = (sum(self.lengths) / len(rows) if rows else 0) or 1

    def search(self, question, limit):
        """执行 BM25 关键词召回。

        参数 question 是检索文本，limit 是最多保留的片段数。
        返回按 BM25 分数降序排列的 (片段, 分数)。同分时按 chunk_id 排列。
        """
        scores = defaultdict(float)
        for term in dict.fromkeys(_terms(question)):
            hits = self.postings.get(term, ())
            idf = log1p((len(self.rows) - len(hits) + 0.5) / (len(hits) + 0.5))
            for index, frequency in hits:
                norm = 1.2 * (0.25 + 0.75 * self.lengths[index] / self.average)
                scores[index] += idf * frequency * 2.2 / (frequency + norm)
        ranked = sorted(scores, key=lambda index: (-scores[index], self.rows[index]["chunk_id"]))
        return [(self.rows[index], scores[index]) for index in ranked[:limit]]


def fuse_rankings(*rankings, limit):
    """执行 RRF 倒数排名融合。

    参数 rankings 是各召回路线已排好序的 (片段, 分数) 列表，limit 是融合后保留的条数。
    同一个 chunk_id 每命中一路就加上 1/(60 + 名次)，名次从 1 开始。
    返回按 RRF 分数降序排列的 (片段, 融合分数)。
    """
    scores = defaultdict(float)
    by_id = {}
    for ranking in rankings:
        for rank, (row, _) in enumerate(ranking, start=1):
            key = row["chunk_id"]
            by_id[key] = row
            scores[key] += 1 / (60 + rank)
    selected = sorted(scores, key=lambda key: -scores[key])[:limit]
    return [(by_id[key], scores[key]) for key in selected]


def _scope(sources, versions):
    """构建 Dense 与 BM25 共用的 Milvus 筛选表达式。

    参数 sources 是符合预警日期条件的规范原件指纹，versions 是已发布的 (文档 ID, 片段指纹)。
    返回限定规范范围、发布版本及可引用正文的筛选表达式。
    """
    scope = (f"source_sha256 in {json.dumps(sorted(sources))} and commentary == false"
             ' and pdf_page > 0 and text != ""')
    if versions is not None:
        docs = [
            f'(document_id == {doc_id} and chunks_sha256 == {json.dumps(fingerprint)})'
            if fingerprint else f"document_id == {doc_id}"
            for doc_id, fingerprint in versions
        ]
        scope += " and (" + " or ".join(docs) + ")"
    return scope


def _sparse_index(client, scope):
    """取得当前候选范围的 BM25 索引。

    参数 client 是 Milvus 客户端，scope 是已发布语料的筛选表达式。
    命中进程缓存时返回现有索引。筛选条件变化或缓存超过 60 秒时，分批拉取片段重建。
    """
    global _cached
    key = (os.getenv("MILVUS_URI"), os.getenv("MILVUS_DATABASE"), scope)
    with _cache_lock:
        if _cached is not None and _cached[0] == key and monotonic() < _cached[1]:
            return _cached[2]
        rows = []
        cursor = client.query_iterator(
            COLLECTION, batch_size=512, filter=scope, output_fields=SOURCE_FIELDS,
            consistency_level="Strong", timeout=20,
        )
        try:
            while batch := cursor.next():
                rows.extend(batch)
        finally:
            cursor.close()
        index = BM25Index(rows)
        _cached = (key, monotonic() + 60, index)
        return index


def search_hybrid_chunks(client, question, *, sources, limit):
    """执行 Dense、BM25 双路召回和 RRF 融合。

    参数 client 是 Milvus 客户端，question 是检索文本，sources 是允许检索的规范指纹。
    limit 限定每一路及最终融合的候选数量。返回融合排序后的 (片段, RRF 分数)。
    """
    if not sources:
        return []
    versions = searchable_document_versions(sources) if is_configured() else None
    if versions == []:
        return []
    scope = _scope(sources, versions)
    sparse = _sparse_index(client, scope).search(question, limit)
    with bailian_client() as api:
        query, _ = encode(api, [question], "query")
    dense = search_vector(client, query[0], limit=limit, scope=scope)
    return fuse_rankings(dense, sparse, limit=limit)


def main():
    """运行水位检索策略对照示例。

    用同一条预警依次执行 Dense 和 Hybrid，调用已配置的业务库及百炼。
    向终端输出请求策略、实际策略、检索耗时和条款页码。
    """
    from business.bridge_water.guidance import get_warning_response_guidance
    from config import get_settings

    get_settings()
    warning_id = 4068
    question = "这条预警应该怎么复核？帮我定位规范第 11.4.1 条。"
    for mode in ("dense", "hybrid"):
        result = get_warning_response_guidance(warning_id, retrieval_mode=mode, question=question)
        print(json.dumps({
            "requested": mode, "actual": result.retrieval_mode_used, "retrieval_ms": result.retrieval_ms,
            "references": [{"standard": ref.standard, "clause": ref.clause, "pdf_pages": ref.pdf_pages}
                           for ref in result.public_references],
        }, ensure_ascii=False))


if __name__ == "__main__":
    main()
