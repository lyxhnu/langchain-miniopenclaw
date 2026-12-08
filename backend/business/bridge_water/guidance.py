"""Agent 业务服务层：把本条预警的数据复核动作与可回查的公开规范条款组合为工具结果。"""

import json
import logging
from datetime import date
from pathlib import Path
from time import perf_counter
from typing import Literal

from pydantic import BaseModel

from business.bridge_water.service import WarningDetail, get_warning_trigger_context


RetrievalMode = Literal["dense", "hybrid"]

REFERENCE_FILE = Path(__file__).resolve().parents[2] / "storage/bridge_water/references.json"

# 已知公开规范的原文 SHA-256 → 标题 / 标准号 / 实施日期。
# 与 notes/大桥agent/资料/公开参考/公开条款定位.md 及 storage/bridge_water/references.json 保持一致。
PUBLIC_STANDARDS = {
    "47ba07298baca0be6c9befacdd7881a7109eb0326f2f4d7fcd25818cd1fa2e51": {
        "title": "公路桥涵施工技术规范",
        "standard": "JTG/T 3650—2020",
        "effective_from": date(2020, 10, 1),
    },
    "8ca96838b71bc3e37d5b784631920946523bde35694c0833ef510a58eb7c8b1a": {
        "title": "公路桥梁施工监控技术规程",
        "standard": "JTG/T 3650-01—2022",
        "effective_from": date(2023, 1, 1),
    },
    "29e5daf7b36e78a63ab12e6c9fa5065bfaa3d426aec27c2f96bb2dfd266d3496": {
        "title": "特大跨径公路桥梁施工测量规范",
        "standard": "JTG/T 3650-02—2019",
        "effective_from": date(2019, 9, 1),
    },
}


# 公开规范引文模型。保存出处、页码及原文，score 表示当前策略的分数。
class PublicClause(BaseModel):
    """保留公开依据的适用范围、原件指纹、物理页与检索得分，供历史消息回查。"""

    title: str
    standard: str
    effective_from: date
    clause: str
    pdf_pages: list[int]
    printed_pages: list[int]
    source_sha256: str
    excerpt: str
    subject: str
    score: float | None = None


# 处置工具输出模型。聚合预警快照、数据复核项、引文、请求策略与实际策略。
class Guidance(WarningDetail):
    """处置追问沿用原有主键和井号校验，另带数据核查和有出处的公开参考。"""

    checks: list[str]
    public_references: list[PublicClause]
    reference_status: str
    reference_source: Literal["milvus", "static", "none"] = "none"
    retrieval_mode_requested: RetrievalMode = "dense"
    retrieval_mode_used: Literal["dense", "hybrid", "static", "none"] = "none"
    retrieval_ms: float = 0


def public_reference_note(clauses: list[PublicClause]) -> str:
    """格式化可核对的公开规范引证。

    参数 clauses 是已核对的条款列表。返回含原件名称、条号、PDF 物理页和原文的文本。
    条款列表为空时返回空字符串。
    """
    if not clauses:
        return ""
    lines = ["公开规范参考（请核实本井工法及井外水位的监测口径）"]
    for item in clauses:
        pages = "、".join(str(number) for number in item.pdf_pages)
        lines.append(f"《{item.title}》{item.standard}，{item.clause}，PDF 第 {pages} 页：“{item.excerpt}”")
    return "\n\n" + "\n".join(lines)


def _stage_subject(stage):
    """将施工阶段映射为证据主题。

    参数 stage 是预警快照中的阶段。返回井内外水位、泥面高程相关主题或通用水位监测主题。
    """
    if stage in (2, 3, 4):
        return "井内外水位"
    if stage == 1:
        return "泥面高程与井内水位"
    return "水位监测"


def build_retrieval_query(context):
    """生成水位预警的阶段检索关键词。

    参数 context 是已核实的触发上下文。返回由沉井主题和该阶段监测指标组成的检索文本。
    """
    parts = ["沉井", "下沉", "监测", "预警", "异常处理"]
    if context.stage == 1:
        parts += ["泥面高程", "井内水位"]
    elif context.stage in (2, 3, 4):
        parts += ["井内外水位", "地下水位", "补水"]
    return " ".join(parts)


def _clause_label(row):
    """组装展示用的条款和子项编号。

    参数 row 是召回片段。返回条款号及可用的子项号，缺条号时使用“条文”。
    """
    clause = row.get("clause") or ""
    item = row.get("item")
    if clause and item:
        return f"{clause} 第{item}项"
    return clause or "条文"


def retrieve_from_milvus(context, limit=3):
    """执行水位业务的默认 Dense 召回。

    参数 context 提供施工阶段和预警日期，limit 限定最终可引用条款数。
    用阶段检索词查询 Milvus，然后做公开规范校验及去重，返回 PublicClause 列表。
    """
    from business.bridge_water.document_vector_store import open_store, search_chunks

    with open_store() as client:
        hits = search_chunks(client, build_retrieval_query(context), limit=max(limit * 3, 6))

    as_of = context.warning_time.date() if context.warning_time else None
    return public_clauses(hits, limit, subject=_stage_subject(context.stage), as_of=as_of)


