"""`inbox_events` 持久化入站邮箱数据访问层。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlmodel import Session, select

from src.domain.amygdala import _parse_iso, _utc_now
from src.domain.event import IncomingEvent
from src.domain.inbox import InboxEvent


def _clean_meta(meta: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in (meta or {}).items() if not str(k).startswith("_")}


class InboxRepository:
    """封装持久化入站邮箱 `inbox_events` 表的入队、恢复与状态流转。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def enqueue(self, event: IncomingEvent, now: datetime | None = None) -> InboxEvent:
        now_iso = _utc_now(now or event.created_at).isoformat()
        row = InboxEvent(
            channel=event.channel,
            session_id=event.session_id,
            content=event.content,
            sender=event.sender,
            kind=event.kind,
            source=event.source,
            priority=int(event.priority),
            tags=list(event.tags),
            meta=_clean_meta(event.metadata),
            attachments=list(event.attachments),
            status="pending",
            attempts=0,
            last_error="",
            created_at=_utc_now(event.created_at).isoformat(),
            updated_at=now_iso,
        )
        try:
            self.session.add(row)
            self.session.commit()
            self.session.refresh(row)
            return row
        except Exception:
            self.session.rollback()
            raise

    def append_merged(
        self,
        event_id: int,
        extra_content: str,
        *,
        extra_attachments: list[str] | None = None,
        min_priority: int | None = None,
        now: datetime | None = None,
    ) -> InboxEvent | None:
        row = self.session.get(InboxEvent, int(event_id))
        if row is None:
            return None
        row.content = f"{row.content}\n{extra_content}" if row.content else extra_content
        if extra_attachments:
            row.attachments = [*list(row.attachments), *extra_attachments]
        if min_priority is not None:
            row.priority = min(int(row.priority), int(min_priority))
        row.updated_at = _utc_now(now).isoformat()
        try:
            self.session.add(row)
            self.session.commit()
            self.session.refresh(row)
            return row
        except Exception:
            self.session.rollback()
            raise

    def recover_pending(self, now: datetime | None = None) -> list[InboxEvent]:
        """重启恢复：将上次中断的 processing 重置为 pending，并按优先级与入队顺序返回所有待消费记录。"""
        now_iso = _utc_now(now).isoformat()
        stmt = (
            select(InboxEvent)
            .where(InboxEvent.status.in_(["pending", "processing"]))  # type: ignore[attr-defined]
            .order_by(InboxEvent.priority.asc(), InboxEvent.id.asc())  # type: ignore[attr-defined,union-attr]
        )
        rows = list(self.session.exec(stmt).all())
        changed = False
        for r in rows:
            if r.status == "processing":
                r.status = "pending"
                r.updated_at = now_iso
                self.session.add(r)
                changed = True
        if changed:
            self.session.commit()
        return rows

    def mark_processing(self, event_id: int, now: datetime | None = None) -> None:
        row = self.session.get(InboxEvent, int(event_id))
        if row is None:
            return
        row.status = "processing"
        row.updated_at = _utc_now(now).isoformat()
        self.session.add(row)
        self.session.commit()

    def mark_done(self, event_id: int, now: datetime | None = None) -> None:
        row = self.session.get(InboxEvent, int(event_id))
        if row is None:
            return
        row.status = "done"
        row.last_error = ""
        row.updated_at = _utc_now(now).isoformat()
        self.session.add(row)
        self.session.commit()

    def mark_retry(self, event_id: int, error: str, now: datetime | None = None) -> int:
        row = self.session.get(InboxEvent, int(event_id))
        if row is None:
            return 0
        row.attempts = int(row.attempts) + 1
        row.status = "pending"
        row.last_error = str(error)[:500]
        row.updated_at = _utc_now(now).isoformat()
        self.session.add(row)
        self.session.commit()
        return row.attempts

    def mark_failed(self, event_id: int, error: str, now: datetime | None = None) -> None:
        row = self.session.get(InboxEvent, int(event_id))
        if row is None:
            return
        row.attempts = int(row.attempts) + 1
        row.status = "failed"
        row.last_error = str(error)[:500]
        row.updated_at = _utc_now(now).isoformat()
        self.session.add(row)
        self.session.commit()

    def get(self, event_id: int) -> InboxEvent | None:
        return self.session.get(InboxEvent, int(event_id))

    @staticmethod
    def to_incoming_event(row: InboxEvent) -> IncomingEvent:
        meta = dict(row.meta or {})
        meta["_inbox_id"] = row.id
        meta["_attempts"] = int(row.attempts or 0)
        return IncomingEvent(
            channel=row.channel,
            session_id=row.session_id,
            content=row.content,
            sender=row.sender,
            kind=row.kind,
            source=row.source,
            priority=int(row.priority),
            tags=list(row.tags or []),
            metadata=meta,
            attachments=list(row.attachments or []),
            created_at=_parse_iso(row.created_at) or _utc_now(),
        )
