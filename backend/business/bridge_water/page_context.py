"""Agent 会话与工具编排层：将发送当时的井孔与卡片快照解析为本轮只读查询，核验主键并发布真实工具事件。"""

import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, StringConstraints

from business.bridge_water.guidance import Guidance
from business.bridge_water.service import WarningDetail, WarningId, summarize_warning_card
from tools.bridge_water_tools import DETAIL_TOOL, GUIDANCE_TOOL, TRIGGER_TOOL


class VisibleWarning(BaseModel):
    """同一条 Java 分页记录上的展示编号和真实预警主键。"""

    display_no: int = Field(gt=0)
    warning_id: WarningId


class WaterPageContext(BaseModel):
    """水位页面一次发送的有限快照，表内井孔编号与测点主键分别使用。"""

    well_no: int | None = Field(default=None, gt=0)
    start_date: date | None = None
    end_date: date | None = None
    page: int = Field(ge=1)
    status: Literal["ready", "loading", "empty", "error"]
    warnings: Annotated[list[VisibleWarning], Field(max_length=10)]


@dataclass(frozen=True)
class PageTurn:
    """本轮页面引用的解析结果。

    保存已确认的井号、页码和目标预警。页面问题可以直接答复时，reply 保存答复或核对提示。
    """

    well_no: int | None
    reply: str = ""
    row: VisibleWarning | None = None
    page: int | None = None
    historical: bool = False

    def reference(self) -> dict:
        """提取本轮使用的页面引用。返回当前井号、页码和已选中预警的展示编号及业务主键。"""
        ref = {"well_no": self.well_no, "page": self.page}
        if self.row:
            ref.update(self.row.model_dump())
        return ref

    async def events(self, question, profile, explain, *, tool_config=None):
        """执行已定位预警的页面直调流程。

        参数 question 和 profile 提供业务意图与提示词，explain 用于生成对已核对结果的解释。
        tool_config 传递本轮召回策略。逐个产出页面引用、工具返回、正文与完成事件。
        """
        yield {"type": "page_reference", **self.reference()}
        if self.reply:
            yield {"type": "done", "content": self.reply}
            return
        tool = question_tool(question)
        args = {"warning_id": self.row.warning_id}
        # 页面直调绕过 LangChain，由后端为这次调用生成同一个关联 ID。
        tool_call_id = uuid4().hex
        yield {"type": "tool_start", "tool_call_id": tool_call_id, "tool": tool.name, "input": json.dumps(args)}
        result = json.loads(await tool.ainvoke(args, config=tool_config))
        if not result.get("error") and (
            result.get("warning_id") != self.row.warning_id or str(result.get("well_no")) != str(self.well_no)
        ):
            result = {"error": "page_mismatch", "detail": "详情中的井号或主键与页面快照不符，请刷新预警列表重新核对。"}
        yield {"type": "tool_end", "tool_call_id": tool_call_id,
               "tool": tool.name, "output": json.dumps(result, ensure_ascii=False)}
        # 处置正文和依据复用同一条助手消息，实时显示与历史回放共用工具回包。
        if tool is not GUIDANCE_TOOL:
            yield {"type": "new_response"}
        if result.get("error"):
            yield {"type": "done", "content": result["detail"]}
            return
        if tool is GUIDANCE_TOOL:
            guidance = Guidance.model_validate(result)
            reason = "## 原因\n" + guidance_reason(guidance)
            yield {"type": "token", "content": reason}
            suggestions = await guidance_suggestions(guidance, profile.GUIDANCE_PROMPT, question, explain)
            advice = "\n\n## 建议\n" + "\n".join(f"{i}. {item}" for i, item in enumerate(suggestions, 1))
            yield {"type": "token", "content": advice}
            yield {"type": "done", "content": reason + advice}
            return
        # Vue 卡片按钮提交固定问题。按已验证的规则结果生成短摘要，原因追问继续用模型解释。
        if CARD_OVERVIEW.fullmatch(question.strip()):
            summary = summarize_warning_card(WarningDetail.model_validate(result))
            yield {"type": "token", "content": summary}
            yield {"type": "done", "content": summary}
            return
        parts = []
        # 卡片映射也已保存在消息上；仅在卡片概览中加简短标识，字段和原因追问直接回答。
        if not self.historical and tool is DETAIL_TOOL and "解释" in question:
            label = f"卡片 {self.row.display_no}（预警 {self.row.warning_id}）　"
            parts.append(label)
            yield {"type": "token", "content": label}
        async for text in explain(profile.PROMPT, question, result):
            parts.append(text)
            yield {"type": "token", "content": text}
        yield {"type": "done", "content": "".join(parts)}


