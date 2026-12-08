"""Agent 编排层。装配模型、提示词和工具，将 LangChain 消息转成带调用 ID 的会话事件。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain.agents import create_agent
from langchain_core.runnables import RunnableConfig
from langchain_openai import ChatOpenAI
from langsmith import tracing_context

try:
    from langchain_deepseek import ChatDeepSeek
except ImportError:  # pragma: no cover - optional dependency at runtime
    ChatDeepSeek = None

from config import get_settings, runtime_config
from graph.memory_indexer import memory_indexer
from graph.prompt_builder import build_system_prompt
from graph.scenarios import SCENARIOS, engineering_prompt
from graph.session_manager import SessionManager
from tools import get_all_tools


def _stringify_content(content: Any) -> str:
    """将消息或片段内容统一提取为文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":  # 只拼接文本块
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content or "")


class AgentManager:
    """Agent 编排管理器。

    负责恢复会话场景、装配模型和工具，并将 LangChain 的执行结果转换为聊天事件。
    """

    def __init__(self) -> None:
        """保留工作目录、会话管理器和默认工具的位置，实际资源在启动时准备。"""
        self.base_dir: Path | None = None
        self.session_manager: SessionManager | None = None
        self.tools = []

    def initialize(self, base_dir: Path) -> None:
        """应用启动时准备目录、会话与工具。"""
        self.base_dir = base_dir
        self.session_manager = SessionManager(base_dir)
        self.tools = get_all_tools(base_dir)  # 注册工具，不立即执行

    def _build_chat_model(self):
        """创建模型客户端，尚未发起推理。"""
        settings = get_settings()  # 使用缓存的模型配置

        if settings.llm_provider == "deepseek":
            if ChatDeepSeek is None:
                raise RuntimeError("langchain-deepseek is not installed")
            if not settings.llm_api_key:
                raise RuntimeError("Missing API key for provider deepseek")
            return ChatDeepSeek(
                model=settings.llm_model,
                api_key=settings.llm_api_key,
                base_url=settings.llm_base_url,
                temperature=0,
            )

        if not settings.llm_api_key:
            raise RuntimeError(f"Missing API key for provider {settings.llm_provider}")

        return ChatOpenAI(  # 其他厂商通过兼容接口接入
            model=settings.llm_model,
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            temperature=0,
        )

    def system_prompt_for(self, record: dict) -> str:
        """按记录中的场景生成系统提示词，供推理、消息查看和 Token 估算复用。"""
        if self.base_dir is None:
            raise RuntimeError("AgentManager is not initialized")
        profile = SCENARIOS.get(record.get("scenario"))
        if profile:
            prompt = profile.system_prompt(record)
            return engineering_prompt(prompt) if record.get("engineering_turn") else prompt
        return build_system_prompt(self.base_dir, runtime_config.get_rag_mode())

    async def explain_tool_result(self, prompt: str, question: str, result: dict):
        """逐字解释已查证的单条工具结果，模型无需再次猜测主键或访问其他记录。"""
        messages = [
            ("system", prompt + "\n本轮工具已完成。请针对所问字段依据以下真实工具结果回答。"),
            ("human", question + "\n本轮工具返回：" + json.dumps(result, ensure_ascii=False)),
        ]
        async for chunk in self._build_chat_model().astream(messages):
            text = _stringify_content(chunk.content)
            if text:
                yield text

    def _build_agent(self, record: dict):
        """按会话场景创建 LangChain Agent。

        参数 record 是已恢复的会话记录，用于选择系统提示词和专用工具。
        返回供本轮流式调用的执行图。
        """
        profile = SCENARIOS.get(record.get("scenario"))
        return create_agent(  # 组装模型、工具与提示词；迭代执行时才调用模型
            model=self._build_chat_model(),
            tools=profile.TOOLS if profile else self.tools,
            system_prompt=self.system_prompt_for(record),
        )

    def _build_messages(self, history: list[dict[str, Any]]) -> list[dict[str, str]]:
        """仅恢复用户/助手文本。"""
        messages: list[dict[str, str]] = []
        for item in history:
            role = item.get("role")
            if role not in {"user", "assistant"}:
                continue
            messages.append({"role": role, "content": str(item.get("content", ""))})
        return messages

    def _format_retrieval_context(self, results: list[dict[str, Any]]) -> str:
        """将记忆片段整理为上下文。"""
        lines = ["[RAG retrieved memory context]"]
        for idx, item in enumerate(results, start=1):
            text = str(item.get("text", "")).strip()
            source = str(item.get("source", "memory/MEMORY.md"))
            lines.append(f"{idx}. Source: {source}\n{text}")
        return "\n\n".join(lines)

    async def astream(
        self,
        message: str,
        history: list[dict[str, Any]],
        *,
        record: dict | None = None,
        tool_config: RunnableConfig | None = None,
    ):
        """执行本轮 Agent 并输出流式事件。

        参数 message 是本轮问题，history 是已有上下文，record 提供会话场景。
        tool_config 为请求级执行配置，携带水位召回策略与原问。逐个产出正文、工具及完成事件。
        """
        if self.base_dir is None:
            raise RuntimeError("AgentManager is not initialized")

        record = record or {}
        profile = SCENARIOS.get(record.get("scenario"))
        if profile:
            reason = profile.unavailable_reason()
            if reason:
                yield {"type": "done", "content": reason}
                return
        rag_mode = profile is None and runtime_config.get_rag_mode()
        augmented_history = list(history)  # 复制列表，按需追加记忆
        if rag_mode:  # 请求阶段的 Memory 检索由开关控制
            retrievals = memory_indexer.retrieve(message, top_k=3)
            yield {"type": "retrieval", "query": message, "results": retrievals}  # 先报告检索结果
            if retrievals:
                augmented_history.append(
                    {
                        "role": "assistant",
                        "content": self._format_retrieval_context(retrievals),
                    }
                )

        agent = self._build_agent(record)
        messages = self._build_messages(augmented_history)
        messages.append({"role": "user", "content": message})  # 追加本轮“你好”等输入

        final_content_parts: list[str] = []  # 累积流式文本
        last_ai_message = ""  # 完整 AI 消息作为兜底
        pending_tools: dict[str, dict[str, str]] = {}  # 按调用 ID 关联工具结果
        # 调用大模型！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！
        stream = agent.astream(
            {"messages": messages}, config=tool_config,
            stream_mode=["messages", "updates", "debug"],  # 同时获取文本片段与节点更新
        )
        if profile:
            stream = _without_remote_tracing(stream)
        async for mode, payload in stream:
            if mode == "debug":
                print(payload["type"], payload["payload"].get("name"))
                continue

            if mode == "messages":
                chunk, _metadata = payload
                if profile and _metadata.get("langgraph_node") == "tools":
                    continue  # 工具 JSON 通过 tool_end 返回，正文只展示模型解释
                text = _stringify_content(getattr(chunk, "content", ""))
                if text:
                    final_content_parts.append(text)
                    yield {"type": "token", "content": text}  # 上层 chat.py 再编码为 SSE
                continue

            if mode != "updates":
                continue

            for update in payload.values():
                for agent_message in update.get("messages", []):
                    message_type = getattr(agent_message, "type", "")
                    tool_calls = getattr(agent_message, "tool_calls", []) or []

                    if message_type == "ai" and not tool_calls:
                        candidate = _stringify_content(getattr(agent_message, "content", ""))
                        if candidate:
                            last_ai_message = candidate  # 暂存完整内容，不重复发送

                    if tool_calls:  # 模型提出调用；实际工具执行由框架负责
                        for tool_call in tool_calls:
                            call_id = str(tool_call.get("id") or uuid4().hex)
                            tool_name = str(tool_call.get("name", "tool"))
                            tool_args = tool_call.get("args", "")
                            if not isinstance(tool_args, str):
                                tool_args = json.dumps(tool_args, ensure_ascii=False)
                            pending_tools[call_id] = {
                                "tool": tool_name,
                                "input": str(tool_args),
                            }
                            yield {  # 将调用信息报告给接口层
                                "type": "tool_start",
                                "tool_call_id": call_id,
                                "tool": tool_name,
                                "input": str(tool_args),
                            }

                    if message_type == "tool":  # 收到工具执行结果
                        tool_call_id = str(getattr(agent_message, "tool_call_id", None) or "")
                        pending = pending_tools.pop(  # 按调用 ID 找回名称与输入
                            tool_call_id,
                            {"tool": getattr(agent_message, "name", "tool"), "input": ""},
                        )
                        output = _stringify_content(getattr(agent_message, "content", ""))
                        yield {
                            "type": "tool_end",
                            "tool_call_id": tool_call_id,
                            "tool": pending["tool"],
                            "output": output,
                        }
                        yield {"type": "new_response"}  # 通知接口和前端切换回复片段

        final_content = "".join(final_content_parts).strip() or last_ai_message.strip()  # 拼接文本，缺失时兜底
        yield {"type": "done", "content": final_content}  # chat.py 收到后负责保存会话

    async def generate_title(self, first_user_message: str) -> str:
        """首轮直接调用模型生成标题。"""
        prompt = (
            "请根据用户的第一条消息生成一个中文会话标题。"
            "要求不超过 10 个汉字，不要带引号，不要解释。"
        )
        try:
            response = await self._build_chat_model().ainvoke(  # 等待完整响应，不经过工具循环
                [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": first_user_message},
                ]
            )
            title = _stringify_content(getattr(response, "content", "")).strip()
            return title[:10] or "新会话"
        except Exception:
            return (first_user_message.strip() or "新会话")[:10]  # 模型失败时截取输入兜底

    async def summarize_history(self, messages: list[dict[str, Any]]) -> str:
        """压缩接口使用，普通聊天不调用。"""
        prompt = (
            "请将以下对话压缩成中文摘要，控制在 500 字以内。"
            "重点保留用户目标、已完成步骤、重要结论和未解决事项。"
        )
        lines: list[str] = []
        for item in messages:
            role = item.get("role", "assistant")
            content = str(item.get("content", "") or "")
            if content:
                lines.append(f"{role}: {content}")
        transcript = "\n".join(lines)  # 将历史整理成待摘要文本

        try:
            response = await self._build_chat_model().ainvoke(  # 独立调用模型生成摘要
                [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": transcript},
                ]
            )
            summary = _stringify_content(getattr(response, "content", "")).strip()
            return summary[:500]
        except Exception:
            return transcript[:500]  # 失败时保留截断原文，不等于语义摘要


async def _without_remote_tracing(stream):
    """消费业务流时关闭远程追踪，本地仍可保存工具输入输出并回放。"""
    # 保留本地 SSE 和会话记录，业务工具的查询结果不进入全局 LangSmith 追踪。
    with tracing_context(enabled=False):
        async for item in stream:
            yield item


agent_manager = AgentManager()  # 模块加载时创建，启动时再 initialize
