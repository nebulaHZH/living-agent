"""`messages` 表数据访问层。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, select

from src.domain.amygdala import _utc_now
from src.domain.message import Message
from src.domain.worker import WorkerJob


class MessageRepository:
    """封装短期对话流水 `messages` 表的持久化操作。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def add_message(
        self,
        *,
        session_id: str,
        role: str,
        content: str,
        now: datetime | None = None,
    ) -> Message:
        """写入一条对话消息并返回刷新后的实体。"""
        msg = Message(
            session_id=session_id,
            role=role,
            content=content,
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

    def list_recent(self, session_id: str = "default", *, limit: int = 16) -> list[Message]:
        """按时间正序返回指定会话最近 limit 条消息。"""
        if limit <= 0:
            return []
        stmt = (
            select(Message)
            .where(Message.session_id == session_id)
            .order_by(Message.id.desc())  # type: ignore[union-attr]
            .limit(limit)
        )
        rows = list(self.session.exec(stmt).all())
        rows.reverse()
        return rows

    def latest_message(self, session_id: str | None = None, *, role: str | None = None) -> Message | None:
        """返回最新一条消息（可选按 session_id 与 role 过滤）。"""
        stmt = select(Message)
        if session_id is not None:
            stmt = stmt.where(Message.session_id == session_id)
        if role is not None:
            stmt = stmt.where(Message.role == role)
        stmt = stmt.order_by(Message.id.desc()).limit(1)  # type: ignore[union-attr]
        return self.session.exec(stmt).first()

    def list_sessions(self) -> list[dict[str, Any]]:
        """按最近活跃倒序返回所有会话概要（含首条消息生成的可读标题）。"""
        stmt = select(Message).order_by(Message.id.desc())  # type: ignore[union-attr]
        rows = list(self.session.exec(stmt).all())
        first_user_title: dict[str, str] = {}
        first_any_title: dict[str, str] = {}
        for msg in reversed(rows):
            first_line = (msg.content or "").strip().splitlines()[0].strip() if (msg.content or "").strip() else ""
            if first_line and msg.session_id not in first_any_title:
                first_any_title[msg.session_id] = first_line[:18] + ("…" if len(first_line) > 18 else "")
            if first_line and msg.role == "user" and msg.session_id not in first_user_title:
                first_user_title[msg.session_id] = first_line[:18] + ("…" if len(first_line) > 18 else "")

        seen: set[str] = set()
        sessions: list[dict[str, Any]] = []
        for msg in rows:
            if msg.session_id in seen:
                continue
            seen.add(msg.session_id)
            if ":" in msg.session_id:
                channel, sid = msg.session_id.split(":", 1)
            else:
                channel, sid = "web", msg.session_id
            if channel == "agent" and ":" in sid:
                agent_name, job_num = sid.split(":", 1)
                job_title = ""
                if job_num.isdigit():
                    job = self.session.get(WorkerJob, int(job_num))
                    if job is not None:
                        raw_t = (job.title or "").strip()
                        if not raw_t and job.prompt:
                            first = job.prompt.strip().splitlines()[0].strip()
                            for prefix in ("目标：", "目标:", "背景：", "背景:"):
                                if first.startswith(prefix):
                                    first = first[len(prefix) :].strip()
                            raw_t = first[:18] + ("…" if len(first) > 18 else "")
                        job_title = raw_t
                title = job_title or f"{agent_name} 协作"
            else:
                title = first_user_title.get(msg.session_id) or first_any_title.get(msg.session_id) or "新对话"
            sessions.append(
                {
                    "scoped_session_id": msg.session_id,
                    "channel": channel,
                    "session_id": sid,
                    "title": title,
                    "last_role": msg.role,
                    "last_content": msg.content,
                    "last_at": msg.created_at,
                }
            )
        return sessions

    def delete_session(self, session_id: str) -> int:
        """删除指定会话的所有短期消息记录。"""
        stmt = select(Message).where(Message.session_id == session_id)
        rows = list(self.session.exec(stmt).all())
        if not rows:
            return 0
        try:
            for row in rows:
                self.session.delete(row)
            self.session.commit()
            return len(rows)
        except Exception:
            self.session.rollback()
            raise

    def count_messages(self, session_id: str | None = None) -> int:
        """统计消息总数（可选按 session_id 过滤）。"""
        stmt = select(func.count()).select_from(Message)
        if session_id is not None:
            stmt = stmt.where(Message.session_id == session_id)
        return int(self.session.exec(stmt).one())

    def list_overflow(self, session_id: str, *, keep_recent: int = 12) -> list[Message]:
        """按时间正序返回某会话超出最近 keep_recent 条的溢出旧消息。"""
        keep = max(0, int(keep_recent))
        stmt = (
            select(Message)
            .where(Message.session_id == session_id)
            .order_by(Message.id.asc())  # type: ignore[union-attr]
        )
        rows = list(self.session.exec(stmt).all())
        if keep == 0:
            return rows
        if len(rows) <= keep:
            return []
        return rows[:-keep]

    def delete_by_ids(self, ids: list[int]) -> int:
        """按主键列表批量删除旧工作记忆消息。"""
        clean_ids = [int(i) for i in ids if i is not None]
        if not clean_ids:
            return 0
        stmt = select(Message).where(Message.id.in_(clean_ids))  # type: ignore[union-attr]
        rows = list(self.session.exec(stmt).all())
        if not rows:
            return 0
        try:
            for row in rows:
                self.session.delete(row)
            self.session.commit()
            return len(rows)
        except Exception:
            self.session.rollback()
            raise