class Suggestion(BaseModel):
    """模型只填写复核动作和本轮条款编号。"""

    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    citation: Annotated[int, Field(strict=True, gt=0)] | None = None


class GuidanceSuggestions(BaseModel):
    """限制每次处置回答的条数。"""

    suggestions: Annotated[list[Suggestion], Field(min_length=1, max_length=2)]


def guidance_reason(guidance: Guidance) -> str:
    """直接展示快照的当前规则复算；缺值时保留待核实说明。"""
    rule = guidance.current_rule
    if rule is None or rule.absolute_difference is None:
        return "施工阶段或计算所需的快照数据缺失，暂无法复核触发条件。"
    quantity = "井内水位与泥面高程" if guidance.stage == 1 else "井内水位与地下水位均值"
    difference = format(rule.absolute_difference.normalize(), "f")
    relation = "小于" if rule.below_threshold else "未小于"
    conclusion = "满足" if rule.below_threshold else "未满足"
    mismatch = f"复算值与已存差值 {guidance.difference_data} 不一致。" if rule.matches_saved_difference is False else ""
    return (f"第{guidance.stage}阶段比较{quantity}。本次绝对差为 {difference}，"
            f"{relation}阈值 {rule.threshold}，{conclusion}当前触发条件。{mismatch}")


async def guidance_suggestions(guidance: Guidance, prompt, question, explain) -> list[str]:
    """按已核对证据生成数据复核建议。

    guidance 提供预警快照、核查动作和编号条款，prompt、question、explain 用于向模型取结构化建议。
    返回通过编号与内容校验的建议列表。无证据或校验异常时使用已有数据复核项。
    """
    checks = guidance.checks[:2]
    if not guidance.public_references:
        return checks
    payload = {"warning_id": guidance.warning_id, "stage": guidance.stage,
               "observation_id": guidance.observation_id, "checks": checks,
               "references": [dict(citation=i, title=ref.title, clause=ref.clause,
                                   pdf_pages=ref.pdf_pages, excerpt=ref.excerpt)
                              for i, ref in enumerate(guidance.public_references, 1)]}
    try:
        raw = ""
        async for chunk in explain(prompt, question, payload):
            raw += chunk
            if len(raw) > 2000:
                raise ValueError("处置模型输出过长")
        raw = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", raw, flags=re.I)
        suggestions = GuidanceSuggestions.model_validate_json(raw).suggestions
        items = []
        for item in suggestions:
            if (item.citation is not None and item.citation > len(guidance.public_references)
                    or re.search(r"[\r\n\[\]<>]|到场|调配人员|人员安排|上报|响应时限|解除|停工|复工|加水|抽水|补水", item.text)):
                raise ValueError("处置建议超出本轮范围或引用未知条款")
            label = f" [{item.citation}]" if item.citation is not None else ""
            items.append(item.text + label)
        return items
    except Exception as exc:
        logging.getLogger(__name__).warning("处置建议回退 warning_id=%s error=%s", guidance.warning_id, type(exc).__name__)
        return checks