def retrieve_from_hybrid(context, question, limit=3):
    """执行水位业务的混合召回。

    参数 context 提供施工阶段及预警日期，question 是用户原问，limit 是引文上限。
    将原问的条号或工法与阶段词一起检索，按预警时间确定有效规范，再返回可引用条款。
    """
    from business.bridge_water.document_vector_store import open_store
    from business.bridge_water.hybrid_retrieval import search_hybrid_chunks

    sources = [sha for sha, meta in PUBLIC_STANDARDS.items()
               if not context.warning_time or meta["effective_from"] <= context.warning_time.date()]
    query = " ".join(filter(None, (build_retrieval_query(context), question.strip()[:500])))
    with open_store() as client:
        hits = search_hybrid_chunks(client, query, sources=sources, limit=max(limit * 3, 6))
    as_of = context.warning_time.date() if context.warning_time else None
    return public_clauses(hits, limit, subject=_stage_subject(context.stage), as_of=as_of)


def public_clauses(hits, limit, *, subject: str, as_of: date | None = None) -> list[PublicClause]:
    """校验并去重召回条款，供水位及姿态场景共用。

    hits 为 (片段, 分数) 列表，limit 为条款数上限，subject 为业务主题。
    as_of 是核对历史预警时的生效日期上限。返回经核对的来源、条号和物理页。
    """
    clauses = []
    seen = set()
    for row, score in hits:
        source = row.get("source_sha256")
        meta = PUBLIC_STANDARDS.get(source)
        if meta is None:
            continue  # 全局召回可能命中其它业务文档，只保留已知公开规范
        if as_of and meta["effective_from"] > as_of:
            continue
        page, excerpt = row.get("pdf_page"), row.get("text") or ""
        if not isinstance(page, int) or page < 1 or not excerpt.strip() or row.get("commentary"):
            continue
        clause = _clause_label(row)
        key = (source, clause, page)
        if key in seen:
            continue
        seen.add(key)
        clauses.append(PublicClause(
            title=meta["title"],
            standard=meta["standard"],
            effective_from=meta["effective_from"],
            clause=clause,
            pdf_pages=[page],
            printed_pages=[],
            source_sha256=source,
            excerpt=excerpt,
            subject=subject,
            score=float(score),
        ))
    clauses.sort(key=lambda item: item.score or 0.0, reverse=True)
    return clauses[:limit]


def retrieve_from_references(context):
    """从本地预核对条款回退取证。

    参数 context 提供预警日期和施工阶段。读取 references.json 并筛选适用条款。
    返回 (条款列表, 查询状态说明)，文件缺失或无匹配时状态会说明该情况。
    """
    try:
        raw = json.loads(REFERENCE_FILE.read_text("utf-8"))
        clauses = [PublicClause.model_validate(item) for item in raw]
    except (OSError, ValueError, TypeError):
        return [], "已核对的公开条款文件缺失或无法读取，请检查 references.json。"
    kept = []
    for clause in clauses:
        if context.warning_time and clause.effective_from > context.warning_time.date():
            continue
        if clause.subject == "监控方案" or (clause.subject == "井内外水位" and context.stage in (2, 3, 4)):
            kept.append(clause)
    status = "有可引用的公开条款" if kept else "没有与报警日期和指标匹配的公开条款"
    return kept, status


def _build_checks(context):
    """生成预警数据复核项。

    参数 context 提供观测编号、采集和预警时间、施工阶段。返回针对数据与口径的核查文本列表。
    """
    checks = []
    if context.observation_id is not None:
        check = f"核对井内观测 {context.observation_id} 的采集时间和原始读数"
        if (context.collect_time and context.warning_time and context.observation_created_at
                and context.collect_time.date() != context.warning_time.date()):
            check += f"，按记录创建时间 {context.observation_created_at} 核对导入批次"
        checks.append(check + "。")
    else:
        checks.append("先核对预警与井内原始观测的关联，当前缺少观测编号。")
    if context.stage in (2, 3, 4):
        checks.append("配对同一时段、同一口径的地下水位均值与井内观测，复核快照差值。")
    elif context.stage == 1:
        checks.append("配对本阶段的泥面高程与井内观测，核对单位及快照差值。")
    else:
        checks.append("先确认施工阶段和适用的比较指标。")
    return checks


def get_warning_response_guidance(warning_id: int, *, retrieval_mode: RetrievalMode = "dense",
                                  question: str = "") -> Guidance:
    """编排水位预警处置检索与回退。

    参数 warning_id 是预警表主键，retrieval_mode 指定 Dense 或 Hybrid，question 是用户原问。
    Hybrid 无可用结果时尝试 Dense，随后检查静态依据。返回 Guidance，包含实际策略和可核对引文。
    retrieval_ms 从开始召回计到选定证据来源，包含这期间尝试过的回退。
    """
    context = get_warning_trigger_context(warning_id)
    detail = context.model_dump(include=set(WarningDetail.model_fields))
    checks = _build_checks(context)

    start = perf_counter()
    references = []
    used = retrieval_mode
    if retrieval_mode == "hybrid":
        try:
            references = retrieve_from_hybrid(context, question)
        except Exception as exc:
            logging.getLogger(__name__).warning("混合召回失败，将尝试 Dense：%s", type(exc).__name__)

    if not references:
        used = "dense"
        try:
            references = retrieve_from_milvus(context)
        except Exception:
            references = []
    if references:
        source, status = "milvus", "已检索到适用的公开条款"
    else:
        references, status = retrieve_from_references(context)
        used = source = "static" if references else "none"
    return Guidance(**detail, checks=checks, public_references=references,
                    reference_status=status, reference_source=source, retrieval_mode_requested=retrieval_mode,
                    retrieval_mode_used=used, retrieval_ms=round((perf_counter() - start) * 1000, 2))
