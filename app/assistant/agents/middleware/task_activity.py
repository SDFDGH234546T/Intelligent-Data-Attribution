# 文件：app/assistant/agents/middleware/task_activity.py
"""发布内置 task 的开始、完成、失败和取消状态。"""

# =====================================================================
# 课堂骨架。配套完整实现：../app_assistant/agents/middleware/task_activity.py（63 行，
# 每个方法都有步骤注释和数据示例，课前预习、课后 diff 都看它）。
#
# 用法：
#   【主动实现】的方法：课上跟着步骤提示补实现，写完和完整实现对照。
#   【直接解读】的方法：代码就在下面，带步骤注释，读懂即可，不用写。
#
# 为什么有的写、有的不写：
#   要写的 = 藏着设计决策的方法——谁占资源、失败怎么报、并发怎么限、
#            身份从哪来。这些决策写错，整个模块的行为就错。
#   给全的 = 纯搬运——逐字段拷贝、参数转发、一行装配，逐行写没有
#            教学价值，读懂注释就够了。
# =====================================================================

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from app.assistant.agents.context import (
    SubagentStatusActivity,
)
from app.shared.contracts.analysis import AGENT_TYPES


class TaskActivityMiddleware(AgentMiddleware):
    """只转发任务状态；任务选择、执行和结果处理由内置 task 完成。

    这个中间件不实现委派，只做一件事：在 task 工具调用的前后各发一条状态事件，
    让前端能显示“Explorer 正在跑”。委派本身是 deepagents 内置的 task 工具
    """

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """【主动实现】转发 task 工具的开始、结束、失败与取消状态。"""
        # 业务场景：前端要显示"Explorer 正在跑"，但委派本身由 deepagents 的 task 完成，
        #           这里只负责在调用前后各发一条状态事件。
        # 被谁调：langchain 中间件机制在每次工具执行前后触发——每条 task 工具调用
        #         一次（非 task 工具也会进本方法，三道判断后原样放行）；
        #         Planner 每委派一个 Specialist 就是一次
        # 参数：
        #   request: ToolCallRequest —— 本次工具调用上下文：request.tool_call 含
        #   name / id / args（args 里 subagent_type 是角色名）；request.runtime
        #   提供 stream_writer（写 LangGraph custom 流）
        #   handler: Callable —— 下游，执行真正的 task 委派并返回
        #   ToolMessage | Command[Any]
        # 返回：
        #   ToolMessage | Command[Any] —— handler 的结果原样返回（失败也先发事件再上抛）
        # 怎么做（实现步骤）：
        # 1. 三道前置判断，任一不满足就原样 handler(request)：
        #    不是 task 工具 / 没有 call id / subagent_type 不在三个角色里
        # 2. 先写 running
        # 3. 执行 handler：CancelledError → 写 cancelled 再抛；其他异常 → 写 failed 再抛
        # 4. 正常返回也要判：ToolMessage 且 status=="error" 记 failed，否则 completed
        #    数据流：writer → LangGraph custom 流 → 03_13 的 SSE 端点读出
        #    → 前端 subagent_status 事件（delegation_id 配对开始/完成）
        # 例：task 失败时不抛异常，只返回 status="error" 的 ToolMessage，靠第 4 步才报成 failed
        if request.tool_call["name"] != "task":
            return await handler(request)
        call_id = request.tool_call["id"]
        if call_id is None:
            return await handler(request)
        agent_type = request.tool_call["args"].get("subagent_type")
        if agent_type not in AGENT_TYPES:
            return await handler(request)
        # stream_writer 把事件写进 LangGraph 的 custom 流，
        # 03_13 的 SSE 端点从这条流里读出来转成 subagent_status 事件
        writer = request.runtime.stream_writer
        writer(SubagentStatusActivity(call_id, agent_type, "running"))
        try:
            result = await handler(request)
        except asyncio.CancelledError:
            writer(SubagentStatusActivity(call_id, agent_type, "cancelled"))
            raise
        except Exception:
            writer(SubagentStatusActivity(call_id, agent_type, "failed"))
            raise
        else:
            # 正常返回也可能是失败：task 工具失败时不抛异常，而是返回一条
            # status='error' 的 ToolMessage。两种都要判，否则失败会被报成 completed
            failed = isinstance(result, ToolMessage) and result.status == "error"
            writer(
                SubagentStatusActivity(
                    call_id, agent_type, "failed" if failed else "completed"
                )
            )
            return result