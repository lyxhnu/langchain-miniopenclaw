"""Agent 会话 API 层。提供会话列表、历史回放与标题管理。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from api.session_io import session_operation
from graph.agent import agent_manager

router = APIRouter()


class CreateSessionRequest(BaseModel):
    title: str = "新会话"


class RenameSessionRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=100)


class GenerateTitleRequest(BaseModel):
    message: str | None = None


@router.get("/sessions")
async def list_sessions() -> list[dict[str, Any]]:
    """返回侧栏所需的会话摘要，最近更新的会话排在前面。"""
    session_manager = agent_manager.session_manager
    if session_manager is None:
        raise HTTPException(status_code=503, detail="Agent manager is not initialized")
    return await session_operation(session_manager.list_sessions)


@router.post("/sessions")
async def create_session(payload: CreateSessionRequest) -> dict[str, Any]:
    """按前端传入的标题创建空会话，场景留到第一次发送消息时绑定。"""
    session_manager = agent_manager.session_manager
    if session_manager is None:
        raise HTTPException(status_code=503, detail="Agent manager is not initialized")
    return await session_operation(session_manager.create_session, title=payload.title)


@router.put("/sessions/{session_id}")
async def rename_session(session_id: str, payload: RenameSessionRequest) -> dict[str, Any]:
    """更新指定会话的标题，返回已保存的记录。"""
    session_manager = agent_manager.session_manager
    if session_manager is None:
        raise HTTPException(status_code=503, detail="Agent manager is not initialized")
    return await session_operation(session_manager.rename_session, session_id, payload.title)


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str) -> dict[str, bool]:
    """按会话 ID 删除活动记录，并向页面确认操作结果。"""
    session_manager = agent_manager.session_manager
    if session_manager is None:
        raise HTTPException(status_code=503, detail="Agent manager is not initialized")
    await session_operation(session_manager.delete_session, session_id)
    return {"ok": True}


@router.get("/sessions/{session_id}/messages")
async def get_session_messages(session_id: str) -> dict[str, Any]:
    """返回当前场景实际使用的系统提示词及原始消息，供页面查看。"""
    session_manager = agent_manager.session_manager
    if session_manager is None or agent_manager.base_dir is None:
        raise HTTPException(status_code=503, detail="Agent manager is not initialized")
    record = await session_operation(session_manager.load_session_record, session_id)
    return {"system_prompt": agent_manager.system_prompt_for(record), "messages": record["messages"]}


@router.get("/sessions/{session_id}/history")
async def get_session_history(session_id: str) -> dict[str, Any]:
    """返回完整会话记录，供页面在刷新或切换会话时恢复消息和工具卡。"""
    session_manager = agent_manager.session_manager
    if session_manager is None:
        raise HTTPException(status_code=503, detail="Agent manager is not initialized")
    return await session_operation(session_manager.get_history, session_id)


@router.post("/sessions/{session_id}/generate-title")
async def generate_title(session_id: str, payload: GenerateTitleRequest) -> dict[str, str]:
    """优先用请求中的文本生成标题，缺省时从第一条用户消息取词。"""
    session_manager = agent_manager.session_manager
    if session_manager is None:
        raise HTTPException(status_code=503, detail="Agent manager is not initialized")
    messages = await session_operation(session_manager.load_session, session_id)
    if payload.message:
        seed = payload.message
    else:
        first_user = next((item["content"] for item in messages if item.get("role") == "user"), "")
        seed = first_user
    title = await agent_manager.generate_title(seed or "新会话")
    await session_operation(session_manager.set_title, session_id, title)
    return {"session_id": session_id, "title": title}
