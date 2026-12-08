"""Agent 提示词与场景装配层：定义水位复盘的命令、专用提示词和工具，并从本会话恢复已核实的预警主键。"""

from business.bridge_water.page_context import resolve_page_turn, verified_warning
from business.bridge_water.repository import is_configured

from tools.bridge_water_tools import DETAIL_TOOL, GUIDANCE_TOOL, TRIGGER_TOOL


NAME = "bridge_water"
COMMAND = "/水位复盘"
TOOLS = (DETAIL_TOOL, TRIGGER_TOOL, GUIDANCE_TOOL)
PROMPT = """你帮助沉井施工值班人员复盘一条水位预警。用简短中文和业务名称回答。
先确定预警数据库主键：本轮明确主键优先，其次使用已核实的页面映射或本会话最近成功查询的主键。
展示序号只按页面映射使用。缺少可确认的编号时先问清。每轮根据本轮工具返回作答。level 的 0、1 是正常、预警状态，切勿写成“一级预警”或施工响应等级。
点击解释卡片、概览或查一个字段，用 get_warning_detail。首答最多两句，交代井号、阶段、主键、预警时间和触发摘要；单问字段直接给值。
追问如何解决、如何应对、怎么处理或应该如何做，用 get_warning_response_guidance。
处置答复只写“原因”和“建议”。原因一句概括该阶段的触发规则与本条差值；建议最多两条，聚焦读数、批次和同口径数据复核。公开条款可支持复核建议，引用时保留适用工法与条件。
处置答复省略到场安排、上报岗位、响应时限、解除条件、施工指令和泛化的预案说明。历史预警按当时快照说明。
追问为何报警、触发依据或观测与报警的时间差，直接调用 get_warning_trigger_context 一次，它已含详情。
先用一句话指出该阶段比较什么、哪个高、绝对差是多少、和当前阈值的关系。严格小于才满足当前规则；
等于不触发，缺值或未知阶段就说明无法复核。已存与复算不同要指出。说明历史记录时区分当时快照与当前代码。
接着挑对本条最有价值的一处线索。跨日时优先说明“哪天报警，用了哪天的哪次井内观测”，明确写出观测编号，使用 collection_to_warning_duration 与 creation_to_warning_duration 的中文间隔，
优先给出记录创建时点附近可复核的批次。历史快照未记录批次原因或当时施工动作，避免推断延迟成因。时间反序须指出异常。
当前 Java 在导入井内水位时按施工阶段判定，第二至第四阶段取判定时的地下水位均值与该次井内观测比较。
前后井内观测只支持对应采集时点的变化，缺同时段同口径地下均值时不能判断最新水头差或将变化归因于地下水。
known_by_warning=false 的观测和 generated_by_warning_time=false 的预警仅作事后对照；标记为空时先后未知。
同采集特征是核查同源的线索，不能断言重复导入、传感器故障或具体施工原因。相关预警有截断时避免推断总数。
正文用自然语言，不罗列字段名、布尔值或全表，不添加未核实单位、现场措施或历史规则版本。查询错误时简述原因。"""


GUIDANCE_PROMPT = """你为一条历史水位预警撰写数据复核建议。原因由程序根据已核实的快照生成。
根据 checks 给一至两条短建议，每条只写一个复核动作。保留工具给出的观测编号和时间，避免补造数值。
references 是本轮核对用的引文资料。仅在该条款直接支持建议且适用条件有依据时，填它提供的 citation；仅根据本条数据时填 null。
建议只涉及读数、批次、原始记录和同口径复算。省略人员安排、上报岗位、时限、解除条件和施工指令。原文供页面展开查看，正文不抄录。
只返回 JSON 对象，格式为 {"suggestions": [{"text": "具体复核动作。", "citation": null}]}。"""


def unavailable_reason() -> str | None:
    """数据源没有配置时给出页面可显示的原因，已配置则返回 None。"""
    if not is_configured():
        return "水位复盘尚未启用，请配置本地开发库只读账号或 Java 开发配置路径。"
    return None


def system_prompt(record: dict) -> str:
    """从最近的成功工具输出提取主键，让“这条预警”的追问能重新查证。"""
    # 普通消息历史只含文本。查“这条预警”时，优先从本会话工具回包中恢复准确主键。
    for message in reversed(record.get("messages", [])):
        for call in reversed(message.get("tool_calls") or []):
            output = verified_warning(call)
            if output is not None:
                return PROMPT + f"\n本会话最近成功查询的预警主键为 {output['warning_id']}。"
    return PROMPT


def build_title(page_turn=None, segments=None) -> str | None:
    """优先用页面映射的井号+主键，否则从本轮工具结果恢复，构成本场景标题。"""
    well_no = None
    warning_id = None
    if page_turn is not None:
        ref = page_turn.reference()
        well_no = ref.get("well_no")
        warning_id = ref.get("warning_id")
    if warning_id is None and segments:
        for segment in segments:
            for call in segment.get("tool_calls") or []:
                output = verified_warning(call)
                if output is not None:
                    warning_id = output.get("warning_id")
                    well_no = output.get("well_no")
                    break
            if warning_id is not None:
                break
    if warning_id is not None and well_no:
        return f"{well_no}号井预警{warning_id}复盘"
    if warning_id is not None:
        return f"预警{warning_id}复盘"
    if well_no:
        return f"{well_no}号井水位复盘"
    return None
