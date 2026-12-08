"""提供按预警主键读取水位详情的 HTTP 入口，业务规则由水位 Service 处理。"""

from fastapi import APIRouter, HTTPException

from business.bridge_water.repository import WaterUnavailable
from business.bridge_water.service import WarningDetail, WarningId, WarningNotFound, get_warning_detail


router = APIRouter(prefix="/bridge/water")


@router.get("/warnings/{warning_id}")
def warning_detail(warning_id: WarningId) -> WarningDetail:
    """查询单条预警；记录不存在返回 404，数据源不可用返回 503。"""
    try:
        return get_warning_detail(warning_id)
    except WarningNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WaterUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
