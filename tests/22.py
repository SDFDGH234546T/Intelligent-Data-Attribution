# 文件：app/assistant/messages.py
from __future__ import annotations

import mimetypes
import re
import uuid
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast
from uuid import UUID

from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from loguru import logger

from app.assistant.models import chat as chat_schema

if TYPE_CHECKING:
    from app.sandbox import DockerSandboxManager

# 产物标记正则：独占一行，行首最多3空格
_ARTIFACT_DIRECTIVE_PATTERN = re.compile(
    r"^[ ]{0,3}\[\[DATAAGENT_ARTIFACT:(/[^\r\n]+?)\]\][\t ]*$"
)
# markdown围栏识别，围栏内部的标记不解析
_MARKDOWN_FENCE_PATTERN = re.compile(r"^[ ]{0,3}(?P<marker>`{3,}|~{3,})")


def schema_to_human_message(
    message: chat_schema.UserMessageRequest,
) -> HumanMessage:
    """前端用户请求结构转LangChain HumanMessage"""
    content_parts = [part.model_dump() for part in message.parts]

    return HumanMessage(
        id=str(uuid.uuid4()),
        content=cast(list[str | dict[Any, Any]], content_parts),
        additional_kwargs={"received_at": datetime.now(UTC).isoformat()},
    )


async def project_messages(
    messages: Iterable[object],
    files: DockerSandboxManager,
    user_id: int,
    conversation_id: UUID,
) -> list[chat_schema.MessageResponse]:
    """批量转换消息列表，过滤无效消息，保持顺序"""
    return [
        schema
        for message in messages
        if isinstance(message, BaseMessage)
        and (
            schema := await langchain_message_to_schema(
                message, files, user_id, conversation_id
            )
        )
        is not None
    ]


async def langchain_message_to_schema(
    message: BaseMessage,
    files: DockerSandboxManager,
    user_id: int,
    conversation_id: UUID,
) -> chat_schema.MessageResponse | None:
    """LangChain消息对象转为前端约定的消息结构"""
    if isinstance(message, ToolMessage):
        schema = chat_schema.MessageResponse(
            message_id=message.id,
            role="tool",
            parts=[
                chat_schema.ToolResultPart(
                    type="tool_result",
                    tool_call_id=message.tool_call_id,
                    name=message.name or "",
                    content=str(message.content),
                )
            ],
        )

    else:
        if isinstance(message, AIMessage):
            role: chat_schema.MessageRole = "assistant"
        elif isinstance(message, HumanMessage):
            role = "user"
        elif isinstance(message, SystemMessage):
            role = "system"
        else:
            return None

        parts: list[chat_schema.MessagePart] = (
            [chat_schema.TextContent(type="text", text=message.text)]
            if message.text
            else []
        )
        if isinstance(message, AIMessage):
            # 提取思考内容放到最前面
            if reasoning := reasoning_text(message):
                parts.insert(
                    0,
                    chat_schema.ThinkingContent(
                        type="thinking",
                        text=reasoning,
                        status="complete",
                    ),
                )
            # 追加工具调用块
            parts.extend(
                chat_schema.ToolCallPart(
                    type="tool_call",
                    tool_call_id=tool_call.get("id") or "",
                    name=tool_call.get("name") or "",
                    args=cast(dict[str, object], tool_call.get("args", {})),
                )
                for tool_call in message.tool_calls
            )

        schema = chat_schema.MessageResponse(
            message_id=message.id,
            role=role,
            parts=parts,
            finish_reason=message.response_metadata.get("finish_reason"),
        )
    # 判断是否是需要解析产物标记的消息
    is_task_result = (
        isinstance(message, ToolMessage)
        and message.name == "task"
        and isinstance(message.content, str)
    )
    is_final_answer = (
        isinstance(message, AIMessage)
        and not message.tool_calls
        and schema.finish_reason in {None, "stop"}
    )
    if not (is_task_result or is_final_answer):
        return schema

    texts = (
        [cast(str, message.content)]
        if is_task_result
        else [
            part.text
            for part in schema.parts
            if isinstance(part, chat_schema.TextContent)
        ]
    )
    accepted_paths, attachments = await _resolve_artifacts(
        texts, files, user_id, conversation_id
    )
    if not accepted_paths:
        return schema
    schema.attachments = attachments
    # 清除正文里已经校验通过的标记行
    if is_task_result:
        for part in schema.parts:
            if isinstance(part, chat_schema.ToolResultPart):
                part.content = _transform_artifact_directives(
                    part.content, accepted_paths
                )[0]
    if is_final_answer:
        for part in schema.parts:
            if isinstance(part, chat_schema.TextContent):
                part.text = _transform_artifact_directives(part.text, accepted_paths)[0]
        # 删除清空之后空白的文本块
        schema.parts = [
            part
            for part in schema.parts
            if not isinstance(part, chat_schema.TextContent) or part.text
        ]
    return schema


