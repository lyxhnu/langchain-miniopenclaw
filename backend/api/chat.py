"""Agent 聊天 API 层。恢复会话路由与上下文，流式返回模型输出并保存完整轮次。"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, StrictBool

from api.session_io import session_operation
from business.bridge_posture.page_context import PosturePageContext
from business.bridge_posture.scenario import NAME as POSTURE_SCENARIO
from business.bridge_water.guidance import RetrievalMode
from business.bridge_water.page_context import CARD_OVERVIEW, WaterPageContext
from business.bridge_water.scenario import NAME as WATER_SCENARIO
from graph.agent import agent_manager
from config import get_settings
from graph.business_router import (
    ENGINEERING_SESSION, SUPPORTED, BusinessRoutingUnavailable, classify_business, topic_label,
)
from graph.guardian import check_guardian_input
from graph.scenarios import SCENARIOS, engineering_prompt, select_turn

router = APIRouter()  # app.py 注册时添加 /api 前缀
logger = logging.getLogger("uvicorn.error").getChild("guardian")
ENGINEERING_SCENARIOS = set(SUPPORTED.values()) | {ENGINEERING_SESSION}


# 聊天请求模型。校验用户文本、会话 ID、页面上下文和本轮召回策略。
class ChatRequest(BaseModel):  # 校验聊天请求体
    message: str = Field(..., min_length=1)
    session_id: str
    stream: bool = True
    page_context: PosturePageContext | WaterPageContext | None = None
    retrieval_mode: RetrievalMode = "dense"
    guardian_enabled: StrictBool | None = None


class EngineeringChatRequest(ChatRequest):
    """统一工程入口在原聊天请求上增加本轮分类选择。"""

    message: str = Field(min_length=1, max_length=8000)
    routing_enabled: StrictBool | None = None


def _sse(event: str, data: dict[str, Any]) -> str:
    """编码一个 SSE 事件。event 是事件名称，data 是数据对象，返回以空行分隔的事件文本。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _new_segment() -> dict[str, Any]:
    """初始化一段助手回复。返回独立的正文缓冲和工具调用列表。"""
    return {"content": "", "tool_calls": []}


def _scenario_title(profile, page_turn, segments) -> str:
    """生成业务场景的会话标题。

    参数 profile 是场景配置，page_turn 是本轮页面映射，segments 是已收集的助手片段。
    优先通过场景的标题规则生成标题，返回空串时由通用标题逻辑处理。
    """
    if profile is None or not hasattr(profile, "build_title"):
        return ""
    return profile.build_title(page_turn, segments) or ""


def _chat_error(payload: ChatRequest, message: str, *, status: int, **data):
    """两个聊天入口沿用同一套 SSE 和非流式错误格式。"""
    if payload.stream:
        event = _sse("error", {**data, "error": message, "status": status})
        return StreamingResponse(iter([event]), media_type="text/event-stream")
    return JSONResponse({**data, "detail": message}, status_code=status)


async def _guardian_stop(
    payload: ChatRequest, scenario: str, turn_id: str,
) -> StreamingResponse | JSONResponse | None:
    """审查本轮消息并返回对应拒绝响应，放行时由聊天入口继续执行。"""
    decision = await check_guardian_input(
        payload.message, requested=payload.guardian_enabled, engineering_only=scenario in ENGINEERING_SCENARIOS,
    )
    if decision is None:
        return None
    logger.info("guardian turn_id=%s decision=%s reason=%s latency_ms=%d",
                turn_id, decision.status, decision.reason_code, decision.latency_ms)
    if decision.status == "allow":
        return None

    if decision.status == "unavailable":
        status, code, message = 503, "guardian_unavailable", "安全审查暂时不可用，请稍后重试。"
    elif decision.reason_code == "guardian_out_of_scope":
        status, code, message = 403, "guardian_blocked", "本轮请求超出当前的工程业务范围。"
    else:
        status, code, message = 403, "guardian_blocked", "本轮请求触发安全审查，已停止执行。"

    data = {"code": code, "turn_id": turn_id}
    if decision.refusal_reason:
        data.update(reason=decision.refusal_reason, reason_code=decision.reason_code)
    return _chat_error(payload, message, status=status, **data)


def _previous_route(record: dict) -> str | None:
    """用最近已完成轮次的路由判断追问语境，兼容按业务绑定的旧会话。"""
    for message in reversed(record["messages"]):
        route = message.get("business_route")
        if route:
            return route["route"] if route["route"] in SUPPORTED else None
    return next((route for route, scenario in SUPPORTED.items() if scenario == record["scenario"]), None)


def _business_record(record: dict, route: str) -> dict:
    """只向本轮工具提供同一业务的历史，防止把另一业务的编号当成可信上下文。"""
    active = next((key for key, scenario in SUPPORTED.items() if scenario == record["scenario"]), None)
    history = []
    for message in record["messages"]:
        if message.get("role") == "user" and message.get("business_route"):
            active = message["business_route"]["route"]
        if active == route:
            history.append(message)
    # 压缩摘要没有逐条业务标签，只将可归属本业务的活动消息用于问答。
    return dict(record, scenario=SUPPORTED[route], engineering_turn=True, messages=history,
                compressed_context="")


async def _route_engineering(payload: EngineeringChatRequest, record: dict):
    """先处理显式指令和已匹配卡片，其余按开关决定用分类模型还是页面语境。"""
    question = payload.message.strip()
    for route, scenario in SUPPORTED.items():
        command = SCENARIOS[scenario].COMMAND
        if question.split(maxsplit=1)[:1] == [command]:
            text = question[len(command):].strip()
            return (route, "command", text, None) if text else ("clarify", "command", "", None)

    context = payload.page_context
    page = ("water" if isinstance(context, WaterPageContext)
            else "posture" if isinstance(context, PosturePageContext) else None)
    if page == "water" and CARD_OVERVIEW.fullmatch(question):
        card = SCENARIOS[WATER_SCENARIO].resolve_page_turn(question, context, record)
        if card and card.row:
            return "water", "card", question, None

    settings = get_settings()
    enabled = settings.bridge_routing_enabled
    if settings.bridge_routing_can_toggle and payload.routing_enabled is not None:
        enabled = payload.routing_enabled
    previous = _previous_route(record)
    if enabled:
        decision = await classify_business(question, page, previous, settings)
        return decision.route, "classifier", question, decision.topic
    if page or previous:
        return page or previous, "page" if page else "history", question, None
    return "clarify", "disabled", question, None


def _route_reply(route: str, source: str, topic: str | None) -> str:
    """用常量文案承接终止分支，只有校验过的业务名称可以进入回复。"""
    if route == "unsupported_business":
        return f"{topic_label(topic)}暂未接入 Agent，暂时无法查询该业务的项目数据。"
    if route == "out_of_scope":
        return "这项请求超出大桥工程助手的业务范围。可以查询水位预警、沉井姿态或土木规范。"
    if source == "disabled":
        return "自动分类已关闭。请从水位或姿态页面提问，也可以使用 /水位复盘、/姿态复盘 或 /土木规范 指定业务。"
    return "请说明要查水位预警、沉井姿态，还是土木规范。如果要查具体记录，请补充对象或时间。"


# 聊天入口。恢复会话场景，将本轮选择封装为 RunnableConfig 供页面直调与 Agent 路径共用。
@router.post("/chat")
async def chat(payload: ChatRequest):
    """按会话恢复历史并绑定场景，让流式和非流式入口消费同一轮 Agent 执行。"""
    return await _run_chat(payload)


@router.post("/bridge/chat")
async def bridge_chat(payload: EngineeringChatRequest):
    """统一工程入口固定使用工程审查规则，并支持同一会话按轮切换业务。"""
    return await _run_chat(payload)


