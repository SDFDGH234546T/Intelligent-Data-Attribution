# 文件：app/assistant/agents/middleware/observability.py
"""统一智能体 LLM、工具与回合级结构化可观测中间件。"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import (
    ModelRequest,
    ModelResponse,
    ResponseT,
    ToolCallRequest,
)
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.types import Command
from langgraph.typing import ContextT

from app.shared.config.app_config import cfg
from app.shared.observability.log import emit_trace_event

_MAX_ARG_STR_BYTES = 8192


def _truncate_value(value: Any) -> Any:
    """对超长字符串参数做安全截断，防止单条日志过大。"""
    if isinstance(value, str):
        raw = value.encode("utf-8", errors="replace")
        if len(raw) <= _MAX_ARG_STR_BYTES:
            return value
        truncated = raw[:_MAX_ARG_STR_BYTES].decode("utf-8", errors="ignore")
        return {
            "preview": truncated,
            "truncated_bytes": len(raw) - _MAX_ARG_STR_BYTES,
        }
    if isinstance(value, list):
        return [_truncate_value(item) for item in value[:50]]
    if isinstance(value, dict):
        return {str(k): _truncate_value(v) for k, v in value.items()}
    return value


def _message_chars(message: AnyMessage) -> int:
    """估算单条 LangChain 消息的字符数。"""
    content = message.content
    if isinstance(content, str):
        total = len(content)
    elif isinstance(content, list):
        total = sum(
            len(json.dumps(item, ensure_ascii=False, default=str))
            for item in content
        )
    else:
        total = len(str(content))
    if isinstance(message, AIMessage) and message.tool_calls:
        total += len(json.dumps(message.tool_calls, ensure_ascii=False, default=str))
    return total


def _chars_by_role(
    messages: list[AnyMessage],
    system_prompt: str | None = None,
) -> dict[str, int]:
    """按消息角色统计输入字符数。"""
    counts: dict[str, int] = defaultdict(int)
    if system_prompt:
        counts["system"] += len(system_prompt)
    for msg in messages:
        if isinstance(msg, SystemMessage):
            counts["system"] += _message_chars(msg)
        elif isinstance(msg, HumanMessage):
            counts["human"] += _message_chars(msg)
        elif isinstance(msg, AIMessage):
            counts["ai"] += _message_chars(msg)
        elif isinstance(msg, ToolMessage):
            counts["tool"] += _message_chars(msg)
        else:
            counts["other"] += _message_chars(msg)
    return dict(counts)


def _extract_ai_message(response: Any) -> AIMessage | None:
    """从 ModelResponse 或直接返回值中提取 AIMessage。"""
    if isinstance(response, AIMessage):
        return response
    if isinstance(response, ModelResponse) and response.result:
        last = response.result[-1]
        if isinstance(last, AIMessage):
            return last
    return None


def _extract_usage(ai_msg: AIMessage | None) -> dict[str, int]:
    """从 AIMessage.usage_metadata 提取完整 Token 明细。"""
    if ai_msg is None:
        return {
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_miss_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
        }
    meta = getattr(ai_msg, "usage_metadata", None) or {}
    input_tokens = int(meta.get("input_tokens") or 0)
    output_tokens = int(meta.get("output_tokens") or 0)
    total_tokens = int(meta.get("total_tokens") or (input_tokens + output_tokens))
    input_details = meta.get("input_token_details") or {}
    output_details = meta.get("output_token_details") or {}
    cache_read = int(input_details.get("cache_read") or 0)
    reasoning = int(output_details.get("reasoning") or 0)
    cache_miss = max(0, input_tokens - cache_read)
    return {
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read,
        "cache_miss_tokens": cache_miss,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning,
        "total_tokens": total_tokens,
    }


def _extract_model_name(request: ModelRequest[Any], ai_msg: AIMessage | None) -> str:
    """尽最大可能提取模型标识名称。"""
    if ai_msg is not None:
        resp_meta = getattr(ai_msg, "response_metadata", None) or {}
        if name := resp_meta.get("model_name") or resp_meta.get("model"):
            return str(name)
    model_obj = getattr(request, "model", None)
    for attr in ("model_name", "model"):
        if val := getattr(model_obj, attr, None):
            return str(val)
    return "unknown"


def _parse_tool_result(
    tool_name: str,
    result: Any,
    args: dict[str, Any],
) -> tuple[int, str, dict[str, Any], str | None]:
    """解析工具返回体积、状态、业务指标与错误信息。"""
    if isinstance(result, ToolMessage):
        status = "error" if result.status == "error" else "ok"
        content = result.content
    elif isinstance(result, Command):
        status = "ok"
        content = str(result)
    else:
        status = "ok"
        content = result

    if isinstance(content, str):
        raw_text = content
        result_bytes = len(raw_text.encode("utf-8", errors="replace"))
        parsed_json: dict[str, Any] | None = None
        if raw_text.lstrip().startswith("{"):
            try:
                loaded = json.loads(raw_text)
                if isinstance(loaded, dict):
                    parsed_json = loaded
            except json.JSONDecodeError:
                parsed_json = None
    else:
        raw_text = json.dumps(content, ensure_ascii=False, default=str)
        result_bytes = len(raw_text.encode("utf-8", errors="replace"))
        parsed_json = content if isinstance(content, dict) else None

    metrics: dict[str, Any] = {}
    error_msg: str | None = None

    if parsed_json is not None:
        if parsed_json.get("status") == "error":
            status = "error"
            error_msg = str(parsed_json.get("message") or "tool returned error")

        if tool_name == "recall_context":
            tables = parsed_json.get("tables") or {}
            metrics_map = parsed_json.get("metrics") or {}
            metrics = {
                "table_count": len(tables) if isinstance(tables, dict) else 0,
                "column_count": (
                    sum(
                        len((t or {}).get("columns") or {})
                        for t in tables.values()
                        if isinstance(t, dict)
                    )
                    if isinstance(tables, dict)
                    else 0
                ),
                "metric_count": len(metrics_map) if isinstance(metrics_map, dict) else 0,
            }
        elif tool_name == "execute_sql":
            validation = parsed_json.get("validation") or {}
            columns = parsed_json.get("columns") or []
            metrics = {
                "purpose": args.get("purpose"),
                "guard_valid": False if parsed_json.get("validation") else (status == "ok"),
                "guard_issues": validation.get("issues") if isinstance(validation, dict) else None,
                "permission_denied": parsed_json.get("code") == "permission_denied",
                "row_count": parsed_json.get("row_count"),
                "column_count": len(columns) if isinstance(columns, list) else None,
            }

    if status == "error" and error_msg is None:
        error_msg = raw_text[:300]

    return result_bytes, status, metrics, error_msg


@dataclass(slots=True)
class TurnMetricsCollector:
    """回合级聚合指标收集器，用于输出 turn_summary。"""

    start_time: float = field(default_factory=time.perf_counter)
    total_llm_rounds: int = 0
    total_tool_calls: int = 0
    tokens_total: dict[str, int] = field(
        default_factory=lambda: {
            "input": 0,
            "cache_read": 0,
            "output": 0,
            "reasoning": 0,
            "total": 0,
        }
    )
    by_agent: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_tool: dict[str, dict[str, Any]] = field(default_factory=dict)
    sql_history: list[dict[str, Any]] = field(default_factory=list)
    blocked_tool_attempts: list[dict[str, Any]] = field(default_factory=list)

    def next_agent_round(self, agent_name: str) -> int:
        """获取并递增某角色的调用轮次序号。"""
        entry = self.by_agent.setdefault(
            agent_name,
            {
                "llm_rounds": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "latency_ms": 0.0,
            },
        )
        entry["llm_rounds"] += 1
        self.total_llm_rounds += 1
        return int(entry["llm_rounds"])

    def record_llm(
        self,
        agent_name: str,
        *,
        usage: dict[str, int],
        latency_ms: float,
    ) -> None:
        """累加单次 LLM 调用的 Token 与耗时。"""
        entry = self.by_agent.setdefault(
            agent_name,
            {
                "llm_rounds": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "latency_ms": 0.0,
            },
        )
        entry["input_tokens"] += usage["input_tokens"]
        entry["cache_read_tokens"] += usage["cache_read_tokens"]
        entry["output_tokens"] += usage["output_tokens"]
        entry["reasoning_tokens"] += usage["reasoning_tokens"]
        entry["latency_ms"] = round(entry["latency_ms"] + latency_ms, 2)

        self.tokens_total["input"] += usage["input_tokens"]
        self.tokens_total["cache_read"] += usage["cache_read_tokens"]
        self.tokens_total["output"] += usage["output_tokens"]
        self.tokens_total["reasoning"] += usage["reasoning_tokens"]
        self.tokens_total["total"] += usage["total_tokens"]

    def record_tool(
        self,
        tool_name: str,
        *,
        latency_ms: float,
        result_bytes: int,
        status: str,
        args: dict[str, Any],
        metrics: dict[str, Any],
        error: str | None,
    ) -> None:
        """累加单次工具调用统计，并记录 SQL 执行轨迹。"""
        self.total_tool_calls += 1
        entry = self.by_tool.setdefault(
            tool_name,
            {"count": 0, "latency_ms": 0.0, "result_bytes": 0, "error_count": 0},
        )
        entry["count"] += 1
        entry["latency_ms"] = round(entry["latency_ms"] + latency_ms, 2)
        entry["result_bytes"] += result_bytes
        if status == "error":
            entry["error_count"] += 1

        if tool_name == "execute_sql":
            self.sql_history.append(
                {
                    "seq": len(self.sql_history) + 1,
                    "sql": str(args.get("sql") or ""),
                    "purpose": args.get("purpose"),
                    "status": status,
                    "row_count": metrics.get("row_count"),
                    "permission_denied": bool(metrics.get("permission_denied")),
                    "error": error,
                }
            )

    def record_blocked_tool(self, agent_name: str, tool_name: str, reason: str) -> None:
        """记录评测或护栏拦截的工具调用尝试。"""
        self.blocked_tool_attempts.append(
            {"agent": agent_name, "tool_name": tool_name, "reason": reason}
        )

    def build_summary(
        self,
        *,
        status: str = "ok",
        error: str | None = None,
    ) -> dict[str, Any]:
        """构建 turn_summary 事件载荷。"""
        return {
            "status": status,
            "total_latency_ms": round((time.perf_counter() - self.start_time) * 1000.0, 2),
            "total_llm_rounds": self.total_llm_rounds,
            "total_tool_calls": self.total_tool_calls,
            "tokens_total": dict(self.tokens_total),
            "by_agent": {k: dict(v) for k, v in self.by_agent.items()},
            "by_tool": {k: dict(v) for k, v in self.by_tool.items()},
            "sql_history": list(self.sql_history),
            "blocked_tool_attempts": list(self.blocked_tool_attempts),
            "error": error,
        }

    def emit_summary(
        self,
        *,
        status: str = "ok",
        error: str | None = None,
    ) -> dict[str, Any]:
        """发送 turn_summary 事件并返回汇总字典。"""
        summary = self.build_summary(status=status, error=error)
        emit_trace_event("turn_summary", summary)
        return summary


_TURN_METRICS_CTX: ContextVar[TurnMetricsCollector | None] = ContextVar(
    "turn_metrics_collector", default=None
)


def get_current_turn_metrics() -> TurnMetricsCollector | None:
    """获取当前回合的聚合指标收集器。"""
    return _TURN_METRICS_CTX.get()


@contextmanager
def turn_metrics_scope() -> Generator[TurnMetricsCollector]:
    """在当前异步上下文绑定 TurnMetricsCollector。"""
    collector = TurnMetricsCollector()
    token = _TURN_METRICS_CTX.set(collector)
    try:
        yield collector
    finally:
        _TURN_METRICS_CTX.reset(token)


class ObservabilityMiddleware(AgentMiddleware[Any, Any, Any]):
    """记录单个 Agent 的每次 LLM 调用与工具调用明细。"""

    def __init__(self, agent_name: str) -> None:
        self._agent_name = agent_name
        self._local_round = 0

    def _next_round(self) -> int:
        collector = get_current_turn_metrics()
        if collector is not None:
            return collector.next_agent_round(self._agent_name)
        self._local_round += 1
        return self._local_round

    def _emit_llm_event(
        self,
        request: ModelRequest[Any],
        response: Any,
        *,
        round_index: int,
        latency_ms: float,
        error: BaseException | None = None,
    ) -> None:
        ai_msg = _extract_ai_message(response) if error is None else None
        usage = _extract_usage(ai_msg)
        model_name = _extract_model_name(request, ai_msg)
        sys_prompt = getattr(request, "system_prompt", None)
        sys_text = sys_prompt if isinstance(sys_prompt, str) else None
        tool_calls = (
            [tc.get("name") for tc in (ai_msg.tool_calls or []) if isinstance(tc, dict)]
            if ai_msg is not None
            else []
        )

        payload: dict[str, Any] = {
            "agent": self._agent_name,
            "model": model_name,
            "round_index": round_index,
            "latency_ms": round(latency_ms, 2),
            "status": "error" if error is not None else "ok",
            "input_messages_count": len(request.messages),
            "input_chars_by_role": _chars_by_role(request.messages, sys_text),
            "usage": usage,
            "tool_calls_emitted": tool_calls,
            "error": f"{type(error).__name__}: {error}" if error is not None else None,
        }
        if cfg.log.trace_log_llm_messages:
            payload["messages_preview"] = [
                {
                    "type": type(m).__name__,
                    "chars": _message_chars(m),
                    "content": _truncate_value(m.content),
                }
                for m in request.messages
            ]
        emit_trace_event("llm_call", payload)

        collector = get_current_turn_metrics()
        if collector is not None:
            collector.record_llm(
                self._agent_name, usage=usage, latency_ms=latency_ms
            )

    def _emit_tool_event(
        self,
        request: ToolCallRequest,
        result: Any,
        *,
        latency_ms: float,
        error: BaseException | None = None,
    ) -> None:
        tool_name = str(request.tool_call.get("name") or "unknown")
        call_id = request.tool_call.get("id")
        raw_args = request.tool_call.get("args")
        args = raw_args if isinstance(raw_args, dict) else {}

        if error is not None:
            result_bytes = 0
            status = "error"
            metrics: dict[str, Any] = {}
            err_msg = f"{type(error).__name__}: {error}"
        else:
            result_bytes, status, metrics, err_msg = _parse_tool_result(
                tool_name, result, args
            )

        emit_trace_event(
            "tool_call",
            {
                "agent": self._agent_name,
                "tool_name": tool_name,
                "call_id": call_id,
                "latency_ms": round(latency_ms, 2),
                "status": status,
                "args_summary": _truncate_value(args),
                "result_bytes": result_bytes,
                "result_est_tokens": max(1, result_bytes // 4) if result_bytes else 0,
                "metrics": metrics,
                "error": err_msg,
            },
        )
        collector = get_current_turn_metrics()
        if collector is not None:
            collector.record_tool(
                tool_name,
                latency_ms=latency_ms,
                result_bytes=result_bytes,
                status=status,
                args=args,
                metrics=metrics,
                error=err_msg,
            )

    def wrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], ModelResponse[ResponseT]],
    ) -> ModelResponse[Any]:
        round_index = self._next_round()
        start = time.perf_counter()
        try:
            response = handler(request)
        except Exception as exc:
            self._emit_llm_event(
                request,
                None,
                round_index=round_index,
                latency_ms=(time.perf_counter() - start) * 1000.0,
                error=exc,
            )
            raise
        self._emit_llm_event(
            request,
            response,
            round_index=round_index,
            latency_ms=(time.perf_counter() - start) * 1000.0,
        )
        return response

    async def awrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]],
    ) -> ModelResponse[ResponseT] | AIMessage | Any:
        round_index = self._next_round()
        start = time.perf_counter()
        try:
            response = await handler(request)
        except Exception as exc:
            self._emit_llm_event(
                request,
                None,
                round_index=round_index,
                latency_ms=(time.perf_counter() - start) * 1000.0,
                error=exc,
            )
            raise
        self._emit_llm_event(
            request,
            response,
            round_index=round_index,
            latency_ms=(time.perf_counter() - start) * 1000.0,
        )
        return response

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        start = time.perf_counter()
        try:
            result = await handler(request)
        except Exception as exc:
            self._emit_tool_event(
                request,
                None,
                latency_ms=(time.perf_counter() - start) * 1000.0,
                error=exc,
            )
            raise
        self._emit_tool_event(
            request,
            result,
            latency_ms=(time.perf_counter() - start) * 1000.0,
        )
        return result
