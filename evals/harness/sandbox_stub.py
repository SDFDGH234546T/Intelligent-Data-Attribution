"""L2 评测用本地沙箱 Stub（替代 Docker 容器，不启容器直接写本地目录）。"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from deepagents.backends import FilesystemBackend


@dataclass(slots=True)
class StubShellResult:
    """Stub Shell 返回结构。"""

    output: str = "Shell 在 L2 评测阶段已禁用"
    error: str = ""
    exit_code: int = 1
    status: str = "error"
    output_path: str | None = None


class LocalEvalBackend(FilesystemBackend):
    """基于本地临时目录的轻量后端，满足 build_agent_filesystem 与 shell 接口。"""

    def __init__(self, root_dir: Path) -> None:
        root_dir.mkdir(parents=True, exist_ok=True)
        super().__init__(root_dir=root_dir, virtual_mode=True)
        self.workspace_dir = str(root_dir)

    async def run_shell(self, command: str) -> StubShellResult:
        """L2 评测阶段不执行真实容器命令。"""
        return StubShellResult()


class LocalEvalSandboxStub:
    """替代 DockerSandboxManager 的本地评测工件存储。"""

    def __init__(self, base_dir: Path) -> None:
        self._base_dir = base_dir
        self._base_dir.mkdir(parents=True, exist_ok=True)

    def _conv_dir(self, user_id: int, conversation_id: UUID) -> Path:
        return self._base_dir / f"user_{user_id}" / str(conversation_id)

    def graph_backend(self, user_id: int, conversation_id: UUID) -> LocalEvalBackend:
        """返回绑定本地目录的只读/执行后端。"""
        return LocalEvalBackend(self._conv_dir(user_id, conversation_id))

    async def write_artifact(
        self,
        user_id: int,
        conversation_id: UUID,
        relative_path: str,
        file_obj: BinaryIO,
    ) -> str:
        """将 Doris 查询产出的 CSV 流写入本地评测目录并返回文件路径。"""
        target_dir = self._conv_dir(user_id, conversation_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        name = Path(relative_path).name
        # 避免超长中文 purpose 触发 Windows 260 字符路径上限
        if len(name) > 64:
            stem = Path(name).stem
            suffix = Path(name).suffix
            name = f"{stem[:20]}_{stem[-32:]}{suffix}"
        target = target_dir / name
        with target.open("wb") as out:
            shutil.copyfileobj(file_obj, out)
        return str(target)
