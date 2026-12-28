"""单一意识流调度器：渠道初筛 + 防抖合批 + 优先级串行消费 + 零成本心跳。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import itertools
import logging
from typing import Any

from sqlalchemy.engine import Engine
from sqlmodel import Session

from src.agent.llm import LLMClient, ToolSpec
from src.domain.amygdala import _utc_now
from src.domain.event import EventPriority, IncomingEvent
from src.services.living import LivingAgentService
from src.storage.repositories import MessageRepository

logger = logging.getLogger(__name__)


def should_wake_for_event(event: IncomingEvent) -> tuple[bool, str]:
    """零 LLM 成本渠道初筛：过滤自激事件、垃圾邮件与未 @ 的群聊闲聊。"""
    if event.source == "self":
        return False, "self_source"
    if event.metadata.get("is_spam"):
        return False, "spam"
    if event.metadata.get("is_group") and not event.metadata.get("mentioned"):
        return False, "group_not_mentioned"
    return True, ""


class MindLoop:
    """串行化多渠道事件与后台内省/睡眠整理的意识流调度器。"""

    def __init__(
        self,
        engine: Engine,
        llm_factory: Callable[[], LLMClient],
        *,
        debounce_seconds: float = 2.0,
        idle_think_minutes: float = 15.0,
        heartbeat_interval_seconds: float = 60.0,
        sleep_hour: int = 3,
        external_tools: list[ToolSpec] | None = None,
    ) -> None:
        self.engine = engine
        self.llm_factory = llm_factory
        self.debounce_seconds = debounce_seconds
        self.idle_think_minutes = idle_think_minutes
        self.heartbeat_interval_seconds = heartbeat_interval_seconds
        self.sleep_hour = sleep_hour
        self.external_tools = list(external_tools or [])

        self.dirty = False
        self.last_active_at: datetime | None = None
        self.last_sleep_date: str = ""
        self.next_check_at: datetime | None = None

        self._seq = itertools.count()
        self._queue: asyncio.PriorityQueue[tuple[int, int, IncomingEvent]] | None = None
        self._lock: asyncio.Lock | None = None
        self._debounce_buf: dict[tuple[str, str], tuple[IncomingEvent, asyncio.TimerHandle]] = {}
        self._subscribers: dict[asyncio.Queue[dict[str, Any]], asyncio.AbstractEventLoop] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._stop = False

    def _ensure_loop_primitives(self) -> tuple[asyncio.PriorityQueue[tuple[int, int, IncomingEvent]], asyncio.Lock]:
        if self._queue is None:
            self._queue = asyncio.PriorityQueue()
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._queue, self._lock

    def subscribe_outbox(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers[q] = asyncio.get_running_loop()
        return q

    def unsubscribe_outbox(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.pop(q, None)

    def _broadcast_outbox(self, item: dict[str, Any] | None) -> None:
        if not item:
            return
        for q, loop in list(self._subscribers.items()):
            try:
                loop.call_soon_threadsafe(q.put_nowait, item)
            except RuntimeError:
                self._subscribers.pop(q, None)

    def _enqueue(self, event: IncomingEvent) -> None:
        queue, _ = self._ensure_loop_primitives()
        queue.put_nowait((int(event.priority), next(self._seq), event))

    def _flush_debounced(self, key: tuple[str, str]) -> None:
        entry = self._debounce_buf.pop(key, None)
        if entry is not None:
            self._enqueue(entry[0])

    async def submit(self, event: IncomingEvent) -> dict[str, Any]:
        """接收入站事件：先初筛（0 LLM 成本），再对同会话连发消息短防抖合批。"""
        wake, reason = should_wake_for_event(event)
        if not wake:
            if event.kind == "message" and not event.metadata.get("is_spam"):
                with Session(self.engine) as session:
                    MessageRepository(session).add_message(
                        session_id=event.scoped_session_id,
                        role="user",
                        content=event.content,
                        now=event.created_at,
                    )
            return {"accepted": False, "queued": False, "reason": reason}

        self.dirty = True
        self.last_active_at = _utc_now(event.created_at)

        if event.kind == "message" and self.debounce_seconds > 0:
            loop = asyncio.get_running_loop()
            key = (event.channel, event.session_id)
            existing = self._debounce_buf.pop(key, None)
            if existing is not None:
                prev_event, handle = existing
                handle.cancel()
                prev_event.content = f"{prev_event.content}\n{event.content}"
                prev_event.priority = min(prev_event.priority, event.priority)
                merged = prev_event
            else:
                merged = event
            handle = loop.call_later(self.debounce_seconds, self._flush_debounced, key)
            self._debounce_buf[key] = (merged, handle)
            return {"accepted": True, "queued": True, "debounced": True, "reason": ""}

        self._enqueue(event)
        return {"accepted": True, "queued": True, "debounced": False, "reason": ""}

    def heartbeat_tick(self, now: datetime | None = None) -> list[str]:
        """零 LLM 成本心跳：仅在满足空闲脏数据 / 前瞻到期 / 每日睡眠点时入队。"""
        current_time = _utc_now(now)
        local_time = now if (now is not None and now.tzinfo is not None) else datetime.now().astimezone()
        scheduled: list[str] = []

        today = local_time.date().isoformat()
        if local_time.hour == self.sleep_hour and self.last_sleep_date != today:
            self.last_sleep_date = today
            self._enqueue(
                IncomingEvent(
                    channel="web",
                    session_id="default",
                    content="每日睡眠整理：复盘当日经历并压缩低留存记忆。",
                    kind="sleep_consolidate",
                    source="system",
                    priority=EventPriority.IDLE,
                    created_at=current_time,
                )
            )
            scheduled.append("sleep_consolidate")
            return scheduled

        if self.next_check_at is not None and current_time >= self.next_check_at:
            self.next_check_at = None
            self._enqueue(
                IncomingEvent(
                    channel="web",
                    session_id="default",
                    content="前瞻唤醒时间到达，检查是否需要跟进或整理。",
                    kind="internal_think",
                    source="system",
                    priority=EventPriority.IDLE,
                    created_at=current_time,
                )
            )
            scheduled.append("prospective_think")
            return scheduled

        if self.dirty and self.last_active_at is not None:
            idle_minutes = (current_time - self.last_active_at).total_seconds() / 60.0
            if idle_minutes >= self.idle_think_minutes:
                self.dirty = False
                self._enqueue(
                    IncomingEvent(
                        channel="web",
                        session_id="default",
                        content="空闲内省：整理新信息并决定是否需要主动联系。",
                        kind="internal_think",
                        source="system",
                        priority=EventPriority.IDLE,
                        created_at=current_time,
                    )
                )
                scheduled.append("idle_think")

        return scheduled

    def process_one(self, event: IncomingEvent, now: datetime | None = None) -> dict[str, Any]:
        """串行处理单条已通过初筛的事件（同步方法，供 worker 与测试共用）。"""
        current_time = _utc_now(now or event.created_at)
        urgent = bool(event.metadata.get("urgent", False))
        with Session(self.engine) as session:
            service = LivingAgentService(
                session,
                self.llm_factory(),
                external_tools=self.external_tools,
            )

            if event.kind == "sleep_consolidate":
                think_res = service.think(trigger_event=event, now=current_time, urgent=urgent)
                cons_res = service.consolidate_memories(now=current_time)
                self.dirty = False
                self._broadcast_outbox(think_res.get("sent_outbox"))
                return {**think_res, "consolidated": cons_res}

            result = service.think(trigger_event=event, now=current_time, urgent=urgent)
            if event.kind == "internal_think":
                self.dirty = False
            next_mins = result.get("next_check_minutes")
            if isinstance(next_mins, (int, float)) and next_mins > 0:
                self.next_check_at = current_time + timedelta(minutes=float(next_mins))
            self._broadcast_outbox(result.get("sent_outbox"))
            return result

    async def run_serial(self, event: IncomingEvent, now: datetime | None = None) -> dict[str, Any]:
        """在意识流锁保护下执行单条事件，供同步 HTTP 入口复用。"""
        _, lock = self._ensure_loop_primitives()
        async with lock:
            return await asyncio.to_thread(self.process_one, event, now)

    async def drain_one(self) -> dict[str, Any]:
        """从优先队列取出一条事件并在意识流锁保护下执行。"""
        queue, lock = self._ensure_loop_primitives()
        _, _, event = await queue.get()
        try:
            async with lock:
                return await asyncio.to_thread(self.process_one, event)
        finally:
            queue.task_done()

    async def _worker_loop(self) -> None:
        while not self._stop:
            try:
                await self.drain_one()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("MindLoop worker failed while processing event")

    async def _heartbeat_loop(self) -> None:
        while not self._stop:
            try:
                self.heartbeat_tick()
                await asyncio.sleep(self.heartbeat_interval_seconds)
            except asyncio.CancelledError:
                break

    async def start(self) -> None:
        self._stop = False
        self._ensure_loop_primitives()
        if not self._tasks:
            self._tasks = [
                asyncio.create_task(self._worker_loop()),
                asyncio.create_task(self._heartbeat_loop()),
            ]

    async def stop(self) -> None:
        self._stop = True
        for _, handle in self._debounce_buf.values():
            handle.cancel()
        self._debounce_buf.clear()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
