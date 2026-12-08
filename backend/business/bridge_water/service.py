"""从预警快照复算阶段规则，追问原因时追加采集时间线和同井对照证据。"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, Field

from business.bridge_water import repository


WarningId = Annotated[int, Field(gt=0, le=9223372036854775807)]


class WarningNotFound(Exception):
    pass


class RuleCheck(BaseModel):
    formula: str
    threshold: Decimal
    absolute_difference: Decimal | None
    below_threshold: bool | None
    matches_saved_difference: bool | None
    source: str = "当前 Java 水位预警代码 SensorStageServiceImpl，历史部署版本待核实"


class WarningDetail(BaseModel):
    warning_id: WarningId
    level: str | None
    stage: int | None
    warning_time: datetime | None
    wellhole_data: Decimal | None
    ground_avg_data: Decimal | None
    mud_surface_data: Decimal | None
    difference_data: Decimal | None
    observation_id: int | None
    linked_observation_id: int | None
    collect_time: datetime | None
    observed_water: Decimal | None
    point_id: int | None
    well_no: str | None
    unit: str | None
    current_rule: RuleCheck | None = None


def get_warning_detail(warning_id: int) -> WarningDetail:
    """从预警快照选取该阶段的计算因子，返回已存差值、复算值及比较结果。"""
    row = repository.find_warning(warning_id)
    if row is None:
        raise WarningNotFound(f"未找到预警主键 {warning_id}。")
    return _detail_from_row(row)


def _detail_from_row(row: dict) -> WarningDetail:
    """两种工具共享同一份规则复算，原因查询复用事务内已经读取的快照。"""
    detail = WarningDetail.model_validate(row)
    # 原始观测可能早于本次预警，选择公式时要用预警生成时保存的施工阶段。
    if detail.stage == 1:
        reference = detail.mud_surface_data
        formula, threshold = "abs(泥面高程 - 井内水位) < 0.5", Decimal("0.5")
    elif detail.stage in (2, 3, 4):
        reference = detail.ground_avg_data
        formula, threshold = "abs(地下水位均值 - 井内水位) < 2", Decimal("2")
    else:
        return detail

    # 缺测保留为 None；只要一个快照值缺失，就不能判断是否越过阈值。
    difference = None
    if reference is not None and detail.wellhole_data is not None:
        difference = abs(reference - detail.wellhole_data)
    # 已存差值始终保留，单独报告复算是否与快照一致；严格小于才满足触发条件。
    detail.current_rule = RuleCheck(
        formula=formula, threshold=threshold, absolute_difference=difference,
        below_threshold=difference < threshold if difference is not None else None,
        matches_saved_difference=(difference == detail.difference_data)
        if difference is not None and detail.difference_data is not None else None,
    )
    return detail


class Observation(BaseModel):
    observation_id: int
    collect_time: datetime
    created_at: datetime | None
    water: Decimal
    known_by_warning: bool | None = None


class RelatedWarning(BaseModel):
    warning_id: int
    observation_id: int
    warning_time: datetime | None
    same_observation_id: bool
    generated_by_warning_time: bool | None = None


class TriggerContext(WarningDetail):
    observation_created_at: datetime | None
    collection_to_warning_seconds: int | None
    creation_to_warning_seconds: int | None
    collection_to_warning_duration: str | None
    creation_to_warning_duration: str | None
    threshold_minus_difference: Decimal | None
    observations: dict[str, Observation]
    well_change_from_previous: Decimal | None
    related_warnings: list[RelatedWarning]
    more_related_warnings: bool


def _seconds_until(end: datetime | None, start: datetime | None) -> int | None:
    """数据库时间精确到秒；保留负间隔供核对异常的先后顺序。"""
    if start is None or end is None:
        return None
    return int((end - start).total_seconds())


def _duration_text(seconds: int | None) -> str | None:
    """把两段实测间隔换成值班人员可读的天、时、分、秒，保留时间反序信息。"""
    if seconds is None:
        return None
    rest = abs(seconds)
    parts = []
    for size, label in ((86400, "天"), (3600, "小时"), (60, "分"), (1, "秒")):
        value, rest = divmod(rest, size)
        if value:
            parts.append(f"{value}{label}")
    prefix = "时间反序 " if seconds < 0 else ""
    return prefix + ("".join(parts) or "0秒")


def summarize_warning_card(detail: WarningDetail) -> str:
    """按真实工具返回生成两句卡片摘要，保留查缺与复算不一致的提示。"""
    stage = f"第{detail.stage}阶段" if detail.stage is not None else "阶段待核实"
    when = f"{detail.warning_time:%Y-%m-%d %H:%M:%S}生成" if detail.warning_time else "生成时间缺失"
    title = f"{detail.well_no}号井（{stage}）预警 {detail.warning_id}，{when}。"
    rule = detail.current_rule
    if rule is None or rule.absolute_difference is None:
        return title + "施工阶段或所需快照缺失，暂时无法复核触发条件。"
    quantity = "井内水位与泥面高程" if detail.stage == 1 else "井内水位与地下水位均值"
    difference = format(rule.absolute_difference.normalize(), "f")
    verdict = "小于" if rule.below_threshold else "未小于"
    result = "满足" if rule.below_threshold else "未满足"
    note = ""
    if rule.matches_saved_difference is False:
        note = f"，与已存差值 {detail.difference_data} 不一致"
    return title + f"{quantity}相差 {difference}，{verdict}阈值 {rule.threshold}，{result}当前触发条件{note}。"


def get_warning_trigger_context(warning_id: int) -> TriggerContext:
    """组合历史快照、时间线及对照读数，避免把复盘时可见的信息当作报警依据。"""
    rows = repository.find_trigger_context(warning_id)
    if rows is None:
        raise WarningNotFound(f"未找到预警主键 {warning_id}。")
    row, neighbors, linked, more = rows
    detail = _detail_from_row(row)
    warned = detail.warning_time
    created = row.get("observation_created_at")
    observations = {}
    for key, record in neighbors.items():
        if record is None:
            continue
        obs = Observation.model_validate(record)
        if warned is not None and obs.created_at is not None:
            obs.known_by_warning = max(obs.collect_time, obs.created_at) <= warned
        observations[key] = obs
    related = []
    for record in linked:
        item = RelatedWarning(**record, same_observation_id=record["observation_id"] == detail.observation_id)
        if warned is not None and item.warning_time is not None:
            item.generated_by_warning_time = item.warning_time <= warned
        related.append(item)
    # 前后对比使用原始井内观测。历史地下均值没有可比证据时，无法据此归因于井外变化。
    previous = observations.get("previous")
    change = None
    if previous is not None and detail.observed_water is not None:
        change = detail.observed_water - previous.water
    rule = detail.current_rule
    margin = None
    if rule is not None and rule.absolute_difference is not None:
        margin = rule.threshold - rule.absolute_difference
    from_collection = _seconds_until(warned, detail.collect_time)
    from_creation = _seconds_until(warned, created)
    return TriggerContext(
        **detail.model_dump(), observation_created_at=created,
        collection_to_warning_seconds=from_collection, creation_to_warning_seconds=from_creation,
        collection_to_warning_duration=_duration_text(from_collection),
        creation_to_warning_duration=_duration_text(from_creation),
        threshold_minus_difference=margin, observations=observations,
        well_change_from_previous=change, related_warnings=related, more_related_warnings=more,
    )
