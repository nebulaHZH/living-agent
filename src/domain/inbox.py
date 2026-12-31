"""持久化入站邮箱表 `inbox_events` 领域模型。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, Column
from sqlalchemy.ext.mutable import MutableDict, MutableList
from sqlmodel import Field, SQLModel

from src.domain.amygdala import _utc_now_iso


class InboxEvent(SQLModel, table=True):
    """外部消息/事件的持久化入站队列记录，重启与异常时不丢消息。"""

    __tablename__ = "inbox_events"

    id: int | None = Field(default=None, primary_key=True)
    channel: str = Field(default="web", index=True)
    session_id: str = Field(default="default", index=True)
    content: str = Field(default="")
    sender: str = Field(default="")
    kind: str = Field(default="message")
    source: str = Field(default="external")
    priority: int = Field(default=20, index=True)
    tags: list[str] = Field(
        default_factory=list,
        sa_column=Column(MutableList.as_mutable(JSON), nullable=False),
    )
    meta: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("metadata", MutableDict.as_mutable(JSON), nullable=False),
    )
    attachments: list[str] = Field(
        default_factory=list,
        sa_column=Column(MutableList.as_mutable(JSON), nullable=False),
    )
    status: str = Field(default="pending", index=True)  # pending / processing / done / failed
    attempts: int = Field(default=0)
    last_error: str = Field(default="")
    created_at: str = Field(default_factory=_utc_now_iso)
    updated_at: str = Field(default_factory=_utc_now_iso)
