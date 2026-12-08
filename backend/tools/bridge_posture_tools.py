"""Agent 工具层。提供姿态最新值、历史趋势和共享 Milvus 规范检索。"""

import asyncio
import json
from datetime import date

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from pydantic import ValidationError

from business.bridge_posture import service
from business.bridge_water.guidance import PUBLIC_STANDARDS, public_clauses


@tool
async def get_posture_snapshot() -> str:
    """查当前最新沉井姿态实测值、超限状态、阈值、采集时间和记录编号。"""
    try:
        return json.dumps(await service.get_posture_snapshot(), ensure_ascii=False)
    except service.PostureUnavailable as exc:
        return json.dumps({"error": "unavailable", "detail": str(exc)}, ensure_ascii=False)


@tool
async def get_posture_trend(config: RunnableConfig, start_date: date | None = None,
                            end_date: date | None = None) -> str:
    """查横桥向、顺桥向倾斜度和平面扭转趋势，返回逐日观测和同阶段首末变化。
    用户明确给出日期时传完整的 YYYY-MM-DD 起止日。否则省略日期，工具沿用本轮页面范围。
    """
    options = config.get("configurable", {})
    if start_date is None and end_date is None:
        start_date = options.get("posture_start_date")
        end_date = options.get("posture_end_date")
    try:
        return json.dumps(await service.get_posture_trend(start_date, end_date), ensure_ascii=False)
    except ValidationError:
        result = {"error": "invalid_range", "detail": "请提供完整的起止日期，开始日期不能晚于结束日期。"}
    except service.PostureUnavailable as exc:
        result = {"error": "unavailable", "detail": str(exc)}
    return json.dumps(result, ensure_ascii=False)


def _search_references(question: str, mode: str, subject: str) -> dict:
    """从共享 Milvus 查规范，用相同的规则验证来源、条号和物理页。"""
    from business.bridge_water.document_vector_store import open_store, search_chunks
    from business.bridge_water.hybrid_retrieval import search_hybrid_chunks

    prefix = "沉井 姿态监测 " if subject == "沉井姿态监测" else ""
    query = prefix + question.strip()[:500]
    with open_store() as client:
        if mode == "hybrid":
            hits = search_hybrid_chunks(client, query, sources=list(PUBLIC_STANDARDS), limit=12)
        else:
            hits = search_chunks(client, query, limit=12)
    clauses = public_clauses(hits, 3, subject=subject)
    return {
        "public_references": [item.model_dump(mode="json") for item in clauses],
        "reference_status": "已召回公开规范" if clauses else "本轮未召回可核对的公开规范条款。",
        "reference_source": "milvus" if clauses else "none",
        "retrieval_mode_requested": mode,
        "retrieval_mode_used": mode if clauses else "none",
    }


async def _reference_reply(question: str, config: RunnableConfig, subject: str) -> str:
    """用同一个检索入口处理两种规范问答和知识库不可用提示。"""
    mode = config.get("configurable", {}).get("posture_retrieval_mode", "dense")
    try:
        result = await asyncio.to_thread(_search_references, question, mode, subject)
    except Exception:
        result = {"error": "unavailable", "detail": "共享知识库检索暂不可用。",
                  "reference_status": "共享知识库检索暂不可用。", "reference_source": "none",
                  "retrieval_mode_requested": mode, "retrieval_mode_used": "none"}
    return json.dumps(result, ensure_ascii=False)


@tool
async def search_posture_references(question: str, config: RunnableConfig) -> str:
    """检索沉井姿态相关公开规范，返回可核对的标准名称、条号、PDF 物理页和正文片段。"""
    return await _reference_reply(question, config, "沉井姿态监测")


@tool
async def search_civil_references(question: str, config: RunnableConfig) -> str:
    """检索共享库的公开土木规范，返回出处和片段。"""
    return await _reference_reply(question, config, "土木工程规范")
