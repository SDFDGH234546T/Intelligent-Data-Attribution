# 文件：app/assistant/agents/middleware/message_context.py
"""将用户消息接收时间投影到模型请求。"""

from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import ExtendedModelResponse
from langchain.agents.middleware.types import (
    AgentMiddleware,
    ModelRequest,
    ModelResponse, ResponseT,
)
from langchain_core.messages import AnyMessage, HumanMessage, AIMessage
from langgraph.typing import ContextT


class MessageContextMiddleware(AgentMiddleware[Any, Any, Any]):

    def wrap_model_call(self, request: ModelRequest[ContextT],
                        handler: Callable[[ModelRequest[ContextT]], ModelResponse[ResponseT]]) -> ModelResponse[Any]:
        return handler(request.override(messages=_project_messages(request.messages)))

    async def awrap_model_call(self, request: ModelRequest[ContextT],
                               handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]]) -> \
    ModelResponse[ResponseT] | AIMessage | ExtendedModelResponse[ResponseT]:
        return await handler(request.override(messages=_project_messages(request.messages)))


def _project_messages(messages: list[AnyMessage]) -> list[AnyMessage]:
    """向用户消息添加时间提示，不改写持久化消息。"""
    # 被谁调：wrap_model_call / awrap_model_call 各调一次（每次模型调用必经）；
    #         两个包装方法共享这一份投影实现
    # 参数：
    #   messages: list[AnyMessage] —— 将发给模型的全部历史消息，来自 request.messages；
    #   其中用户消息的 additional_kwargs["received_at"] 是落库时记的接收时间（str）
    # 返回：
    #   list[AnyMessage] —— 新列表：用户消息换成带时间块的浅拷贝，
    #   其余消息原对象原样放回；原列表与原对象都不被修改
    # 怎么做（逐条判断，只改用户消息）：
    #   1. 遍历 messages，读 additional_kwargs.get("received_at")
    #   2. 是 HumanMessage 且 received_at 是 str 才处理：content 统一转成 block 列表
    #      （str 包成 [{"type":"text","text":…}]），再前置时间块
    #      {"type":"text","text":"当前时间：…"}
    #   3. model_copy(update={"content":…}) 浅拷贝改字段——checkpoint 里存的还是原文
    #   4. 其余消息直接 append 原对象
    #   数据流：request.messages → 本函数产新列表 → override → 只影响模型可见的那份
    # 例：用户消息 content="查一下销量" → 模型看到
    #     [{"当前时间：…"}, {"查一下销量"}]，前端与库里仍是原文
    projected: list[AnyMessage] = []
    for message in messages:
        received_at = message.additional_kwargs.get("received_at")
        if isinstance(message, HumanMessage) and isinstance(received_at, str):
            # content 可能是 str，也可能是 block 列表。统一转成列表再前置时间块，
            # 两种形状最终都变成同一种结构，模型侧不用分支
            content = (
                [{"type": "text", "text": message.content}]
                if isinstance(message.content, str)
                else list(message.content)
            )
            timestamp = {
                "type": "text",
                "text": f"当前时间：{received_at}",
            }
            # model_copy 是浅拷贝改字段：原消息对象不动，checkpoint 里存的还是原文。
            # 时间块放在最前面，模型先读到“现在是什么时候”，再读用户问题
            projected.append(
                message.model_copy(update={"content": [timestamp, *content]})
            )
            continue
        projected.append(message)
    return projected
