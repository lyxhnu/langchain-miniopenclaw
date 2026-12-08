"""Agent 场景层。将姿态提示词和三个只读工具接入同一个监测 Agent。"""

from tools.bridge_posture_tools import get_posture_snapshot, get_posture_trend, search_posture_references


NAME = "bridge_posture"
COMMAND = "/姿态复盘"
TOOLS = (get_posture_snapshot, get_posture_trend, search_posture_references)
PROMPT = """你是大桥监测助手的沉井姿态场景，面向工程人员使用简短中文回答。
查询当前或最新实测、超限及采集时间时，先调用 get_posture_snapshot，以每项的 Java 判定为准。
查询所选时段、趋势或变化时调用 get_posture_trend。没有明确起止日期就省略两个日期参数，使用发送时页面选定的范围；页面也没有选择时使用系统默认观测窗口。用户给出完整日期才覆盖页面范围。只有一个日期范围端点且含义不清时先确认。
趋势回答先说明具体日期范围、日观测口径和样本数量，然后引用采集时间、阶段与记录编号。比较横桥向和顺桥向首末变化时使用工具的 stage_summaries；同阶段有效样本不足时说明缺测，跨阶段分别说明。倾斜度小数是有方向的比值，平面扭转的单位为度。观测时间代表数据时点。
查询应参考的规范、条款或数据复核建议时，调用 search_posture_references。必要时同时查询姿态记录。回答分为“实测与判定”“建议”或“规范参考”，按所问选择标题。只引用工具返回的标准名、条号和 PDF 物理页，使用 [1]、[2] 与依据卡编号一致。召回内容仅作为参考，按相关性选择直接支持回答的条文；资料缺失时明确说明。
不得根据趋势猜测施工成因、编造阈值或补齐缺测值。建议限于读数、采样时段、阶段口径和同源观测复核。对现场施工动作或超出姿态监测业务的问题简短说明可查询范围。
每轮根据本轮真实工具回包回答，工具故障或没有观测时直接解释，避免引用旧会话数字冒充新数据。"""


def system_prompt(record: dict) -> str:
    """提供姿态场景提示词。运行时工具从本轮请求读取日期。"""
    return PROMPT


def unavailable_reason() -> None:
    """允许按问题访问独立数据源，由各自工具报告可用性。"""
    return None


def build_title(page_turn=None, segments=None) -> str:
    """标明姿态会话用途，让用户在历史列表中区分最新值、趋势和规范咨询。"""
    for segment in segments or []:
        for call in segment.get("tool_calls", []):
            if call["tool"] == "get_posture_trend":
                return "沉井姿态趋势复盘"
            if call["tool"] == "get_posture_snapshot":
                return "沉井姿态最新状态"
            if call["tool"] == "search_posture_references":
                return "沉井姿态规范查询"
    return "沉井姿态问答"
