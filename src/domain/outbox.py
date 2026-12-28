"""统一发件箱 Outbox 领域模型（支持原渠道回复与跨渠道主动触达）。"""

from __future__ import annotations

from sqlmodel import Field, SQLModel

from src.domain.amygdala import _utc_now_iso


class OutboxMessage(SQLModel, table=True):
    """待投递/已投递的出站消息记录。"""

    __tablename__ = "outbox_messages"

    id: int | None = Field(default=None, primary_key=True)
    channel: str = Field(default="web", index=True, description="目标渠道：web/wechat/qq/email 等")
    session_id: str = Field(default="default", index=True, description="目标会话标识")
    content: str = Field(description="待发送文本")
    is_proactive: bool = Field(default=True, description="是否为主动发起/跨渠道消息")
    delivered: bool = Field(default=False, index=True, description="是否已被渠道适配器确认送达")
    created_at: str = Field(default_factory=_utc_now_iso, description="创建时间（ISO）")
    delivered_at: str = Field(default="", description="送达确认时间（ISO）")
