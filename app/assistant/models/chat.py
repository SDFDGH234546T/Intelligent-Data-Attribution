# 文件：app/assistant/models/chat.py
"""Assistant 对话、消息与流事件契约。"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
)

from app.shared.contracts.analysis import AgentType


class CreateConversationRequest(BaseModel):
    """创建对话请求。"""

    model_config = ConfigDict(extra="forbid")

    is_draft: bool = Field(default=False, description="是否创建草稿对话")
    initial_message: str | None = Field(
        default=None,
        description="用于初始化标题的首条用户文本",
    )


class DeleteConversationRequest(BaseModel):
    """删除对话请求。"""

    model_config = ConfigDict(extra="forbid")

    conversation_ids: list[UUID] = Field(
        ...,
        min_length=1,
        description="对话ID列表",
    )


class ConversationResponse(BaseModel):
    """对话响应。"""

    conversation_id: UUID
    title: str
    update_at: datetime
    running: bool


class ConversationListResponse(BaseModel):
    """对话列表响应。"""

    conversations: list[ConversationResponse]


class ConversationRunStatusResponse(BaseModel):
    """Conversation 后台 Planner Run 状态。"""

    running: bool


class TextContent(BaseModel):
    """消息中的文本内容。

    四种 part 共用 type 这个判别字段，下游用 discriminated union 一次解析成具体类型。
    前端按 type 分支渲染，不需要猜字段
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["text"]
    text: str = Field(..., description="文本内容")


