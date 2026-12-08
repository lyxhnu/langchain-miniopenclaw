"""Agent 工具层：将只读水位服务注册为类型化工具，统一序列化和查询错误。"""

import asyncio
import json
from typing import Callable, ClassVar

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from business.bridge_water.guidance import get_warning_response_guidance
from business.bridge_water.repository import WaterUnavailable
from business.bridge_water.service import (
    WarningDetail, WarningId, WarningNotFound, get_warning_detail, get_warning_trigger_context,
)


# 水位工具入参模型。统一校验模型或页面传入的预警表主键。
class WarningInput(BaseModel):
    warning_id: WarningId


# 预警详情工具。定义预警查询、异步线程调度和统一的 JSON 错误结构。
class WarningDetailTool(BaseTool):
    name: str = "get_warning_detail"
    description: str = "按 sensor_stage_warning.id 查询一条预警快照、井孔观测和当前规则。参数为预警主键。"
    args_schema: type[BaseModel] = WarningInput

    query: ClassVar[Callable[[int], WarningDetail]] = staticmethod(get_warning_detail)

    def _lookup(self, warning_id: int, config: RunnableConfig) -> WarningDetail:
        """查询预警业务数据。

        参数 warning_id 用于调用当前工具绑定的查询方法。统一接收 config 供子类读取本轮策略。
        返回可序列化的预警数据模型。
        """
        return self.query(warning_id)

    def _run(self, warning_id: int, config: RunnableConfig) -> str:
        """同步执行水位工具并封装结果。

        参数 warning_id 是预警主键，config 是本轮执行配置。
        返回业务结果的 JSON 文本，未知预警和数据库不可用时返回对应的错误码。
        """
        try:
            return self._lookup(warning_id, config).model_dump_json()
        # 工具消息带上错误类别，让模型能区分“查不到这条记录”和“现在查不了库”。
        except WarningNotFound as exc:
            result = {"error": "not_found", "detail": str(exc)}
        except WaterUnavailable as exc:
            result = {"error": "unavailable", "detail": str(exc)}
        return json.dumps(result, ensure_ascii=False)

    async def _arun(self, warning_id: int, config: RunnableConfig) -> str:
        """异步执行水位工具。

        将 warning_id 和本轮 config 交给同步入口，在线程中处理数据库和检索调用，返回 JSON 文本。
        """
        return await asyncio.to_thread(self._run, warning_id, config)


# 预警原因工具。复用详情工具的调用入口，查询触发上下文和观测时间线。
class WarningTriggerTool(WarningDetailTool):
    """在原因追问时补查时间线和同井记录，复用详情工具的错误处理和异步入口。"""

    name: str = "get_warning_trigger_context"
    description: str = "解释指定预警为什么触发、报警依据和观测时间差。一次返回快照、时间线与同井对照。"
    query: ClassVar[Callable[[int], WarningDetail]] = staticmethod(get_warning_trigger_context)


# 预警处置工具。复用查询入口，并将本轮召回策略传给处置服务。
class WarningGuidanceTool(WarningDetailTool):
    """查询本条预警可执行的数据核查和有页码的公开参考。"""

    name: str = "get_warning_response_guidance"
    description: str = "询问指定预警的处置或复核建议时调用。返回当前规则、数据复核动作和可核对的公开条款。"
    def _lookup(self, warning_id: int, config: RunnableConfig) -> WarningDetail:
        """读取本轮召回配置并执行处置服务。

        参数 warning_id 来自工具入参，config 的 configurable 包含聊天接口传入的策略与原问。
        返回包含数据复核动作和实际召回结果的 Guidance。
        """
        options = config.get("configurable", {})
        return get_warning_response_guidance(
            warning_id, retrieval_mode=options.get("water_retrieval_mode", "dense"),
            question=options.get("water_retrieval_question", ""),
        )


GUIDANCE_TOOL = WarningGuidanceTool()
DETAIL_TOOL = WarningDetailTool()
TRIGGER_TOOL = WarningTriggerTool()
