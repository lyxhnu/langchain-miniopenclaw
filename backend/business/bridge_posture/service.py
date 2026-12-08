"""姿态业务服务层。只读调用 Java 最新姿态和趋势接口，整理可按采集时间核对的结果。"""

import os
from datetime import date
from decimal import Decimal
from itertools import groupby

import httpx

from business.bridge_posture.page_context import PostureRange


DEFAULT_JAVA_BASE_URL = "http://127.0.0.1:9201/api"
SNAPSHOT_PATH = "sensor-posture/selectLatest"
TREND_PATH = "sensor-posture/selectPostureEcharts"
SERIES = {
    "observation_id": "observationIdList",
    "stage": "stageList",
    "cross_bridge_tilt": "batterUpDownList",
    "along_bridge_tilt": "batterLeftRightList",
    "torsion_deg": "planeTorsionAngleList",
    "collect_time": "dateList",
}


class PostureUnavailable(RuntimeError):
    """Java 未就绪或姿态接口返回不完整。"""


async def _query(path: str, params: dict | None = None) -> dict:
    """请求固定的 Java 姿态读接口，参数仅包含日期。"""
    base_url = os.getenv("BRIDGE_POSTURE_JAVA_BASE_URL", DEFAULT_JAVA_BASE_URL).rstrip("/")
    try:
        async with httpx.AsyncClient(base_url=base_url + "/", timeout=6, trust_env=False) as client:
            response = await client.get(path, params=params)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        raise PostureUnavailable("姿态数据暂时不可用，请检查 Java 服务。") from exc
    if not isinstance(payload, dict) or payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
        raise PostureUnavailable("Java 姿态接口未返回有效数据。")
    return payload["data"]


async def get_posture_snapshot() -> dict:
    """返回当前最新记录、采集阶段及 Java 已判定的五项状态。"""
    data = await _query(SNAPSHOT_PATH)
    if data.get("id") is None:
        return {"error": "not_found", "detail": "当前没有姿态观测。"}
    metrics = data.get("monitoringInformationList")
    if not data.get("collectTime") or not metrics or any(not row.get("status") for row in metrics):
        raise PostureUnavailable("最新姿态响应缺少监测状态，请检查 Java 服务版本。")
    return {
        "observation_id": data["id"],
        "collect_time": data["collectTime"],
        "stage": data.get("times"),
        "metrics": metrics,
    }


def _batter_comparison(stage, rows):
    """比较同一阶段内同时有两向观测的首末记录，返回端点与绝对变化。"""
    paired = [row for row in rows if row["cross_bridge_tilt"] is not None and row["along_bridge_tilt"] is not None]
    summary = {"stage": stage, "observation_count": len(rows), "paired_count": len(paired)}
    if stage is None or len(paired) < 2:
        return summary

    first, last = paired[0], paired[-1]
    cross = abs(Decimal(str(last["cross_bridge_tilt"])) - Decimal(str(first["cross_bridge_tilt"])))
    along = abs(Decimal(str(last["along_bridge_tilt"])) - Decimal(str(first["along_bridge_tilt"])))
    direction = "横桥向" if cross > along else "顺桥向" if along > cross else "相同"
    return {**summary, "first": first, "last": last, "cross_change": str(cross),
            "along_change": str(along), "greater_change": direction}


async def get_posture_trend(start_date: date | None, end_date: date | None) -> dict:
    """读取指定日期或默认七个观测日的趋势，按阶段比较两向首末变化。"""
    dates = PostureRange(start_date=start_date, end_date=end_date)
    params = None if dates.start_date is None else {
        "startDate": dates.start_date.isoformat(), "endDate": dates.end_date.isoformat(),
    }
    data = await _query(TREND_PATH, params)
    arrays = [data.get(field) for field in SERIES.values()]
    if any(not isinstance(series, list) for series in arrays) or len({len(series) for series in arrays}) != 1:
        raise PostureUnavailable("姿态趋势缺少观测编号、阶段或对应时序，请检查 Java 服务版本。")
    observations = [dict(zip(SERIES, values)) for values in zip(*arrays)]
    actual_range = {"start_date": data.get("startDate"), "end_date": data.get("endDate")}
    if not observations:
        return {**actual_range, "observation_count": 0, "error": "not_found", "detail": "该时段暂无姿态观测。"}

    summaries = [_batter_comparison(stage, list(rows)) for stage, rows in groupby(
        observations, key=lambda row: row["stage"],
    )]
    # 长时段按全部观测计算变化，聊天工具只携带两端样本，避免把整段图表送入模型。
    preview = observations if len(observations) <= 31 else observations[:3] + observations[-3:]
    return {
        **actual_range,
        "sampling": "每个有观测的日期取最后一条，倾斜度为有正负的无量纲比值",
        "observation_count": len(observations),
        "observations": preview,
        "observations_truncated": len(preview) != len(observations),
        "stage_summaries": summaries,
    }