class MessageDelta(TypedDict):
    """流式增量返回结构"""
    message_id: str
    delta: str
    reset: bool


class MessageDeltaParser:
    """流式分片解析器，处理AIMessageChunk"""
    def __init__(self) -> None:
        self._seen: set[tuple[Literal["thinking", "text"], str]] = set()

    def parse(
        self, chunk: AIMessageChunk
    ) -> Iterator[tuple[Literal["thinking", "text"], MessageDelta]]:
        """解析流式分片，输出增量事件"""
        message_id = chunk.id or ""
        reasoning = reasoning_text(chunk)
        if reasoning is not None:
            key = ("thinking", message_id)
            reset = key not in self._seen
            self._seen.add(key)
            yield "thinking", MessageDelta(
                message_id=message_id, delta=reasoning, reset=reset
            )
        if chunk.text:
            key = ("text", message_id)
            reset = key not in self._seen
            self._seen.add(key)
            yield "text", MessageDelta(
                message_id=message_id, delta=chunk.text, reset=reset
            )


def reasoning_text(message: BaseMessage) -> str | None:
    """提取模型思考内容"""
    if isinstance(message, AIMessage | AIMessageChunk):
        return message.additional_kwargs.get("reasoning_content")
    return None


def _transform_artifact_directives(
    text: str,
    removable_paths: set[str],
) -> tuple[str, list[str]]:
    """
    私有函数：逐行扫描文本，状态机跟踪markdown代码围栏
    1. 碰到 ``` / ~~~ 切换围栏状态，围栏内不处理标记
    2. 围栏外，匹配产物标记
    3. 如果标记路径在removable_paths集合中，就删掉这一行
    返回：处理后的完整文本、收集到的全部标记路径
    """
    lines = text.splitlines(keepends=True)
    output_lines: list[str] = []
    found_paths: list[str] = []
    in_fence: bool = False
    fence_mark: str | None = None

    for line in lines:
        # 尝试匹配围栏开始/结束标记
        fence_match = _MARKDOWN_FENCE_PATTERN.match(line)
        if fence_match is not None:
            marker = fence_match.group("marker")
            if not in_fence:
                # 进入围栏，记录当前围栏标记
                in_fence = True
                fence_mark = marker
            else:
                # 只有相同标记才关闭围栏
                if fence_mark == marker:
                    in_fence = False
                    fence_mark = None
            # 围栏行原样保留
            output_lines.append(line)
            continue

        # 围栏内部，不做标记解析，直接保留本行
        if in_fence:
            output_lines.append(line)
            continue

        # 围栏外面，匹配产物标记
        dir_match = _ARTIFACT_DIRECTIVE_PATTERN.match(line)
        if dir_match is not None:
            path = dir_match.group(1)
            found_paths.append(path)
            # 如果这个路径已经校验合法，删除本行；否则保留
            if path not in removable_paths:
                output_lines.append(line)
            continue
        # 普通文本行，直接保留
        output_lines.append(line)

    return "".join(output_lines), found_paths


async def _resolve_artifacts(
    texts: Iterable[str],
    files: DockerSandboxManager,
    user_id: int,
    conversation_id: UUID,
) -> tuple[set[str], list[chat_schema.AttachmentPart]]:
    """
    私有函数：扫描所有文本，提取全部产物路径，交给沙箱做权限&存在性校验
    1. 遍历全部文本，调用_transform_artifact_directives拿到所有标记路径
    2. 循环调用沙箱接口校验路径是否合法、会话是否有权限访问
    3. 校验通过的路径，组装成附件结构返回
    返回：合法路径集合、前端附件列表
    """
    all_paths: list[str] = []
    for text in texts:
        _, paths = _transform_artifact_directives(text, set())
        all_paths.extend(paths)

    accepted_paths: set[str] = set()
    attachments: list[chat_schema.AttachmentPart] = []

    for raw_path in all_paths:
        try:
            # 调用沙箱管理器校验路径归属、权限
            ok, meta = await files.check_artifact(user_id, conversation_id, raw_path)
        except Exception:
            logger.exception("artifact check failed")
            continue
        if not ok or meta is None:
            continue
        accepted_paths.add(raw_path)
        mime, _ = mimetypes.guess_type(meta.f_path)
        attachments.append(
            chat_schema.AttachmentPart(
                type="attachment",
                f_path=meta.f_path,
                media_type=mime or "application/octet-stream",
            )
        )
    return accepted_paths, attachments