async def _run_chat(payload: ChatRequest):
    """复用会话、业务工具及 SSE 的处理，按入口选择不同的路由方式。"""
    session_manager = agent_manager.session_manager
    if session_manager is None:
        raise HTTPException(status_code=503, detail="Agent manager is not initialized")

    history_record = await session_operation(session_manager.load_session_record, payload.session_id)
    turn_id = uuid.uuid4().hex
    engineering = isinstance(payload, EngineeringChatRequest)
    if not engineering and history_record["scenario"] == ENGINEERING_SESSION:
        raise HTTPException(status_code=409, detail="请在大桥工程助手中继续此会话。")
    if engineering and history_record["scenario"] not in ENGINEERING_SCENARIOS | {None}:
        raise HTTPException(status_code=409, detail="请新建大桥工程会话。")
    scenario, question = ((ENGINEERING_SESSION, payload.message) if engineering
                          else select_turn(history_record, payload.message))
    stopped = await _guardian_stop(payload, scenario, turn_id)
    if stopped is not None:
        return stopped
    if history_record["scenario"] is None:
        # 模型启动前先落盘，同一个会话的并发首问采用已绑定的场景。
        await session_operation(session_manager.bind_scenario, history_record, scenario)
        if not engineering and history_record["scenario"] != scenario:
            scenario, question = select_turn(history_record, payload.message)
            # 并发首问刚绑定为工程场景时，通用审查通过的请求还需检查工程范围。
            if scenario in ENGINEERING_SCENARIOS:
                stopped = await _guardian_stop(payload, scenario, turn_id)
                if stopped is not None:
                    return stopped
    route_reference = None
    fixed_reply = None
    if engineering:
        # 并发首问由数据库决定会话组，工程入口只继续允许的会话组。
        if history_record["scenario"] not in ENGINEERING_SCENARIOS:
            raise HTTPException(status_code=409, detail="请新建大桥工程会话。")
        try:
            route, source, question, topic = await _route_engineering(payload, history_record)
        except BusinessRoutingUnavailable:
            return _chat_error(payload, "业务分类暂不可用，请重试或关闭自动分类后指定业务。",
                               status=503, code="bridge_routing_unavailable", turn_id=turn_id)
        route_reference = {"route": route, "source": source}
        if route in SUPPORTED:
            history_record = _business_record(history_record, route)
            scenario = history_record["scenario"]
        else:
            fixed_reply = _route_reply(route, source, topic)

    profile = SCENARIOS.get(scenario)
    page_turn = None
    page_reference = None
    tool_config = None
    if scenario == WATER_SCENARIO:
        water_context = payload.page_context if isinstance(payload.page_context, WaterPageContext) else None
        page_turn = profile.resolve_page_turn(question, water_context, history_record, allow_history=engineering)
        page_reference = page_turn.reference() if page_turn else None
        tool_config = {"configurable": {"water_retrieval_mode": payload.retrieval_mode,
                                        "water_retrieval_question": question}}
    elif scenario == POSTURE_SCENARIO:
        options = {"posture_retrieval_mode": payload.retrieval_mode}
        if isinstance(payload.page_context, PosturePageContext):
            page_reference = payload.page_context.model_dump(mode="json", exclude_none=True)
            options.update(posture_start_date=payload.page_context.start_date,
                           posture_end_date=payload.page_context.end_date)
        tool_config = {"configurable": options}
    elif scenario == SUPPORTED["civil_general"]:
        tool_config = {"configurable": {"posture_retrieval_mode": payload.retrieval_mode}}
    history = session_manager.load_session_for_agent(payload.session_id, record=history_record)

    async def event_generator():
        """生成本轮 SSE 事件并保存已完成对话。

        根据页内映射选择直调工具或由 Agent 选工具。跨回复片段按 tool_call_id 更新工具卡。
        完成轮次写入 SQLite 后发出 done 事件。
        """
        segments: list[dict[str, Any]] = []  # 收集待落盘的助手片段
        current_segment = _new_segment()
        pending_tools: dict[str, dict[str, Any]] = {}  # 引用原工具卡，跨回复片段更新。
        first_turn = False

        try:
            if route_reference is not None:
                yield _sse("business_route", {**route_reference, "turn_id": turn_id})
            if fixed_reply:
                first_turn = await session_operation(
                    session_manager.save_turn, payload.session_id, payload.message,
                    [{"content": fixed_reply}], turn_id, business_route=route_reference,
                )
                if first_turn:
                    await session_operation(session_manager.set_title, payload.session_id, "大桥工程问答")
                yield _sse("done", {"content": fixed_reply, "outcome": route_reference["route"]})
                if first_turn:
                    yield _sse("title", {"session_id": payload.session_id, "title": "大桥工程问答"})
                return
            # 有明确页面引用时先绑定本轮主键；其他问题继续走默认的模型选工具循环。
            if page_turn:
                async def explain(prompt, text, result):
                    async for chunk in agent_manager.explain_tool_result(
                        engineering_prompt(prompt) if engineering else prompt, text, result,
                    ):
                        yield chunk
                source = page_turn.events(question, profile, explain, tool_config=tool_config)
            else:
                if page_reference:
                    yield _sse("page_reference", page_reference)
                source = agent_manager.astream(question, history, record=history_record, tool_config=tool_config)
            async for event in source:
                event_type = event["type"]

                if event_type == "token":
                    current_segment["content"] += event.get("content", "")  # 累积流式文本
                elif event_type == "tool_start":
                    call_id = event["tool_call_id"]
                    call = {
                        "tool_call_id": call_id,
                        "tool": event.get("tool", "tool"),
                        "input": event.get("input", ""),
                        "output": "",
                    }
                    current_segment["tool_calls"].append(call)
                    pending_tools[call_id] = call
                elif event_type == "tool_end":
                    call = pending_tools.pop(event["tool_call_id"], None)
                    if call is not None:
                        call["output"] = event.get("output", "")
                elif event_type == "new_response":
                    if current_segment["content"].strip() or current_segment["tool_calls"]:
                        segments.append(current_segment)
                    current_segment = _new_segment()  # 保留旧片段，开始下一段回复
                elif event_type == "done":
                    if not current_segment["content"].strip() and event.get("content"):
                        current_segment["content"] = event["content"]  # 无流式文本时用完整内容兜底
                    if current_segment["content"].strip() or current_segment["tool_calls"]:
                        segments.append(current_segment)

                    # 整轮提交后才能发送 done，页面引用和工具输出随消息一起入库。
                    first_turn = await session_operation(
                        session_manager.save_turn, payload.session_id, payload.message, segments, turn_id,
                        page_reference=page_reference, business_route=route_reference,
                    )

                data = {key: value for key, value in event.items() if key != "type"}  # type 用作 SSE 事件名
                yield _sse(event_type, data)  # 交给响应框架发送；之后仍可恢复执行

                if event_type == "done" and first_turn:
                    title = _scenario_title(profile, page_turn, segments)
                    if not title and engineering:
                        title = "大桥工程问答"
                    elif not title:
                        title = await agent_manager.generate_title(payload.message)  # 通用标题兜底
                    await session_operation(session_manager.set_title, payload.session_id, title)
                    yield _sse(  # 同一响应流继续发送 title
                        "title",
                        {"session_id": payload.session_id, "title": title},
                    )
        except HTTPException as exc:
            yield _sse("error", {"error": str(exc.detail), "status": exc.status_code})
        except Exception as exc:
            if engineering:
                logger.warning("bridge chat failed turn_id=%s type=%s", turn_id, type(exc).__name__)
                yield _sse("error", {"error": "工程助手本轮执行失败，请重试。", "code": "bridge_chat_failed"})
            else:
                yield _sse("error", {"error": str(exc)})  # 兼容旧聊天入口的错误信息

    if payload.stream:
        return StreamingResponse(event_generator(), media_type="text/event-stream")  # 返回后由框架消费生成器

    final_text = ""
    async for raw_event in event_generator():  # 非流式分支自行消费同一生成器
        if raw_event.startswith("event: done"):
            final_text = raw_event  # 兼容现有非流式响应中的完整 done 事件。
        elif raw_event.startswith("event: error") and not final_text:
            data = json.loads(raw_event.splitlines()[1].removeprefix("data: "))
            raise HTTPException(status_code=data.get("status", 500), detail=data["error"])
    return JSONResponse({"content": final_text})
