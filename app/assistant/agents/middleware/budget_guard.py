# 文件：app/assistant/agents/middleware/budget_guard.py
"""确定性模型调用次数上限与评测早停护栏中间件。"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Collection
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import (
    ModelRequest,
    ModelResponse,
    ResponseT,
    ToolCallRequest,
)
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command
from langgraph.typing import ContextT

from app.assistant.agents.middleware.observability import get_current_turn_metrics

_DISCOVERY_SQL_RE = re.compile(
    r"^\s*(?:SHOW\s+TABLES\b|SELECT\b.*\bFROM\s+information_schema\.)",
    re.IGNORECASE | re.DOTALL,
)


def _is_sql_success_or_terminal(result: Any) -> bool:
    """判断 execute_sql 返回是否为成功或不可重试的权限拒绝。"""
    if isinstance(result, ToolMessage):
        if result.status == "error":
            return False
        content = result.content
    else:
        content = result
    if isinstance(content, str) and content.lstrip().startswith("{"):
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                return (
                    parsed.get("status") == "success"
                    or parsed.get("code") == "permission_denied"
                )
        except json.JSONDecodeError:
            return False
    return False


def is_discovery_sql(sql: str) -> bool:
    """判断 SQL 是否为元信息探测语句（SHOW TABLES / information_schema）。"""
    return bool(_DISCOVERY_SQL_RE.match(sql or ""))


class EvalEarlyStop(Exception):
    """L2 评测受控早停信号（业务 SQL 执行完成或预算耗尽）。"""

    def __init__(
        self,
        reason: str,
        *,
        agent_name: str,
        sql: str | None = None,
    ) -> None:
        self.reason = reason
        self.agent_name = agent_name
        self.sql = sql
        super().__init__(f"eval early stop ({reason}) at agent={agent_name}")


class BudgetGuardExceededError(RuntimeError):
    """生产运行超出单角色 LLM 调用次数上限。"""

    def __init__(self, agent_name: str, max_calls: int) -> None:
        self.agent_name = agent_name
        self.max_calls = max_calls
        super().__init__(
            f"Agent '{agent_name}' exceeded max LLM calls budget ({max_calls})"
        )


class BudgetGuardMiddleware(AgentMiddleware[Any, Any, Any]):
    """按角色强制限制 LLM 调用次数，并支持评测阶段工具拦截与业务 SQL 早停。"""

    def __init__(
        self,
        agent_name: str,
        *,
        max_llm_calls: int | None = None,
        early_stop_on_business_sql: bool = False,
        early_stop_on_budget: bool = False,
        blocked_tools: Collection[str] = (),
        blocked_subagents: Collection[str] = (),
    ) -> None:
        self._agent_name = agent_name
        self._max_llm_calls = max_llm_calls
        self._early_stop_on_business_sql = early_stop_on_business_sql
        self._early_stop_on_budget = early_stop_on_budget
        self._blocked_tools = frozenset(blocked_tools)
        self._blocked_subagents = frozenset(blocked_subagents)
        self._llm_calls = 0

    def _check_llm_budget(self) -> None:
        if self._max_llm_calls is not None and self._llm_calls >= self._max_llm_calls:
            if self._early_stop_on_budget:
                raise EvalEarlyStop("budget_exceeded", agent_name=self._agent_name)
            raise BudgetGuardExceededError(self._agent_name, self._max_llm_calls)
        self._llm_calls += 1

    def wrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], ModelResponse[ResponseT]],
    ) -> ModelResponse[Any]:
        self._check_llm_budget()
        return handler(request)

    async def awrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]],
    ) -> ModelResponse[ResponseT] | AIMessage | Any:
        self._check_llm_budget()
        return await handler(request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        tool_name = str(request.tool_call.get("name") or "")
        call_id = str(request.tool_call.get("id") or "")
        args = request.tool_call.get("args") or {}

        if tool_name in self._blocked_tools:
            if collector := get_current_turn_metrics():
                collector.record_blocked_tool(
                    self._agent_name, tool_name, "blocked_tool"
                )
            return ToolMessage(
                content=f"工具 {tool_name} 在当前阶段已禁用，请直接完成当前职责。",
                tool_call_id=call_id,
                name=tool_name,
                status="error",
            )

        if tool_name == "task" and self._blocked_subagents:
            subagent_type = str(args.get("subagent_type") or "")
            if subagent_type in self._blocked_subagents:
                if collector := get_current_turn_metrics():
                    collector.record_blocked_tool(
                        self._agent_name,
                        f"task:{subagent_type}",
                        "blocked_subagent",
                    )
                return ToolMessage(
                    content=f"子智能体 {subagent_type} 在当前阶段未启用，请直接汇总当前结果。",
                    tool_call_id=call_id,
                    name=tool_name,
                    status="error",
                )

        result = await handler(request)

        if self._early_stop_on_business_sql and tool_name == "execute_sql":
            sql = str(args.get("sql") or "")
            if (
                sql.strip()
                and not is_discovery_sql(sql)
                and _is_sql_success_or_terminal(result)
            ):
                raise EvalEarlyStop(
                    "business_sql_executed",
                    agent_name=self._agent_name,
                    sql=sql,
                )

        return result