CARD_OVERVIEW = re.compile(r"解释当前页面预警\s*\d+\s*号[。？?]?")
NUM = r"[0-9]+|[零〇一二两三四五六七八九十百]+"
PAGE = re.compile(r"页面|界面|当前页|本页|这页|列表|卡片|序号|屏幕|当前.{0,5}预警")
WELL = re.compile(r"(?:几号|哪(?:一)?(?:个|口|号)?|多少号)井|井(?:孔|口)?(?:号|编号).*(?:多少|什么|几)|井(?:孔|口)?是多少")
DB = re.compile(r"(?:主键|数据库(?:编号|号|id)?|预警\s*id|\bid)\s*[为是:=：#]?\s*\d+", re.I)
POSITION = re.compile(rf"第\s*({NUM})\s*(?:条|张|个)")
LABEL = re.compile(rf"(?:预警|序号|编号|卡片)(?:号|序号|编号)?\s*[为是:#]?\s*第?\s*({NUM})|(?:第\s*)?({NUM})\s*号\s*(?:水位)?预警")


def numeral(text: str) -> int:
    """转换常用中文卡片编号；非法或超长编号返回当前页不可能包含的值。"""
    if len(text) > 18:
        return -1
    if text.isdecimal():
        return int(text)
    digits = "零一二三四五六七八九"
    text = text.replace("两", "二").replace("〇", "零")
    if not re.fullmatch(r"([一二三四五六七八九]百零?)?([一二三四五六七八九]?十)?[零一二三四五六七八九]?", text):
        return -1
    total = 0
    for unit, scale in (("百", 100), ("十", 10)):
        if unit in text:
            left, text = text.split(unit)
            total += (digits.index(left) if left else 1) * scale
            text = text.lstrip("零")
    return total + (digits.index(text) if text else 0)


def asks_trigger_reason(question: str) -> bool:
    """识别页内的触发原因和报警时差提问；普通水位对话仍由模型依工具描述选取。"""
    return bool(re.search(
        r"(为什么|为何|怎么|咋|什么原因|什么条件).{0,16}(触发|报警|预警|告警)"
        r"|(触发|预警|报警|告警).{0,12}(原因|依据|条件|间隔|相隔|多久)"
        r"|^(原因[呢是什么？?]*|为什么[呢？?]*)$|采集.{0,10}(到|距|和).{0,6}(预警|报警).{0,6}(多久|多长|间隔)",
        question.strip(),
    ))


def question_tool(question: str):
    """按页面追问的业务意图选择工具。

    参数 question 是用户问题。返回处置、触发原因或详情工具。
    """
    if re.search(r"解决|应对|处置|措施|怎么办|咋办|处理|复测|复核|如何做|怎么做|怎样做", question):
        return GUIDANCE_TOOL
    return TRIGGER_TOOL if asks_trigger_reason(question) else DETAIL_TOOL


def verified_warning(call: dict) -> dict | None:
    """仅信任本场景已知工具的成功输出，并核对入参主键，兼容仅保存回包的旧记录。"""
    if call.get("tool") not in (DETAIL_TOOL.name, TRIGGER_TOOL.name, GUIDANCE_TOOL.name):
        return None
    try:
        result = json.loads(call.get("output", ""))
        args = call.get("input")
        if isinstance(args, str) and args:
            args = json.loads(args)
    except (ValueError, TypeError):
        return None
    if not isinstance(result, dict) or result.get("error") or type(result.get("warning_id")) is not int:
        return None
    if args and (not isinstance(args, dict) or args.get("warning_id") != result["warning_id"]):
        return None
    return result


def previous_page_turn(record: dict) -> PageTurn | None:
    """只重用最近成功工具结果对应的那轮映射；忽略查空和中断的记录。"""
    verified = None
    for message in reversed(record.get("messages", [])):
        for call in reversed(message.get("tool_calls") or []):
            if verified is None:
                verified = verified_warning(call)
        if message.get("role") == "user" and verified:
            ref = message.get("page_reference") or {}
            if ref.get("warning_id") == verified["warning_id"] and str(ref.get("well_no")) == str(verified.get("well_no")):
                return PageTurn(ref["well_no"], row=VisibleWarning.model_validate(ref), page=ref.get("page"), historical=True)
            return None
    return None


