"""外部 CLI Worker 委派任务领域模型（claude / codex / pi / agy）。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, Column
from sqlalchemy.ext.mutable import MutableList
from sqlmodel import Field, SQLModel

from src.domain.amygdala import _utc_now_iso


class WorkerJob(SQLModel, table=True):
    """持久化异步委派任务与审批状态。"""

    __tablename__ = "worker_jobs"

    id: int | None = Field(default=None, primary_key=True)
    agent: str = Field(index=True, description="目标执行器：claude / codex / pi / agy")
    title: str = Field(default="", description="任务简短人话标题")
    cwd: str = Field(description="允许白名单内的工作目录绝对路径")
    prompt: str = Field(description="委派给子 Agent 的任务描述")
    status: str = Field(
        default="pending_approval",
        index=True,
        description="pending_approval / running / succeeded / failed / rejected / merged / discarded",
    )
    branch_name: str = Field(default="", description="隔离修改所在的 git 分支名")
    worktree_path: str = Field(default="", description="隔离 git worktree 绝对路径")
    base_sha: str = Field(default="", description="切出 worktree 时的基线 commit SHA")
    session_id: str = Field(default="", description="子 Agent 多轮会话 ID（如 claude --session-id / --resume）")
    rounds: int = Field(default=1, description="同一任务累计沟通与修改轮次")
    diff_summary: str = Field(default="", description="分支改动摘要（git diff --stat）")
    exit_code: int | None = Field(default=None, description="子进程退出码")
    output_summary: str = Field(default="", description="截断后的执行输出摘要")
    error: str = Field(default="", description="错误或拒绝原因")
    conversation: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(MutableList.as_mutable(JSON), nullable=False),
        description="按轮次记录的氢仔与子 Agent 交互及折叠工具步骤",
    )
    created_at: str = Field(default_factory=_utc_now_iso, description="创建时间（ISO）")
    started_at: str = Field(default="", description="开始执行时间（ISO）")
    finished_at: str = Field(default="", description="结束时间（ISO）")
