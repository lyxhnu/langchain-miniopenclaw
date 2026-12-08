"""Agent 历史压缩 API 层。取得消息快照，在事务外生成摘要，再按版本提交。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from api.session_io import session_operation
from graph.agent import agent_manager

router = APIRouter()


@router.post("/sessions/{session_id}/compress")
async def compress_session(session_id: str) -> dict[str, int]:
    """压缩选定的旧消息，保留归档并返回已归档与剩余条数。"""
    session_manager = agent_manager.session_manager
    if session_manager is None:
        raise HTTPException(status_code=503, detail="Agent manager is not initialized")

    snapshot = await session_operation(session_manager.prepare_compression, session_id)
    if not snapshot.messages:
        raise HTTPException(status_code=400, detail="至少需要 4 条消息才能压缩。")

    summary = await agent_manager.summarize_history(snapshot.messages)
    return await session_operation(
        session_manager.compress_history, session_id, summary, len(snapshot.messages),
        expected_revision=snapshot.revision,
    )