def resolve_page_turn(question: str, ctx: WaterPageContext | None, record: dict, *,
                      allow_history: bool = False) -> PageTurn | None:
    """解析用户提问指向的页面预警。

    参数 question 是本轮问题，ctx 是发送时的页面快照，record 用于查找本会话过去已核对的映射。
    allow_history 允许全局助手在离开水位页面后仍承接已核对的水位卡片。
    返回 PageTurn 或 None。返回 None 时由常规 Agent 处理该轮。
    """
    text = unicodedata.normalize("NFKC", question)
    explicit = PAGE.search(text)
    position = POSITION.search(text)
    labels = [numeral(a or b) for a, b in LABEL.findall(text)]
    # “当前页的 1 号”可省略“预警”；排除“1 号井”，避免把井孔号当成卡片。
    if explicit and not labels:
        labels = [numeral(n) for n in re.findall(rf"({NUM})\s*号(?!\s*井)", text)]
    database_id = DB.search(text)
    if database_id and not (explicit and (labels or position)):
        return None
    refers_back = re.search(r"刚才|上次|上一条|刚刚|刚查|这条|那条", text)
    # 无编号的“为什么触发”承接本会话已核实的卡片；带数字的提问继续按显式编号解析。
    bare_followup = question_tool(text) is not DETAIL_TOOL and not re.search(r"[0-9]", text)
    if not explicit and (refers_back or bare_followup) and not position and not labels:
        return previous_page_turn(record) if ctx or allow_history else None
    well = ctx.well_no if ctx else None
    page = ctx.page if ctx else None
    if (WELL.search(text) or re.fullmatch(r".{0,12}(?:井孔号|井口号|选井|井号)[？?]?", text)) and not (position or labels or "预警" in text):
        answer = f"当前水位监测页选中的是 {well} 号井。" if well else "本轮没有收到页面选井信息。"
        return PageTurn(well, answer, page=page)
    if not (explicit or position):
        # “预警 1 号”可能既是展示序号也是主键；既有明确的数据库编号用法继续可用。
        if ctx and labels and any(n <= 10 or any(r.display_no == n for r in ctx.warnings) for n in labels):
            return PageTurn(well, "请确认指的是页面预警序号，还是数据库预警主键。", page=page)
        return None
    if not (position or labels or any(k in text for k in ("预警", "卡片", "序号", "第"))):
        return None
    if not ctx or not well or ctx.status != "ready":
        reason = {"loading": "预警列表正在加载", "empty": "当前筛选下没有预警", "error": "预警列表读取失败"}
        return PageTurn(well, reason.get(ctx.status if ctx else "", "缺少当前页面映射") + "，请核对页面后再试。", page=page)
    named_well = re.search(rf"({NUM})\s*号井", text)
    if named_well and numeral(named_well[1]) != well:
        return PageTurn(well, f"页面选中的是 {well} 号井，请先核对要查看的井孔。", page=page)
    if len(labels) > 1 or len(POSITION.findall(text)) > 1:
        return PageTurn(well, "请一次指定当前页面的一张预警卡片。", page=page)
    if position:
        n = numeral(position[1])
        candidates = ctx.warnings[n-1:n] if 1 <= n <= len(ctx.warnings) else []
    elif labels:
        candidates = [r for r in ctx.warnings if r.display_no == labels[0]]
    else:
        return PageTurn(well, "请提供当前页卡片上显示的预警序号。", page=page)
    if len(candidates) != 1:
        return PageTurn(well, "当前页无法唯一定位该序号，请核对卡片编号和页码。", page=page)
    row = candidates[0]
    if database_id:
        digits = re.search(r"\d+$", database_id[0])[0]
        if len(digits) > 19 or int(digits) != row.warning_id:
            return PageTurn(well, "所写数据库主键与该卡片的映射不一致，请核对当前列表。", page=page)
    if sum(r.display_no == row.display_no or r.warning_id == row.warning_id for r in ctx.warnings) != 1:
        return PageTurn(well, "当前页预警映射重复，请刷新列表后再试。", page=page)
    return PageTurn(well, row=row, page=page)
