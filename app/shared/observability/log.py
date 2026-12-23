from __future__ import annotations

import json
import sys
import traceback
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from app.shared.config.app_config import cfg
from app.shared.observability import context

if TYPE_CHECKING:
    from loguru import Record

LOG_DIR = Path(__file__).parents[3] / "logs"
_JSON_LINE_KEY = "_json_line"
_TRACE_EVENT_KEY = "_trace_event"
_TRACE_PAYLOAD_KEY = "_trace_payload"


def _build_log_payload(record: Record) -> dict[str, Any]:
    """构造结构化日志载荷。"""
    name = record.get("name") or ""
    function = record.get("function") or ""
    line = record.get("line") or ""
    location = f"{name}:{function}:{line}" if name or function or line else ""

    payload = {
        "time": record["time"].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "level": record["level"].name,
        "location": location,
        "method": context.method_ctx.get(),
        "path": context.path_ctx.get(),
        "user_id": context.user_id_ctx.get(),
        "message": record["message"],
        "request_id": context.request_id_ctx.get(),
        "trace_id": context.trace_id_ctx.get(),
        "client_ip": context.client_ip_ctx.get(),
    }
    payload.update(
        {
            key: value
            for key, value in record["extra"].items()
            if key != _JSON_LINE_KEY and key not in payload
        }
    )

    exc_info = record.get("exception")
    if exc_info and exc_info.value is not None:
        payload["exception"] = "".join(
            traceback.format_exception(
                exc_info.type,
                exc_info.value,
                exc_info.traceback,
            )
        )

    return {
        key: value
        for key, value in payload.items()
        if value is not None and value != ""
    }


def _json_formatter(record: Record) -> str:
    """序列化单行 JSON 且不追加 Loguru 异常文本。"""
    record["extra"][_JSON_LINE_KEY] = json.dumps(
        _build_log_payload(record),
        ensure_ascii=False,
        default=str,
    )
    return f"{{extra[{_JSON_LINE_KEY}]}}\n"


def _console_formatter(record: Record) -> str:
    """按白名单渲染控制台上下文与原生异常。"""
    template = (
        "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
        "<level>{level:^8}</level> | "
        "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
        "<level>{message}</level>"
    )
    extra = record["extra"]

    context_fields = [
        f"{key}={{extra[{key}]}}"
        for key in (
            "status",
            "problem_type",
            "exc_type",
            "index_name",
            "document_id",
            "document_ids",
            "resource_key",
            "stage",
        )
        if extra.get(key) is not None and extra.get(key) != ""
    ]
    if context_fields:
        template += "\n  <cyan>context:</cyan> " + " ".join(context_fields)
    if extra.get("detail") is not None and extra.get("detail") != "":
        template += "\n  <yellow>detail:</yellow> <level>{extra[detail]}</level>"

    return template + "\n{exception}"


def _is_trace_record(record: Record) -> bool:
    """判断是否为结构化智能体 Trace 事件。"""
    return bool(record["extra"].get(_TRACE_EVENT_KEY))


def _is_app_record(record: Record) -> bool:
    """过滤掉结构化 Trace 事件，避免混入常规应用日志。"""
    return not _is_trace_record(record)


def _trace_json_formatter(record: Record) -> str:
    """序列化单行结构化 Trace JSON。"""
    payload = record["extra"].get(_TRACE_PAYLOAD_KEY) or {}
    record["extra"][_JSON_LINE_KEY] = json.dumps(
        payload,
        ensure_ascii=False,
        default=str,
    )
    return f"{{extra[{_JSON_LINE_KEY}]}}\n"


def emit_trace_event(event_type: str, payload: dict[str, Any]) -> None:
    """发送一条结构化 Trace 事件至 agent_trace_*.jsonl。"""
    if not cfg.log.trace_enabled:
        return
    base: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "event_type": event_type,
        "trace_id": context.trace_id_ctx.get(),
        "conversation_id": context.conversation_id_ctx.get(),
        "user_id": context.user_id_ctx.get(),
        "eval_run_id": context.eval_run_id_ctx.get(),
        "case_id": context.case_id_ctx.get(),
    }
    merged = {
        k: v
        for k, v in {**base, **payload}.items()
        if v is not None and v != ""
    }
    logger.bind(
        **{_TRACE_EVENT_KEY: True, _TRACE_PAYLOAD_KEY: merged}
    ).info(event_type)


@cache
def setup_logger() -> None:
    """初始化日志配置。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handlers: list[dict[str, Any]] = [
        {
            "sink": sys.stdout,
            "level": cfg.log.level,
            "format": _console_formatter,
            "filter": _is_app_record,
            "colorize": True,
            "backtrace": False,
            "diagnose": False,
            "catch": True,
            "enqueue": True,
        },
        {
            "sink": str(LOG_DIR / "{time:YYYY-MM-DD}.jsonl"),
            "level": cfg.log.level,
            "format": _json_formatter,
            "filter": _is_app_record,
            "rotation": cfg.log.rotation,
            "encoding": "utf-8",
            "backtrace": False,
            "diagnose": False,
            "catch": True,
            "enqueue": True,
        },
    ]
    if cfg.log.trace_enabled:
        handlers.append(
            {
                "sink": str(LOG_DIR / "agent_trace_{time:YYYY-MM-DD_HH-mm-ss}.jsonl"),
                "level": "INFO",
                "format": _trace_json_formatter,
                "filter": _is_trace_record,
                "rotation": cfg.log.trace_rotation,
                "retention": cfg.log.trace_retention,
                "encoding": "utf-8",
                "backtrace": False,
                "diagnose": False,
                "catch": True,
                "enqueue": True,
            }
        )
    logger.configure(handlers=cast(Any, handlers))
