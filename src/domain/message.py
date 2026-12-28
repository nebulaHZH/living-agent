"""短期工作记忆（对话流水）领域模型。"""

from __future__ import annotations

from sqlmodel import Field, SQLModel

from src.domain.amygdala import _utc_now_iso


class Message(SQLModel, table=True):
    """会话消息记录，用于向 /chat 提供最近 N 轮上下文。"""

    __tablename__ = "messages"

    id: int | None = Field(default=None, primary_key=True)
    session_id: str = Field(default="default", index=True, description="会话标识")
    role: str = Field(description="角色：user / assistant")
    content: str = Field(description="消息文本")
    created_at: str = Field(default_factory=_utc_now_iso, description="创建时间（ISO）")
