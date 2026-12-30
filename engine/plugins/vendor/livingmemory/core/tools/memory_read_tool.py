"""Beta 自主回忆的按 ID 深读工具。

仅在 agent_tools.enable_agentic_recall_beta 开启时注册。按记忆 ID 读取
有效事实与（允许的）保留原文，每次调用都重新校验访问范围与生命周期，
通过 cursor 支持任意位置续读；不做语义搜索，不触发新的 LLM。
"""

import asyncio
from dataclasses import field
from typing import Any

from pydantic.dataclasses import dataclass

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext

from ..base.config_manager import ConfigManager
from .agentic_recall_budget import (
    get_or_create_budget,
    run_within_budget,
    try_consume_call,
)
from .agentic_recall_common import bounded_status, json_result, resolve_tool_access
from .memory_evidence_output import paginate_evidence
from .memory_evidence_reader import read_memory_evidence_core


@dataclass
class MemoryReadTool(FunctionTool[AstrAgentContext]):
    """按 memory_id 深读记忆证据（有效事实 / 保留原文）。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    context: Any = None
    config_manager: ConfigManager | None = None
    memory_engine: Any = None

    name: str = "read_memory_evidence"
    description: str = (
        "按回忆编号 memory_id 细看某一段回忆的完整事实或当时聊过的原话（编号必须来自刚翻出的 recall_long_term_memory，不要自己编编号）。"
        "内容较长时把返回的 next_cursor 传给 cursor 接着往下看。"
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "memory_id": {
                    "type": "integer",
                    "description": "recall_long_term_memory 返回的整数回忆编号。",
                },
                "include_source": {
                    "type": "boolean",
                    "description": "是否一起查看当时留下的对话原话；续读原话分页时保持为 true。",
                    "default": False,
                },
                "cursor": {
                    "type": "string",
                    "description": "上次返回的 next_cursor，用于接着往后看；首次留空。",
                    "default": "",
                },
            },
            "required": ["memory_id"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        memory_id: int,
        include_source: bool = False,
        cursor: str = "",
    ) -> ToolExecResult:
        """按 ID 读取记忆证据。"""
        if (
            self.config_manager is None
            or self.memory_engine is None
            or self.context is None
        ):
            return bounded_status(
                {
                    "memory_id": memory_id,
                    "status": "error",
                    "error": "memory read tool is not initialized",
                }
            )

        (
            event,
            recall_session_id,
            recall_persona_id,
            access_error,
        ) = await resolve_tool_access(self.config_manager, self.context, context)
        if access_error is not None:
            return bounded_status(
                {
                    "memory_id": memory_id,
                    "status": "error",
                    **access_error,
                }
            )

        budget = get_or_create_budget(event, self.config_manager)
        if not try_consume_call(budget):
            return bounded_status(
                {
                    "memory_id": memory_id,
                    "status": "budget_exhausted",
                    "message": "memory tool call budget is used up; answer with evidence already gathered",
                    "remaining_budget": budget.to_status(),
                }
            )

        try:
            result, _, timed_out = await run_within_budget(
                budget,
                lambda: read_memory_evidence_core(
                    memory_engine=self.memory_engine,
                    recall_session_id=recall_session_id,
                    recall_persona_id=recall_persona_id,
                    memory_id=memory_id,
                    include_source=include_source,
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return bounded_status(
                {
                    "memory_id": memory_id,
                    "status": "error",
                    "error": "memory read failed",
                    "remaining_budget": budget.to_status(),
                }
            )
        if timed_out or result is None:
            return bounded_status(
                {
                    "memory_id": memory_id,
                    "status": "budget_exhausted",
                    "message": "memory tool time budget is used up; answer with evidence already gathered",
                    "remaining_budget": budget.to_status(),
                }
            )
        result["remaining_budget"] = budget.to_status()
        try:
            page = paginate_evidence(
                result,
                cursor or "",
                lambda value: len(json_result(value)) <= budget.max_result_chars,
            )
        except ValueError as exc:
            return bounded_status(
                {
                    "memory_id": memory_id,
                    "status": "invalid_query",
                    "error": str(exc),
                    "remaining_budget": budget.to_status(),
                }
            )
        return json_result(page)
