# 文件：app/assistant/api/chat.py

"""会话管理与 Agent SSE 流式交互路由。"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator
from uuid import UUID

from fastapi import APIRouter, Response, status
from fastapi.responses import StreamingResponse
from loguru import logger

from app.assistant import errors as chat_error
from app.assistant.api.dependencies import (
    AgentManagerDep,
    ConversationLifecycleServiceDep,
    ConversationPGRepoDep,
    ConversationRunServiceDep,
    ConversationTasksDep,
    ConversationTurnServiceDep,
    SandboxManagerDep,
)
from app.assistant.models import chat as chat_schema
from app.assistant.services import conversation as conversation_service
from app.identity.api.dependencies import CurrentUserDep
from app.shared.observability import context

router = APIRouter(tags=["chat"])
# 15 秒没事件就发一行注释帧：中间的 Nginx / 网关普遍 30~60 秒断空闲连接，
# 心跳比它短一半，才不会在长工具调用期间被悄悄掐断
_SSE_HEARTBEAT_SECONDS = 15

@router.post("/create", status_code=status.HTTP_201_CREATED)
async def api_create_conversation(
    body: chat_schema.CreateConversationRequest,
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    tasks: ConversationTasksDep,
) -> chat_schema.ConversationResponse:
    """创建新的会话! 返回会话的状态和标题"""
    # 被谁调：前端"新建对话"发起 POST /api/v1/chat/create——每次新建一次
    # 参数：
    #   body: chat_schema.CreateConversationRequest —— initial_message（可空）、
    #   is_draft（草稿标记）
    #   conversation_repo: ConversationPGRepoDep —— 请求级会话仓库（带 session）
    #   current_user: CurrentUserDep —— 登录态；tasks: ConversationTasksDep —— 后台任务入口
    # 返回：
    #   chat_schema.ConversationResponse —— conversation_id / title / update_at /
    #   running=False（刚建必然没在跑）
    # 怎么做（建会话 → 投标题任务 → 返回）：
    #   1. initial_message 去首尾空白
    #   2. conversation_repo.session.begin() 事务里 create：标题直接用首条消息前
    #      64 字顶上（conversations.title 是 String(64)），空消息落默认名"新对话"
    #   3. 有消息且不是草稿 → tasks.generate_title 丢后台，首字延迟不被标题拖慢
    #   4. 日志 + 返回响应
    #   数据流：body → repo.create（库）→ tasks.generate_title（后台）→ 模型改标题；
    #   接口本身只写库 + 提交任务，不碰 Agent
    # 例：initial_message 为空 → 标题"新对话"，不触发标题任务
    user_id = current_user.id
    # 获取初始化消息
    initial_message = (body.initial_message or "").strip()

    async with conversation_repo.session.begin():
        conversation = await conversation_repo.create(
            user_id,
            initial_message[:64] or "新对话",
            is_draft=body.is_draft
        )
    # 如果不是草稿 要修改标题使用模型生成
    if initial_message and not body.is_draft:
        tasks.generate_title(
            user_id,
            conversation.id,
            initial_message
        )

    logger.info(
        f"创建对话: conversation_id={conversation.id}, is_draft={conversation.is_draft}"
    )
    return chat_schema.ConversationResponse(
        conversation_id=conversation.id,
        title=conversation.title,
        update_at=conversation.update_at,
        running=False,
    )



@router.post("/delete")
async def api_delete_conversations(
    body: chat_schema.DeleteConversationRequest,
    current_user: CurrentUserDep,
    lifecycle: ConversationLifecycleServiceDep,
    tasks: ConversationTasksDep,
) -> None:
    user_id = current_user.id
    # 受理失败 直接直接 404即可!
    # 这个链路上任何一步 都不可能只报部分成功!
    for  conversation_id in body.conversation_ids:
        if  not await lifecycle.request_conversation_deletion(user_id, conversation_id):
            # 只抛类、不要传位置参数：ProblemError 第一个位置参数是 title，
            # 塞 UUID 进去 title 就成了 UUID 对象，JSON 序列化直接 500
            raise chat_error.ConversationNotFoundError
        try:
            tasks.delete_conversation(user_id,conversation_id)
        except Exception as e:
            logger.exception(
                f"提交会话删除任务失败，等待定时补偿: conversation_id={conversation_id}"
            )
    logger.info(f"删除对话: conversation_ids={body.conversation_ids}")

@router.get("/ls")
async def api_get_conversations(
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    runs: ConversationRunServiceDep,
) -> chat_schema.ConversationListResponse:
    user_id = current_user.id
    conversations = await conversation_repo.list_by_user(user_id)
    running_conversation_ids = runs.running_conversation_ids(user_id)
    logger.info(f"获取对话列表: conversation_ids={[item.id for item in conversations]}")
    return chat_schema.ConversationListResponse(
        conversations=[
            chat_schema.ConversationResponse(
                conversation_id=item.id,
                title=item.title,
                update_at=item.update_at,
                # running 来自进程内 Run 注册表，不是库里的字段：列表页据此显示“执行中”
                running=item.id in running_conversation_ids,
            )
            for item in conversations
        ]
    )

@router.get("/ls/{conversation_id}")
async def api_get_messages(
    conversation_id: UUID,
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    agents: AgentManagerDep,
    sandbox: SandboxManagerDep,
) -> chat_schema.MessageListResponse:
    """从 LangGraph 状态获取某个对话的所有消息。"""
    # 被谁调：前端打开会话窗口发起 GET /api/v1/chat/ls/{conversation_id}——
    #         每次进入 / 刷新会话一次
    # 参数：
    #   conversation_id: UUID —— 路径参数
    #   conversation_repo: ConversationPGRepoDep —— 会话仓库；
    #   current_user: CurrentUserDep —— 登录态
    #   agents: AgentManagerDep —— 读检查点用；sandbox: SandboxManagerDep —— 附件路径用
    # 返回：
    #   chat_schema.MessageListResponse —— messages 列表（投影后的前端消息结构）
    # 怎么做（校验存在 → 读图状态投影）：
    #   1. repo.get(user_id, conversation_id)：查不到抛 ConversationNotFoundError
    #   2. conversation_service.list_messages(agents, sandbox, user_id,
    #      conversation_id)：内部经 AgentManager 读 LangGraph 检查点，
    #      把图状态里的消息投影成前端结构（services 层逻辑在 03_12）
    #   数据流：LangGraph checkpoint → list_messages 投影 → MessageListResponse
    # 例：会话跑了一半 → 返回已落 checkpoint 的用户消息与 AI 回复
    user_id = current_user.id
    conversation = await conversation_repo.get(user_id, conversation_id)
    if conversation is None:
        raise chat_error.ConversationNotFoundError
    messages = await conversation_service.list_messages(
        agents,
        sandbox,
        user_id,
        conversation_id,
    )
    logger.info(
        f"获取消息列表: conversation_id={conversation_id}, count={len(messages)}"
    )
    return chat_schema.MessageListResponse(messages=messages)

@router.post(
    "/stream",
    response_class=StreamingResponse,
    responses={
        200: {
            "model": chat_schema.ChatStreamEvent,
            "description": "每个 SSE data 帧均为 ChatStreamEvent JSON",
            "content": {
                "text/event-stream": {
                    "schema": {"$ref": "#/components/schemas/ChatStreamEvent"}
                }
            },
        }
    },
)
async def api_stream_chat(
    body: chat_schema.ChatStreamRequest,
    turns: ConversationTurnServiceDep,
    current_user: CurrentUserDep,
) -> StreamingResponse:
    user_id = current_user.id
    # 流式响应在请求返回之后还在跑日志，ContextVar 把 user_id 带到那些日志里；
    # 三个流式端点都要设，否则 SSE 期间的日志没有用户标识
    context.user_id_ctx.set(str(user_id))
    events = await turns.start(user_id, body.conversation_id, body.message)
    return _sse_response(body.conversation_id, events)

@router.post("/{conversation_id}/resume", response_class=StreamingResponse)
async def api_resume_chat(
    conversation_id: UUID,
    turns: ConversationTurnServiceDep,
    current_user: CurrentUserDep,
) -> StreamingResponse:
    user_id = current_user.id
    context.user_id_ctx.set(str(user_id))
    events = await turns.resume(user_id, conversation_id)
    return _sse_response(conversation_id, events)

@router.get("/{conversation_id}/run")
async def api_get_conversation_run_status(
    conversation_id: UUID,
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    runs: ConversationRunServiceDep,
) -> chat_schema.ConversationRunStatusResponse:
    user_id = current_user.id
    if await conversation_repo.get(user_id, conversation_id) is None:
        raise chat_error.ConversationNotFoundError
    return chat_schema.ConversationRunStatusResponse(
        running=runs.is_running(user_id, conversation_id)
    )

@router.get("/{conversation_id}/events", response_class=StreamingResponse)
async def api_subscribe_conversation_run(
    conversation_id: UUID,
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    runs: ConversationRunServiceDep,
) -> StreamingResponse:
    user_id = current_user.id
    if await conversation_repo.get(user_id, conversation_id) is None:
        raise chat_error.ConversationNotFoundError
    context.user_id_ctx.set(str(user_id))
    events = runs.subscribe(user_id, conversation_id)
    return _sse_response(conversation_id, events)

@router.post("/{conversation_id}/stop", status_code=status.HTTP_204_NO_CONTENT)
async def api_stop_conversation_run(
    conversation_id: UUID,
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    runs: ConversationRunServiceDep,
) -> Response:
    user_id = current_user.id
    if await conversation_repo.get(user_id, conversation_id) is None:
        raise chat_error.ConversationNotFoundError
    await runs.stop(user_id, conversation_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _stream_run_events(
        conversation_id: UUID,
        events: AsyncGenerator[chat_schema.ChatStreamEventPayload],
) -> AsyncIterator[str]:
    # events：上游Run给我们的异步事件生成器，回放缓存+实时新事件
    # 本函数是异步生成器，yield出来的字符串交给StreamingResponse，作为SSE帧推浏览器
    # next_message_task：存放【正在等待下一个事件】的后台任务句柄
    next_message_task: asyncio.Task[chat_schema.ChatStreamEventPayload] | None = None
    try:
        # 1. 创建第一个后台任务：调用 anext(events)，去拿events的第一条
        # create_task 执行这一刻，anext 就已经在后台开始等待了！不是wait的时候才跑
        next_message_task = asyncio.create_task(anext(events), name=f"sse-anext-{conversation_id}")

        while True:
            # 等待这个task完成，最多等待 _SSE_HEARTBEAT_SECONDS（15秒）
            # await asyncio.wait 是主线在这里阻塞等待，后台的anext任务独立继续跑
            done, _ = await asyncio.wait(
                {next_message_task},
                timeout=_SSE_HEARTBEAT_SECONDS,
            )

            if not done:
                # 分支1：15秒到了，task还没完成 = 还没有业务事件
                # 下发SSE注释心跳帧，浏览器直接忽略，只用来保活连接
                yield ": keep-alive\n\n"
                # continue：直接回到循环开头，继续 wait【同一个还在等待的task】
                # 👉 task不销毁、不重建，继续蹲坑等事件！这是不丢事件的关键
                continue

            # 分支2：done不为空 → 在等待窗口内，事件已经到达，task完成了
            try:
                # 取出task返回的结果
                event = next_message_task.result()
            except StopAsyncIteration:
                # 异步生成器 events 全部读完，没有更多事件了，流正常结束
                break

            # 把业务事件序列化成SSE标准data帧，推给前端
            yield f"data: {event.model_dump_json()}\n\n"

            # ========== 重点这一行 ==========
            # 刚刚这个 next_message_task 已经执行完毕、生命周期结束，不能复用！
            # 想要取下一条事件：必须再次执行 anext(events)，包装成全新Task
            next_message_task = asyncio.create_task(anext(events), name=f"sse-anext-{conversation_id}")
            # 循环回到顶部，继续等待这个新task

    except asyncio.CancelledError:
        # 前端关闭网页、断开SSE长连接，FastAPI会给这个生成器抛出CancelledError
        logger.info(f"SSE 订阅断开: conversation_id={conversation_id}")
        raise

    finally:
        # 无论正常结束、断连、报错，都会进入finally做资源清理
        if next_message_task is not None and not next_message_task.done():
            # 如果还有一个task正在后台苦苦等事件，先取消它
            next_message_task.cancel()
            # 等待取消完成，suppress吃掉必然抛出的 CancelledError，防止异常乱飞
            with contextlib.suppress(asyncio.CancelledError):
                await next_message_task
        # 关闭上游异步生成器events，通知Run的订阅：这个读者已经下线了，不要再给我推送事件
        # 非常重要：不aclose会造成上游事件缓存持续回调推送，内存泄漏
        await events.aclose()

def _sse_response(
    conversation_id: UUID,
    events: AsyncGenerator[chat_schema.ChatStreamEventPayload],
) -> StreamingResponse:
    # 被谁调：api_stream_chat / api_resume_chat / api_subscribe_conversation_run
    #         三个端点各调一次（每条 SSE 连接一次）
    # 参数：
    #   conversation_id: UUID —— 透传给 _stream_run_events 记断连日志
    #   events: AsyncGenerator[chat_schema.ChatStreamEventPayload] —— Run 服务
    #   的事件流（三个端点各自的来源）
    # 返回：
    #   StreamingResponse —— media_type=text/event-stream；
    #   Cache-Control: no-cache + X-Accel-Buffering: no（关掉 Nginx 缓冲，
    #   否则事件被攒成一批，前端看到"卡住很久然后一次刷完"）
    # 怎么做（一行装配）：StreamingResponse 包住 _stream_run_events；
    #   心跳间隔、断连清理都在生成器里，本函数只负责响应头
    #   数据流：events → _stream_run_events → StreamingResponse → 浏览器
    # 例：三个端点共用这一个出口，SSE 行为完全一致
    return StreamingResponse(
        _stream_run_events(conversation_id, events),
        # X-Accel-Buffering: no 关掉 Nginx 的响应缓冲——开着的话事件会被攒成一批，
        # 前端看到的就是“卡住很久然后一次刷完”
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )