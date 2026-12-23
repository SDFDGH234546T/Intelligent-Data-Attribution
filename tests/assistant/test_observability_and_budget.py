"""验证 ObservabilityMiddleware 与 BudgetGuardMiddleware 行为。"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain.agents.middleware.types import (
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.assistant.agents.middleware.budget_guard import (
    BudgetGuardExceededError,
    BudgetGuardMiddleware,
    EvalEarlyStop,
    is_discovery_sql,
)
from app.assistant.agents.middleware.observability import (
    ObservabilityMiddleware,
    turn_metrics_scope,
)
from app.shared.config.app_config import cfg


def test_observability_middleware_collects_tokens_and_sql_summary() -> None:
    emitted: list[tuple[str, dict]] = []

    def fake_emit(event_type: str, payload: dict) -> None:
        emitted.append((event_type, payload))

    reply = AIMessage(
        content="ok",
        tool_calls=[{"id": "t1", "name": "execute_sql", "args": {"sql": "SELECT 1", "purpose": "test"}}],
        usage_metadata={
            "input_tokens": 1000,
            "output_tokens": 200,
            "total_tokens": 1200,
            "input_token_details": {"cache_read": 400},
            "output_token_details": {"reasoning": 120},
        },
    )
    model = FakeMessagesListChatModel(responses=[reply])
    request = ModelRequest(model=model, messages=[HumanMessage(content="查销量")])
    obs = ObservabilityMiddleware("explorer")

    tool_req = ToolCallRequest(
        tool_call={
            "id": "t1",
            "name": "execute_sql",
            "args": {"sql": "SELECT count(*) FROM orders", "purpose": "计数"},
        },
        tool=None,
        state={},
        runtime=MagicMock(),
    )
    tool_resp = ToolMessage(
        content=json.dumps({"status": "success", "row_count": 1, "columns": ["cnt"]}),
        tool_call_id="t1",
        name="execute_sql",
    )

    async def run():
        with (
            patch(
                "app.assistant.agents.middleware.observability.emit_trace_event",
                side_effect=fake_emit,
            ),
            patch.object(cfg.log, "trace_log_llm_messages", False),
            turn_metrics_scope() as collector,
        ):
            await obs.awrap_model_call(
                request, AsyncMock(return_value=ModelResponse(result=[reply]))
            )
            await obs.awrap_tool_call(tool_req, AsyncMock(return_value=tool_resp))
            return collector.emit_summary()

    summary = asyncio.run(run())
    assert [e[0] for e in emitted] == ["llm_call", "tool_call", "turn_summary"]
    llm_payload = emitted[0][1]
    assert llm_payload["usage"] == {
        "input_tokens": 1000,
        "cache_read_tokens": 400,
        "cache_miss_tokens": 600,
        "output_tokens": 200,
        "reasoning_tokens": 120,
        "total_tokens": 1200,
    }
    assert summary["tokens_total"]["cache_read"] == 400
    assert summary["tokens_total"]["reasoning"] == 120
    assert len(summary["sql_history"]) == 1
    assert summary["sql_history"][0]["row_count"] == 1


def test_budget_guard_limits_calls_and_early_stops_on_business_sql() -> None:
    assert is_discovery_sql("SHOW TABLES") is True
    assert is_discovery_sql("SELECT * FROM information_schema.tables") is True
    assert is_discovery_sql("SELECT count(*) FROM dwd_trade_order_detail_di") is False

    reply = AIMessage(content="ok")
    model = FakeMessagesListChatModel(responses=[reply])
    req = ModelRequest(model=model, messages=[HumanMessage(content="hi")])

    # 生产护栏：超出抛出 BudgetGuardExceededError
    prod_guard = BudgetGuardMiddleware("planner", max_llm_calls=1)

    async def run_prod():
        await prod_guard.awrap_model_call(
            req, AsyncMock(return_value=ModelResponse(result=[reply]))
        )
        with pytest.raises(BudgetGuardExceededError):
            await prod_guard.awrap_model_call(
                req, AsyncMock(return_value=ModelResponse(result=[reply]))
            )

    asyncio.run(run_prod())

    # L2 评测模式：拦截 shell、放行 SHOW TABLES、业务 SQL 早停、超预算 EvalEarlyStop
    eval_guard = BudgetGuardMiddleware(
        "explorer",
        max_llm_calls=2,
        early_stop_on_business_sql=True,
        early_stop_on_budget=True,
        blocked_tools=("shell",),
    )

    async def run_eval():
        with turn_metrics_scope() as collector:
            blocked_res = await eval_guard.awrap_tool_call(
                ToolCallRequest(
                    tool_call={"id": "c1", "name": "shell", "args": {"command": "ls"}},
                    tool=None,
                    state={},
                    runtime=MagicMock(),
                ),
                AsyncMock(),
            )
            assert isinstance(blocked_res, ToolMessage)
            assert blocked_res.status == "error"
            assert len(collector.blocked_tool_attempts) == 1

            # SHOW TABLES 不触发早停
            ok_msg = ToolMessage(
                content='{"status": "success"}', tool_call_id="c2", name="execute_sql"
            )
            res2 = await eval_guard.awrap_tool_call(
                ToolCallRequest(
                    tool_call={"id": "c2", "name": "execute_sql", "args": {"sql": "SHOW TABLES"}},
                    tool=None,
                    state={},
                    runtime=MagicMock(),
                ),
                AsyncMock(return_value=ok_msg),
            )
            assert res2 is ok_msg

            # 业务 SQL 执行报错时不触发早停（保留最多 3 次纠错重试机会）
            err_msg = ToolMessage(
                content='{"status": "error", "message": "unknown column"}',
                tool_call_id="c2b",
                name="execute_sql",
            )
            res_err = await eval_guard.awrap_tool_call(
                ToolCallRequest(
                    tool_call={
                        "id": "c2b",
                        "name": "execute_sql",
                        "args": {"sql": "SELECT bad_col FROM orders"},
                    },
                    tool=None,
                    state={},
                    runtime=MagicMock(),
                ),
                AsyncMock(return_value=err_msg),
            )
            assert res_err is err_msg

            # 业务 SQL 执行成功触发 EvalEarlyStop
            with pytest.raises(EvalEarlyStop) as exc_info:
                await eval_guard.awrap_tool_call(
                    ToolCallRequest(
                        tool_call={
                            "id": "c3",
                            "name": "execute_sql",
                            "args": {"sql": "SELECT 1 FROM orders"},
                        },
                        tool=None,
                        state={},
                        runtime=MagicMock(),
                    ),
                    AsyncMock(return_value=ok_msg),
                )
            assert exc_info.value.reason == "business_sql_executed"

    asyncio.run(run_eval())


def test_planner_budget_guard_degrades_subagent_budget_exceeded() -> None:
    planner_guard = BudgetGuardMiddleware("planner", max_llm_calls=6)

    async def run():
        req = ToolCallRequest(
            tool_call={
                "id": "t_sub",
                "name": "task",
                "args": {"subagent_type": "explorer", "description": "核验数据"},
            },
            tool=None,
            state={},
            runtime=MagicMock(),
        )
        degraded = await planner_guard.awrap_tool_call(
            req,
            AsyncMock(side_effect=BudgetGuardExceededError("explorer", 10)),
        )
        assert isinstance(degraded, ToolMessage)
        assert degraded.status == "error"
        assert "explorer" in str(degraded.content)
        assert "10" in str(degraded.content)

        # EvalEarlyStop 不应被拦截
        with pytest.raises(EvalEarlyStop):
            await planner_guard.awrap_tool_call(
                req,
                AsyncMock(
                    side_effect=EvalEarlyStop("budget_exceeded", agent_name="explorer")
                ),
            )

        # Planner 禁止 read_file 读取 .html（防止 Base64 截断死循环），但放行 .json
        html_req = ToolCallRequest(
            tool_call={
                "id": "t_html",
                "name": "read_file",
                "args": {"file_path": "/data/abc/report.html"},
            },
            tool=None,
            state={},
            runtime=MagicMock(),
        )
        html_res = await planner_guard.awrap_tool_call(html_req, AsyncMock())
        assert isinstance(html_res, ToolMessage)
        assert html_res.status == "error"
        assert "Base64" in str(html_res.content)

        py_req = ToolCallRequest(
            tool_call={
                "id": "t_py",
                "name": "read_file",
                "args": {"file_path": "/data/abc/scripts/render_report_v1.py"},
            },
            tool=None,
            state={},
            runtime=MagicMock(),
        )
        py_res = await planner_guard.awrap_tool_call(py_req, AsyncMock())
        assert isinstance(py_res, ToolMessage)
        assert py_res.status == "error"

        json_req = ToolCallRequest(
            tool_call={
                "id": "t_json",
                "name": "read_file",
                "args": {"file_path": "/data/abc/evidence/summary.json"},
            },
            tool=None,
            state={},
            runtime=MagicMock(),
        )
        ok_msg = ToolMessage(content="{}", tool_call_id="t_json", name="read_file")
        json_res = await planner_guard.awrap_tool_call(
            json_req, AsyncMock(return_value=ok_msg)
        )
        assert json_res is ok_msg

    asyncio.run(run())
