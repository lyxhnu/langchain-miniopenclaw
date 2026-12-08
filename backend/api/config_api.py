"""Agent 配置 API 层。返回前端可查看的运行状态并处理已有的 RAG 配置。"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from config import get_settings, runtime_config

router = APIRouter()


class RagModeRequest(BaseModel):
    enabled: bool


@router.get("/config/rag-mode")
async def get_rag_mode() -> dict[str, bool]:
    return {"enabled": runtime_config.get_rag_mode()}


@router.put("/config/rag-mode")
async def set_rag_mode(payload: RagModeRequest) -> dict[str, bool]:
    config = runtime_config.set_rag_mode(payload.enabled)
    return {"enabled": bool(config["rag_mode"])}


@router.get("/config/guardian")
async def get_guardian_status() -> dict[str, bool]:
    """返回默认审查状态及客户端是否可覆盖当前轮次。"""
    settings = get_settings()
    return {"enabled": settings.guardian_enabled, "can_toggle": settings.guardian_can_toggle}


@router.get("/config/bridge-routing")
async def get_bridge_routing_status() -> dict[str, bool]:
    """供工程聊天显示自动分类默认值和服务端的开关权限。"""
    settings = get_settings()
    return {"enabled": settings.bridge_routing_enabled, "can_toggle": settings.bridge_routing_can_toggle}