async def langchain_message_to_schema(
    message: BaseMessage,
    files: DockerSandboxManager,
    user_id: int,
    conversation_id: UUID,
) -> chat_schema.MessageResponse | None:
    """
    功能：单条LangChain消息转换成前端消息结构，同时处理产物标记
    【调用方】本文件 project_messages，循环每条消息调用一次
    参数：
        message：LangChain标准消息（Human/AIMessage/ToolMessage/SystemMessage）
        files：沙箱实例，校验标记里的文件路径
        user_id、conversation_id：会话归属
    返回：MessageResponse / None，不识别的消息返回None
    触发附件解析的条件（只有两类才扫描标记）：
        ① name="task" 的ToolMessage（子任务返回的文本）
        ② AIMessage、无tool_calls、finish_reason in {None, "stop"}（模型最终回答）
    """
    # 分支1：工具返回消息 ToolMessage
    # 为啥单独一支：ToolMessage 没有 text 和 tool_calls，硬塞进分支2
    # 的 parts 组装逻辑会全是 if/else
    # 例：Planner 委派 Specialist 后，LangGraph 喂进来的是——
    #   ToolMessage(id="run-1", tool_call_id="call-001", name="task",
    #               content="图表已生成\n[[DATAAGENT_ARTIFACT:/output/result.csv]]")
    if isinstance(message, ToolMessage):
        # 构造tool类型消息，固定只有ToolResultPart这一个片段
        # 例：上面那条 → MessageResponse(
        #   message_id="run-1", role="tool",
        #   parts=[{type:"tool_result", tool_call_id:"call-001",
        #           name:"task", content:"图表已生成\n[[DATAAGENT_ARTIFACT:...]]"}])
        # content 原样字符串化，此时还不知道里面有没有合法标记——剥不剥在后面统一决定
        schema = chat_schema.MessageResponse(
            message_id=message.id,
            role="tool",
            parts=[
                chat_schema.ToolResultPart(
                    type="tool_result",
                    tool_call_id=message.tool_call_id,
                    name=message.name or "",
                    content=str(message.content),
                )
            ],
        )

    # 分支2：AI消息 / 用户消息 / 系统消息
    else:
        # 预先声明role变量类型，给类型检查器识别
        role: chat_schema.MessageRole
        if isinstance(message, AIMessage):
            role = "assistant"
        elif isinstance(message, HumanMessage):
            role = "user"
        elif isinstance(message, SystemMessage):
            role = "system"
        else:
            # 不认识的消息类型，直接返回None丢弃
            # 例：LangGraph 内部的 SummarizationMessage 之类的框架私有消息，
            #     前端不认识也不需要 → None，project_messages 那层就把它滤掉了
            return None

        # 初始化消息片段列表：优先放文本内容
        # 例：AIMessage(content="复购率计算完成") → parts=[TextContent(text="复购率计算完成")]
        #     AIMessage(content="")（模型只调工具不说话）→ parts=[]，后面再补 tool_call
        parts: list[chat_schema.MessagePart] = (
            [chat_schema.TextContent(type="text", text=message.text)]
            if message.text
            else []
        )

        # 如果是AI消息，额外追加思考内容、工具调用片段
        if isinstance(message, AIMessage):
            # 提取模型的思考内容，插到片段最前面，前端单独渲染思考块
            # 为啥插最前：前端按数组顺序渲染，对话观感应该是 思考→正文→工具调用
            # 例：additional_kwargs={"reasoning_content":"先过滤有效订单，再分组统计"}
            #   → parts 变成 [ThinkingContent(text="先过滤…"), TextContent(text="复购率…")]
            if reasoning := reasoning_text(message):
                parts.insert(
                    0,
                    chat_schema.ThinkingContent(
                        type="thinking",
                        text=reasoning,
                        status="complete",
                    ),
                )
            # 遍历所有工具调用，追加ToolCallPart片段
            # 例：tool_calls=[{"id":"call-001","name":"python_run","args":{"code":"df..."}}]
            #   → parts 追加 {type:"tool_call", tool_call_id:"call-001",
            #                 name:"python_run", args:{"code":"df..."}}
            # args 原样透传不校验：校验发生在工具内部，投影层只如实转述“模型想调什么”
            parts.extend(
                chat_schema.ToolCallPart(
                    type="tool_call",
                    tool_call_id=tool_call.get("id") or "",
                    name=tool_call.get("name") or "",
                    args=cast(dict[str, object], tool_call.get("args", {})),
                )
                for tool_call in message.tool_calls
            )

        # 组装最终对外的消息结构
        # 例：finish_reason 取值——"stop"正常结束 / "tool_calls"要调工具 /
        #     "length"被截断 / Provider 没给就是 None
        schema = chat_schema.MessageResponse(
            message_id=message.id,
            role=role,
            parts=parts,
            finish_reason=message.response_metadata.get("finish_reason"),
        )

    # --------------------------
    # 判断是否需要解析产物标记 artifact
    # 只在两种场景扫描 [[DATAAGENT_ARTIFACT:xxx]]
    # 1. task工具返回结果（子任务返回的文本，里面可能带生成文件标记）
    # 2. AI最终回答，不再调用工具、正常结束
    # 为啥只这两类：中间过程的工具调用不该触发文件校验（沙箱文件还没定稿）；
    # 被截断（length）的回答里可能出现半条指令如 [[DATAAGENT_ARTIFACT:/output/re，
    # 解析了也是垃圾，所以 length 不算“最终回答”
    # --------------------------
    # 例①命中：ToolMessage(name="task", content="图表已生成\n[[DATAAGENT_ARTIFACT:...]]")
    # 例②命中：AIMessage(tool_calls=[], finish_reason="stop", 正文带标记)
    # 例②不命中：AIMessage(tool_calls=[...], finish_reason="tool_calls")——还要继续干活
    is_task_result = (
        isinstance(message, ToolMessage)
        and message.name == "task"
        and isinstance(message.content, str)
    )
    is_final_answer = (
        isinstance(message, AIMessage)
        and not message.tool_calls
        and schema.finish_reason in {None, "stop"}
    )
    # 不满足上面两个条件，不需要解析附件，直接返回消息
    # 例：普通的 ToolMessage(name="python_run") 和用户消息在这里就返回了，
    #     全程不碰沙箱——绝大多数消息走的是这条最短路径
    if not (is_task_result or is_final_answer):
        return schema

    # 取出待扫描标记的原始文本
    # 例：task 结果 → texts=["图表已生成\n[[DATAAGENT_ARTIFACT:/output/result.csv]]"]（整段 content）
    #     最终回答 → texts=["分析完成，报表如下：", "[[DATAAGENT_ARTIFACT:/output/gmv.csv]]"]
    #               （按 TextContent 逐段取，一段一个元素）
    texts = (
        [cast(str, message.content)]
        if is_task_result
        else [
            part.text
            for part in schema.parts
            if isinstance(part, chat_schema.TextContent)
        ]
    )

    # 调用沙箱校验所有标记里的文件路径，过滤合法可访问的文件，生成附件
    # 为啥先校验后删：只有真能下载的路径才进 accepted_paths，删的时候只删这些；
    # 无效路径的标记原样留在正文里给用户看，比悄悄删掉更诚实
    # 例：texts 里两条指令，/output/gmv.csv 真实存在、/output/typo.csv 是模型编的
    #   → accepted_paths={"/output/gmv.csv"}，attachments=[Attachment(f_path="output/gmv.csv",
    #     media_type="text/csv")]（f_path 是会话相对路径，不是沙箱绝对路径）
    #   → typo 那条记 warning，不进附件
    accepted_paths, attachments = await _resolve_artifacts(
        texts, files, user_id, conversation_id
    )
    # 没有合法产物，直接返回原消息
    # 例：所有路径都无效 → attachments=[]，正文的标记一行不删，
    #     用户能看到“模型想交付 /output/typo.csv 但没成功”
    if not accepted_paths:
        return schema

    # 把校验通过的附件挂到消息上，给前端展示下载
    schema.attachments = attachments

    # 从正文里删掉已经校验通过的产物标记行，前端只看干净文本，不展示标记指令
    # 为啥删：路径已经变成下载按钮了，正文再留一行 [[DATAAGENT_ARTIFACT:...]] 很丑
    # 例：删前 content="图表已生成\n[[DATAAGENT_ARTIFACT:/output/result.csv]]"
    #     删后 content="图表已生成\n"——只有 accepted_paths 里的被删，
    #     代码块里的同名示例和无效标记都原样保留
    if is_task_result:
        for part in schema.parts:
            if isinstance(part, chat_schema.ToolResultPart):
                part.content = _transform_artifact_directives(
                    part.content, accepted_paths
                )[0]
    if is_final_answer:
        for part in schema.parts:
            if isinstance(part, chat_schema.TextContent):
                part.text = _transform_artifact_directives(part.text, accepted_paths)[0]
        # 清理空文本块：标记全部删掉之后文本为空，这个part就没必要保留
        # 为啥要清：一条“只发文件不说话”的回答（正文就一行标记），
        # 删完指令后 text=""，不清理的话前端会渲染一个空气泡
        # 例：parts 原来是 [TextContent(text=""), ThinkingContent(...), ToolCallPart(...)]
        #   → 只剩 ThinkingContent 和 ToolCallPart，TextContent 被滤掉
        schema.parts = [
            part
            for part in schema.parts
            if not isinstance(part, chat_schema.TextContent) or part.text
        ]

    return schema