class ThinkingContent(BaseModel):
    """模型生成回答前的思考内容。

    status 三态只在流式过程中有用：流到一半断线时停在 streaming，
    历史回放时统一是 complete，被打断的那种标 interrupted
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["thinking"]
    text: str = Field(..., description="思考内容")
    status: Literal["streaming", "complete", "interrupted"] = Field(
        default="complete",
        description="思考生成状态",
    )


class ToolCallPart(BaseModel):
    """消息中的工具调用内容。

    args 是模型给出的原始参数，不做校验也不做裁剪——校验发生在工具内部，
    投影层只负责把“它要调什么、带了什么参数”如实告诉前端
    """

    type: Literal["tool_call"]
    tool_call_id: str = Field(..., description="工具调用ID")
    name: str = Field(..., description="工具名称")
    args: dict = Field(default_factory=dict, description="工具参数")


class ToolResultPart(BaseModel):
    """消息中的工具结果内容。

    content 一定是字符串：工具可能返回结构化数据，但到了对话里就是一段文本，
    结构化由工具自己负责序列化，投影层不再二次解释
    """

    type: Literal["tool_result"]
    tool_call_id: str = Field(..., description="工具调用ID")
    name: str = Field(..., description="工具名称")
    content: str = Field(..., description="工具执行结果")


# 四个角色与 LangChain 的 Human/AI/System/Tool 一一对应，
MessageRole = Literal["user", "assistant", "tool", "system"]
# 判别联合：解析时先读 type，再决定用哪个模型，避免把 tool_result 解析成 TextContent
MessagePart = Annotated[
    TextContent | ThinkingContent | ToolCallPart | ToolResultPart,
    Field(discriminator="type"), # thinking 折叠、text 正文、tool_call 卡片
]

class Attachment(BaseModel):
    """附件。

    f_path 是会话内的相对路径，不是沙箱绝对路径：绝对路径带 conversation_id，
    泄露给前端等于泄露存储布局，下载时由接口层再拼
    """

    f_path: str = Field(..., description="工作区内的文件路径")
    media_type: str | None = Field(default=None, description="附件媒体类型")
    description: str | None = Field(default=None, description="附件说明")


class UserMessageRequest(BaseModel):
    """用户提交给 Agent 的消息。

    parts 目前只接受 TextContent：附件走单独的上传接口先落到沙箱，
    再在文本里引用路径，不通过这个消息体传二进制
    """

    model_config = ConfigDict(extra="forbid")

    parts: list[Annotated[TextContent, Field(discriminator="type")]] = Field(
        ..., min_length=1, description="文本片段"
    )


class MessageResponse(BaseModel):
    """返回给客户端的消息。

    message_id 允许为空：有些消息（比如客户端本地乐观插入的）没有服务端 ID。
    finish_reason 直接透传 Provider 给的值，不做归一化——不同 Provider 的取值
    集合不同，强行统一会丢信息
    """

    message_id: str | None = Field(default=None, description="LangGraph 消息ID")
    role: MessageRole = Field(..., description="发送者")
    parts: list[MessagePart] = Field(..., description="消息片段")
    attachments: list[Attachment] | None = Field(default=None, description="附件列表")
    finish_reason: str | None = Field(default=None, description="完成原因")


class ChatStreamRequest(BaseModel):
    """SSE 聊天请求。

    一次请求只处理一条消息；会话 ID 必须已在目录表里存在，
    不存在就报错而不是隐式创建
    """

    model_config = ConfigDict(extra="forbid")

    conversation_id: UUID = Field(..., description="对话ID")
    message: UserMessageRequest = Field(..., description="用户消息")


class MessageListResponse(BaseModel):
    """消息列表响应。"""

    messages: list[MessageResponse]


class ChatStreamMessageEvent(BaseModel):
    """SSE 消息事件。"""

    type: Literal["message"]
    message: MessageResponse = Field(..., description="消息内容")


class ChatStreamThinkingEvent(BaseModel):
    """Planner 模型思考增量事件。

    reset=True 表示“追加这段之前先清空该消息已有的思考文本”。
    为什么需要它：Provider 可能把思考内容分多次重发（先是草稿，再是完整版），
    前端只有拿到这个标志才能正确覆盖而不是拼接
    """

    type: Literal["thinking"]
    message_id: str = Field(..., description="所属 assistant 消息ID")
    delta: str = Field(..., description="本次新增的思考文本")
    reset: bool = Field(
        default=False,
        description="是否在追加本增量前清空该消息已有思考文本",
    )


class ChatStreamMessageDeltaEvent(BaseModel):
    """Planner assistant 正文增量事件。

    与思考增量分成两个事件类型而不是同一个带 kind 字段：
    前端对两者的渲染方式完全不同（一个是折叠区，一个是正文），分开更好写
    """

    type: Literal["message_delta"]
    message_id: str = Field(..., description="所属 assistant 消息ID")
    delta: str = Field(..., description="本次新增的正文文本")
    reset: bool = Field(
        default=False,
        description="是否在追加本增量前清空该消息已有正文文本",
    )


class ChatStreamErrorEvent(BaseModel):
    """SSE 错误事件。"""

    type: Literal["error"]
    content: str = Field(..., description="错误信息")


class ChatStreamDoneEvent(BaseModel):
    """SSE 完成事件。"""

    type: Literal["done"]


class ChatStreamSubagentStatusEvent(BaseModel):
    """Specialist 执行状态事件。

    delegation_id 由 Planner 委派时生成，前端用它把“开始”和“结束”两次事件对上；
    agent_type 是四个角色的枚举，status 四态由中间件上报
    """

    type: Literal["subagent_status"]
    delegation_id: str
    agent_type: AgentType
    status: Literal[
        "running",
        "completed",
        "failed",
        "cancelled",
    ]


# 六种事件的判别联合。RootModel 包一层，是为了让 ChatStreamEvent 本身
# 序列化出来就是 {"type": ..., ...}，而不是再套一个字段名
ChatStreamEventPayload = Annotated[
    ChatStreamMessageEvent
    | ChatStreamThinkingEvent
    | ChatStreamMessageDeltaEvent
    | ChatStreamErrorEvent
    | ChatStreamDoneEvent
    | ChatStreamSubagentStatusEvent,
    Field(discriminator="type"),
]


class ChatStreamEvent(RootModel[ChatStreamEventPayload]):
    """单个 SSE data 帧的 JSON 事件。"""