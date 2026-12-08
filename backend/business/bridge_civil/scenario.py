"""Agent 场景层。通用土木问答只装配公开规范检索工具。"""

from tools.bridge_posture_tools import search_civil_references

NAME = "bridge_civil"
COMMAND = "/土木规范"
TOOLS = (search_civil_references,)


def system_prompt(record: dict) -> str:
    """为通用土木问答设置证据范围。"""
    return ("当前是通用土木规范问答。先调用 search_civil_references 查证。"
            "使用支持结论的已核验公开条文，知识库缺少相关资料时直接说明。"
            "本场景无法查项目实测或告警，不能把公开规范当作项目实况。")


def unavailable_reason() -> None:
    """知识库故障由检索工具返回。"""
    return None


def build_title(page_turn=None, segments=None) -> str:
    """给会话侧栏提供稳定的业务标题。"""
    return "土木工程规范查询"
