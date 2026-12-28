"""`outbox_messages` 表数据访问层。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func
from sqlmodel import Session, select

from src.domain.amygdala import _utc_now
from src.domain.outbox import OutboxMessage


class OutboxRepository:
    """封装统一发件箱 `outbox_messages` 表的持久化操作。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def enqueue(
        self,
        *,
        channel: str,
        session_id: str,
        content: str,
        is_proactive: bool = True,
        now: datetime | None = None,
    ) -> OutboxMessage:
        """新增一条待发送出站消息。"""
        msg = OutboxMessage(
            channel=channel,
            session_id=session_id,
            content=content,
            is_proactive=is_proactive,
            created_at=_utc_now(now).isoformat(),
        )
        try:
            self.session.add(msg)
            self.session.commit()
            self.session.refresh(msg)
            return msg
        except Exception:
            self.session.rollback()
            raise

    def list_pending(
        self,
        *,
        channel: str | None = None,
        session_id: str | None = None,
        limit: int = 50,
    ) -> list[OutboxMessage]:
        """按时间正序查询未投递消息。"""
        stmt = select(OutboxMessage).where(OutboxMessage.delivered == False)  # noqa: E712
        if channel is not None:
            stmt = stmt.where(OutboxMessage.channel == channel)
        if session_id is not None:
            stmt = stmt.where(OutboxMessage.session_id == session_id)
        stmt = stmt.order_by(OutboxMessage.id.asc()).limit(limit)  # type: ignore[union-attr]
        return list(self.session.exec(stmt).all())

    def mark_delivered(self, msg_id: int, *, now: datetime | None = None) -> OutboxMessage | None:
        """将指定出站消息标记为已送达（幂等）。"""
        msg = self.session.get(OutboxMessage, msg_id)
        if msg is None:
            return None
        if msg.delivered:
            return msg
        msg.delivered = True
        msg.delivered_at = _utc_now(now).isoformat()
        try:
            self.session.add(msg)
            self.session.commit()
            self.session.refresh(msg)
            return msg
        except Exception:
            self.session.rollback()
            raise

    def latest_proactive(self, channel: str, session_id: str) -> OutboxMessage | None:
        """返回指定目标最近一条主动发起消息。"""
        stmt = (
            select(OutboxMessage)
            .where(
                OutboxMessage.channel == channel,
                OutboxMessage.session_id == session_id,
                OutboxMessage.is_proactive == True,  # noqa: E712
            )
            .order_by(OutboxMessage.id.desc())  # type: ignore[union-attr]
            .limit(1)
        )
        return self.session.exec(stmt).first()

    def count_proactive_since(
        self,
        channel: str,
        session_id: str,
        since_iso: str | None = None,
    ) -> int:
        """统计指定时间之后（用于计算连续未回复数）的主动消息数。"""
        stmt = select(func.count()).select_from(OutboxMessage).where(
            OutboxMessage.channel == channel,
            OutboxMessage.session_id == session_id,
            OutboxMessage.is_proactive == True,  # noqa: E712
        )
        if since_iso:
            stmt = stmt.where(OutboxMessage.created_at > since_iso)
        return int(self.session.exec(stmt).one())

    def count_pending(self) -> int:
        """统计当前未投递消息总数。"""
        stmt = select(func.count()).select_from(OutboxMessage).where(
            OutboxMessage.delivered == False  # noqa: E712
        )
        return int(self.session.exec(stmt).one())
