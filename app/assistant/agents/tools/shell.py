# 文件：app/assistant/agents/tools/shell.py
"""等待沙箱命令完成并返回输出。"""

from typing import Annotated

from langchain.tools import tool
from langchain_core.tools import BaseTool
from pydantic import Field

from app.sandbox.backend import DockerSandboxBackend


def create_shell_tool(backend: DockerSandboxBackend) -> BaseTool:
    """创建绑定当前工作目录的 Shell 工具。

    工具返回字符串而不是结构化结果：模型对“一段命令输出”的理解能力，
    远好于对一个 JSON 的若干字段。退出码和日志路径拼进文本末尾
    """
    # 被谁调：manager._build_planner 给 Planner 挂工具时调用一次；
    #         manager._build_specialists 给三个 Specialist 各调一次——
    #         每次 Run 编译图共 4 次，闭包各自绑定当次会话的 backend
    # 参数：
    #   backend: DockerSandboxBackend —— 当前会话的沙箱后端，来自
    #   sandbox.get_backend / graph_backend；内层工具只通过它执行命令
    # 返回：
    #   BaseTool —— 名为 "shell" 的 LangChain 工具；入参 command，
    #   返回拼好的输出文本
    # 怎么做（工厂 + 闭包）：定义内层工具 shell（真正逻辑在它身上，见下），
    #   闭包捕获 backend 后返回；返回字符串而非 JSON 的决策写在内层
    #   数据流：backend → 闭包捕获 → 内层 shell.run_shell → 模型拿到文本
    # 例：Planner 和 Explorer 各自的 shell 都指向同一个会话容器，但闭包独立
    @tool("shell")
    async def shell(command: Annotated[str, Field(min_length=1)]) -> str:
        """在当前工作目录执行 Shell 命令，等待结束后返回输出；长输出附带文件路径。"""
        # 被谁调：模型在对话里发起 shell 工具调用时由 LangChain 调度——
        #         每次 shell 调用一次
        # 参数：
        #   command: Annotated[str, Field(min_length=1)] —— 模型填的命令文本，
        #   相对路径按会话工作目录解析
        # 返回：
        #   str —— 命令输出文本；失败信息、未完成状态、日志路径都拼进同一段文本
        # 怎么做（执行 → 三类收尾拼接）：
        #   1. await backend.run_shell(command) 拿 SandboxResult
        #   2. 主体取 result.output or result.error or ""
        #   3. exit_code 不在 (None, 0) → 末尾追加"Shell 命令以退出码 N 结束"；
        #      否则 status != "completed" 且无输出 → 整段改成"Shell 命令未完成: status"
        #   4. result.output_path 有值 → 再追加"详细输出文件: <路径>"
        #   数据流：模型 command → backend.run_shell → SandboxResult → 拼文本 → 模型
        # 例：退出码 1、输出 "relation does not exist" → 末尾多一行"Shell 命令以退出码 1 结束"
        result = await backend.run_shell(command)
        output = result.output or result.error or ""
        # 三种收尾都要说清楚：非零退出码、没跑完、有完整日志。
        # 少任何一条，模型都会误以为“没输出 = 没事发生”
        if result.exit_code not in (None, 0):
            output += f"\nShell 命令以退出码 {result.exit_code} 结束"
        elif result.status != "completed" and not output:
            output = f"Shell 命令未完成: {result.status}"
        if result.output_path:
            output += f"\n详细输出文件: {result.output_path}"
        return output

    return shell