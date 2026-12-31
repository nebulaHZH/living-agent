"""统一入站事件与优先级定义（多渠道 → 单一意识流）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from typing import Any

from src.domain.amygdala import _utc_now


class EventPriority(IntEnum):
    """数值越小优先级越高。"""

    HIGH = 10   # 私聊、@提及、紧急外部事件
    NORMAL = 20 # 一般邮件、群聊提及、普通事件
    LOW = 30    # 低优通知
    IDLE = 40   # 后台内省与每日睡眠整理


@dataclass
class IncomingEvent:
    """各渠道适配器标准化后的入站事件。"""

    channel: str
    session_id: str
    content: str
    sender: str = ""
    kind: str = "message"      # message / event / internal_think / sleep_consolidate
    source: str = "external"   # external / self
    priority: int = EventPriority.NORMAL
    tags: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    attachments: list[str] = field(default_factory=list)  # 图片附件的本地路径
    created_at: datetime = field(default_factory=_utc_now)

    @property
    def scoped_session_id(self) -> str:
        """按渠道+会话隔离短期对话窗口的复合键。"""
        return f"{self.channel}:{self.session_id}"
