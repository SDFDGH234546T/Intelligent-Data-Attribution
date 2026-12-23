"""验证结构化 Trace 事件输出、过滤隔离及配置默认值。"""

import json
from unittest.mock import patch

from loguru import logger

from app.shared.config.app_config import cfg
from app.shared.observability import context, log


def test_trace_event_filter_separates_app_and_trace_logs(tmp_path) -> None:
    app_lines: list[str] = []
    trace_lines: list[str] = []

    app_id = logger.add(
        lambda msg: app_lines.append(str(msg)),
        filter=log._is_app_record,
        format="{message}",
    )
    trace_id = logger.add(
        lambda msg: trace_lines.append(str(msg)),
        filter=log._is_trace_record,
        format=log._trace_json_formatter,
    )

    t_tok = context.trace_id_ctx.set("trace-abc")
    c_tok = context.conversation_id_ctx.set("conv-123")
    e_tok = context.eval_run_id_ctx.set("eval-v0")
    case_tok = context.case_id_ctx.set("smoke_001")
    try:
        logger.info("normal app log")
        with patch.object(cfg.log, "trace_enabled", True):
            log.emit_trace_event("llm_call", {"agent": "explorer", "round_index": 1})
    finally:
        context.case_id_ctx.reset(case_tok)
        context.eval_run_id_ctx.reset(e_tok)
        context.conversation_id_ctx.reset(c_tok)
        context.trace_id_ctx.reset(t_tok)
        logger.remove(app_id)
        logger.remove(trace_id)

    assert len(app_lines) == 1
    assert "normal app log" in app_lines[0]
    assert len(trace_lines) == 1
    parsed = json.loads(trace_lines[0])
    assert parsed["event_type"] == "llm_call"
    assert parsed["trace_id"] == "trace-abc"
    assert parsed["conversation_id"] == "conv-123"
    assert parsed["eval_run_id"] == "eval-v0"
    assert parsed["case_id"] == "smoke_001"
    assert parsed["agent"] == "explorer"
    assert parsed["round_index"] == 1


def test_config_has_trace_and_budget_defaults() -> None:
    assert cfg.log.trace_enabled is True
    assert cfg.log.trace_rotation == "20MB"
    assert cfg.log.trace_retention == "14 days"
    assert cfg.agent.budget.planner_max_llm_calls == 6
    assert cfg.agent.budget.explorer_max_llm_calls == 10
