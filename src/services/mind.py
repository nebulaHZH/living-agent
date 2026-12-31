"""单一意识流调度器：渠道初筛 + 防抖合批 + 优先级串行消费 + 零成本心跳。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import itertools
import logging
import random
from typing import Any

from sqlalchemy.engine import Engine
from sqlmodel import Session

from src.agent.llm import LLMClient, ToolSpec
from src.agent.persona import MindStreamStore, PersonaStore
from src.agent.vision import stored_content
from src.domain.amygdala import _utc_now
from src.domain.event import EventPriority, IncomingEvent
from src.services.living import LivingAgentService, _default_mind_stream_store, _is_quiet_hour, _outbox_dict
from src.storage.repositories import AmygdalaRepository, InboxRepository, MessageRepository, OutboxRepository

logger = logging.getLogger(__name__)
_NON_USER_CHANNELS = frozenset({"sandbox", "agent", "system"})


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
        idle_think_minutes: float | None = None,
        idle_think_range: tuple[float, float] = (0.5, 20.0),
        heartbeat_interval_seconds: float = 15.0,
        sleep_hour: int = 3,
        quiet_hours: tuple[int, int] = (2, 7),
        history_limit: int = 12,
        archive_min_overflow: int = 6,
        proactive_cooldown_hours: float = 0.15,
        max_unanswered: int = 3,
        enable_spontaneous: bool = True,
        daily_wander_budget: int | None = None,
        wander_threshold_range: tuple[float, float] = (12.0, 28.0),
        bubble_delay_range: tuple[float, float] = (1.5, 3.0),
        max_retries: int = 2,
        retry_delays: tuple[float, ...] = (3.0, 10.0),
        rng: random.Random | None = None,
        external_tools: list[ToolSpec] | None = None,
        persona_store: PersonaStore | None = None,
        mind_stream_store: MindStreamStore | None = None,
    ) -> None:
        self.engine = engine
        self.llm_factory = llm_factory
        self.debounce_seconds = debounce_seconds
        self.idle_think_minutes = float(idle_think_minutes) if idle_think_minutes is not None else None
        self.idle_think_range = (
            max(0.1, float(idle_think_range[0])),
            max(max(0.1, float(idle_think_range[0])), float(idle_think_range[1])),
        )
        self.heartbeat_interval_seconds = heartbeat_interval_seconds
        self.sleep_hour = sleep_hour
        self.quiet_hours = (int(quiet_hours[0]), int(quiet_hours[1]))
        self.history_limit = max(1, int(history_limit))
        self.archive_min_overflow = max(1, int(archive_min_overflow))
        self.proactive_cooldown_hours = max(0.0, float(proactive_cooldown_hours))
        self.max_unanswered = max(1, int(max_unanswered))
        self.enable_spontaneous = bool(enable_spontaneous)
        self.daily_wander_budget = max(0, int(daily_wander_budget)) if daily_wander_budget is not None else None
        low_w = max(1.0, float(wander_threshold_range[0]))
        high_w = max(low_w, float(wander_threshold_range[1]))
        self.wander_threshold_range = (low_w, high_w)
        self.bubble_delay_range = bubble_delay_range
        self.max_retries = max(0, int(max_retries))
        self.retry_delays = tuple(max(0.0, float(d)) for d in retry_delays) or (3.0, 10.0)
        self._rng = rng or random.Random()
        self.external_tools = list(external_tools or [])
        self.persona_store = persona_store
        self.mind_stream_store = mind_stream_store

        self.dirty = False
        self.last_active_at: datetime | None = None
        self.next_idle_delay_minutes: float | None = None
        self.last_active_target: tuple[str, str] = self._load_last_active_target()
        self.last_sleep_date: str = ""
        self.next_check_at: datetime | None = None
        self.wander_impulse: float = 0.0
        self.wander_threshold: float = self._rng.uniform(*self.wander_threshold_range)
        self.wander_date: str = ""
        self.wander_count_today: int = 0
        self._last_heartbeat_at: datetime | None = None

        self._seq = itertools.count()
        self._queue: asyncio.PriorityQueue[tuple[int, int, IncomingEvent]] | None = None
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending_archives: set[str] = set()
        self._debounce_buf: dict[tuple[str, str], tuple[IncomingEvent, asyncio.TimerHandle]] = {}
        self._subscribers: dict[asyncio.Queue[dict[str, Any]], tuple[asyncio.AbstractEventLoop, bool]] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._bubble_tasks: set[asyncio.Task[None]] = set()
        self._retry_handles: set[asyncio.TimerHandle] = set()
        self._stop = False
        self._activity: dict[str, Any] = {
            "state": "idle",
            "task": "",
            "detail": "",
            "channel": "",
            "session_id": "",
            "steps": [],
            "updated_at": "",
        }

    def set_active_target(self, channel: str | None, session_id: str | None) -> None:
        """记录最近活跃的用户会话，禁止内部/子 Agent 渠道覆盖。"""
        ch = (channel or "").strip()
        sid = (session_id or "").strip()
        if ch and sid and ch not in _NON_USER_CHANNELS:
            self.last_active_target = (ch, sid)

    def _load_last_active_target(self) -> tuple[str, str]:
        try:
            with Session(self.engine) as session:
                for row in MessageRepository(session).list_sessions():
                    ch = str(row.get("channel") or "").strip()
                    sid = str(row.get("session_id") or "").strip()
                    if ch and sid and ch not in _NON_USER_CHANNELS:
                        return (ch, sid)
        except Exception:
            pass
        return ("web", "default")

    def _ensure_loop_primitives(self) -> tuple[asyncio.PriorityQueue[tuple[int, int, IncomingEvent]], asyncio.Lock]:
        if self._queue is None:
            self._queue = asyncio.PriorityQueue()
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._queue, self._lock

    def subscribe_outbox(self, *, include_status: bool = False) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers[q] = (asyncio.get_running_loop(), bool(include_status))
        return q

    def unsubscribe_outbox(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.pop(q, None)

    def activity_snapshot(self) -> dict[str, Any]:
        return dict(self._activity)

    def _broadcast_payload(self, payload: dict[str, Any], *, is_status: bool = False) -> None:
        for q, (loop, wants_status) in list(self._subscribers.items()):
            if is_status and not wants_status:
                continue
            try:
                loop.call_soon_threadsafe(q.put_nowait, payload)
            except RuntimeError:
                self._subscribers.pop(q, None)

    def _set_activity(
        self,
        state: str,
        *,
        task: str | None = None,
        detail: str = "",
        channel: str = "",
        session_id: str = "",
        steps: list[dict[str, str]] | None = None,
    ) -> None:
        self._activity = {
            "state": state,
            "task": self._activity.get("task", "") if task is None else task,
            "detail": detail,
            "channel": channel,
            "session_id": session_id,
            "steps": list(self._activity.get("steps") or []) if steps is None else list(steps),
            "updated_at": _utc_now().isoformat(),
        }
        self._broadcast_payload({"type": "mind_status", **self._activity}, is_status=True)

    @staticmethod
    def _describe_event_task(event: IncomingEvent, *, is_worker_callback: bool = False) -> str:
        first_line = (event.content or "").strip().splitlines()[0].strip() if (event.content or "").strip() else ""
        short = first_line[:56] + ("…" if len(first_line) > 56 else "")
        if is_worker_callback:
            return f"验收子任务：{short}" if short else "验收子任务回报"
        if event.metadata.get("hungry_notify"):
            return "口粮偏低，准备找你喊饿"
        if event.kind == "sleep_consolidate":
            return "后台整理长期记忆"
        if event.kind == "spontaneous_think":
            return "自主探索 / 查看便利贴"
        if event.kind == "internal_think":
            return "后台内省复盘"
        if event.kind == "message":
            return f"回复消息：{short}" if short else "回复用户消息"
        return f"处理事件：{short}" if short else "处理外部事件"

    @staticmethod
    def _format_step_label(step: dict[str, Any]) -> tuple[str, str]:
        kind = str(step.get("kind") or "thought")
        if kind == "tool":
            name = str(step.get("name") or "")
            raw_args = step.get("args")
            args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
            labels = {
                "recall_memories": "翻查海马体回忆",
                "save_memory": "记录长期记忆",
                "emphasize_memory": "强化重要记忆",
                "manage_notes": "更新便利贴",
                "send_message": "发送消息",
                "read_project_file": "阅读项目源码",
                "project_read_file": "阅读项目源码",
                "list_project_files": "浏览项目目录",
                "project_list_files": "浏览项目目录",
                "project_git_status": "查看 Git 状态",
                "dispatch_worker": "派发编码任务",
                "continue_worker_job": "继续推进任务",
                "inspect_worker_diff": "审阅代码 Diff",
                "list_worker_jobs": "查看任务列表",
                "sandbox_exec": "在沙箱运行命令",
                "sandbox_read_file": "读取沙箱文件",
                "sandbox_write_file": "写入沙箱文件",
                "sandbox_list_files": "浏览沙箱目录",
                "web_search": "搜索网页",
                "hn_search": "逛 Hacker News",
                "fetch_webpage": "阅读网页",
                "fetch_rss": "拉取 RSS",
            }
            label = labels.get(name, f"调用 {name}")
            hint = ""
            for key in ("path", "query", "title", "url", "command", "action", "topic", "text"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    hint = val.strip().splitlines()[0][:80]
                    break
            text = f"{label}：{hint}" if hint else label
            return "tool", text
        if kind == "speaking":
            return "speaking", str(step.get("text") or "正在组织回复…")
        return "thought", str(step.get("text") or "").strip()[:300]

    def _on_think_step(self, step: dict[str, Any]) -> None:
        kind, text = self._format_step_label(step)
        if not text:
            return
        steps = list(self._activity.get("steps") or [])
        steps.append({"kind": kind, "text": text})
        steps = steps[-20:]
        detail = text if kind in {"tool", "speaking"} else str(self._activity.get("detail") or "正在思考…")
        self._set_activity(
            "thinking",
            detail=detail[:90],
            channel=str(self._activity.get("channel") or ""),
            session_id=str(self._activity.get("session_id") or ""),
            steps=steps,
        )

    def broadcast_status(self, payload: dict[str, Any]) -> None:
        """向订阅了状态流的 WebSocket 客户端广播实时事件（如子 Agent 工具轨迹）。"""
        self._broadcast_payload(payload, is_status=True)

    def _broadcast_outbox(self, item: dict[str, Any] | None) -> None:
        if not item:
            return
        self._broadcast_payload(item)

    def _schedule_delayed_bubbles(self, items: list[dict[str, Any]]) -> None:
        """后台分批延迟投递第 2~3 条气泡到 Outbox + WebSocket，不阻塞当前请求。"""
        if not items:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        async def _deliver() -> None:
            low, high = self.bubble_delay_range
            for bubble in items:
                if self._stop:
                    return
                delay = self._rng.uniform(low, high) if high > low else max(0.0, low)
                if delay > 0:
                    await asyncio.sleep(delay)
                if self._stop:
                    return
                with Session(self.engine) as session:
                    out = OutboxRepository(session).enqueue(
                        channel=str(bubble["channel"]),
                        session_id=str(bubble["session_id"]),
                        content=str(bubble["content"]),
                        is_proactive=bool(bubble.get("is_proactive", False)),
                    )
                    payload = _outbox_dict(out)
                self._broadcast_outbox(payload)

        def _spawn() -> None:
            task = asyncio.create_task(_deliver())
            self._bubble_tasks.add(task)
            task.add_done_callback(self._bubble_tasks.discard)

        try:
            loop.call_soon_threadsafe(_spawn)
        except RuntimeError:
            pass

    def _enqueue(self, event: IncomingEvent) -> None:
        queue, _ = self._ensure_loop_primitives()
        queue.put_nowait((int(event.priority), next(self._seq), event))

    def _schedule_archive(self, channel: str, session_id: str) -> bool:
        """在不阻塞当前回复的前提下，向后台队列异步投递会话滑窗归档事件。"""
        scoped = f"{channel}:{session_id}"
        if scoped in self._pending_archives:
            return False
        ev = IncomingEvent(
            channel=channel,
            session_id=session_id,
            content="短期工作记忆超窗，后台归档至海马体。",
            kind="archive_context",
            source="system",
            priority=EventPriority.IDLE,
        )
        loop = self._loop
        if loop is not None and not loop.is_closed():
            self._pending_archives.add(scoped)
            try:
                loop.call_soon_threadsafe(self._enqueue, ev)
                return True
            except RuntimeError:
                self._pending_archives.discard(scoped)
                return False
        return False

    def _flush_debounced(self, key: tuple[str, str]) -> None:
        entry = self._debounce_buf.pop(key, None)
        if entry is not None:
            self._enqueue(entry[0])

    @staticmethod
    def _is_durable_event(event: IncomingEvent) -> bool:
        return event.source == "external" and event.kind in {"message", "event"}

    def recover_pending_inbox(self) -> int:
        """重启恢复：将 SQLite 入站邮箱里未消化的外部消息/事件重新排入优先队列。"""
        with Session(self.engine) as session:
            rows = InboxRepository(session).recover_pending()
            events = [InboxRepository.to_incoming_event(row) for row in rows]
        for ev in events:
            self._enqueue(ev)
        return len(events)

    async def submit(self, event: IncomingEvent) -> dict[str, Any]:
        """接收入站事件：先初筛（0 LLM 成本），外部事件先落 SQLite 入站邮箱，再对同会话连发防抖合批。"""
        wake, reason = should_wake_for_event(event)
        if not wake:
            if event.kind == "message" and not event.metadata.get("is_spam"):
                with Session(self.engine) as session:
                    MessageRepository(session).add_message(
                        session_id=event.scoped_session_id,
                        role="user",
                        content=stored_content(event.content, event.attachments),
                        now=event.created_at,
                    )
            return {"accepted": False, "queued": False, "reason": reason}

        self.dirty = True
        self.last_active_at = _utc_now(event.created_at)
        self.next_idle_delay_minutes = self._sample_idle_delay()
        if event.source == "external" and event.kind in {"message", "event"}:
            self.set_active_target(event.channel, event.session_id)

        if event.kind == "message" and self.debounce_seconds > 0:
            loop = asyncio.get_running_loop()
            key = (event.channel, event.session_id)
            existing = self._debounce_buf.pop(key, None)
            if existing is not None:
                prev_event, handle = existing
                handle.cancel()
                prev_event.content = f"{prev_event.content}\n{event.content}"
                prev_event.attachments = [*prev_event.attachments, *event.attachments]
                prev_event.priority = min(prev_event.priority, event.priority)
                prev_inbox_id = prev_event.metadata.get("_inbox_id")
                if isinstance(prev_inbox_id, int):
                    with Session(self.engine) as session:
                        InboxRepository(session).append_merged(
                            prev_inbox_id,
                            event.content,
                            extra_attachments=event.attachments,
                            min_priority=int(prev_event.priority),
                        )
                merged = prev_event
            else:
                if self._is_durable_event(event) and not isinstance(event.metadata.get("_inbox_id"), int):
                    with Session(self.engine) as session:
                        row = InboxRepository(session).enqueue(event)
                        event.metadata["_inbox_id"] = row.id
                merged = event
            handle = loop.call_later(self.debounce_seconds, self._flush_debounced, key)
            self._debounce_buf[key] = (merged, handle)
            return {"accepted": True, "queued": True, "debounced": True, "reason": ""}

        if self._is_durable_event(event) and not isinstance(event.metadata.get("_inbox_id"), int):
            with Session(self.engine) as session:
                row = InboxRepository(session).enqueue(event)
                event.metadata["_inbox_id"] = row.id
        self._enqueue(event)
        return {"accepted": True, "queued": True, "debounced": False, "reason": ""}

    def heartbeat_tick(self, now: datetime | None = None) -> list[str]:
        """零 LLM 成本心跳：仅在空闲且满足脏数据 / 前瞻到期 / 每日睡眠点时入队。"""
        if (self._lock is not None and self._lock.locked()) or bool(self._debounce_buf):
            return []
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
                    content="夜深了，迷迷糊糊把今天发生的事在脑子里过了一遍。",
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
            target_ch, target_sid = self.last_active_target
            self._enqueue(
                IncomingEvent(
                    channel=target_ch,
                    session_id=target_sid,
                    content="时间到了，忽然想起刚才心里记着要看一眼或跟对方说一声的事。",
                    kind="internal_think",
                    source="system",
                    priority=EventPriority.IDLE,
                    metadata={"urgent": True},
                    created_at=current_time,
                )
            )
            scheduled.append("prospective_think")
            return scheduled

        if self.dirty and self.last_active_at is not None:
            idle_minutes = (current_time - self.last_active_at).total_seconds() / 60.0
            target_delay = (
                self.idle_think_minutes
                if self.idle_think_minutes is not None
                else (self.next_idle_delay_minutes if self.next_idle_delay_minutes is not None else self._sample_idle_delay())
            )
            if self.idle_think_minutes is None and self.next_idle_delay_minutes is None:
                self.next_idle_delay_minutes = target_delay
            if idle_minutes >= target_delay:
                self.dirty = False
                self.next_idle_delay_minutes = None
                self._last_heartbeat_at = current_time
                target_ch, target_sid = self.last_active_target
                self._enqueue(
                    IncomingEvent(
                        channel=target_ch,
                        session_id=target_sid,
                        content="刚清闲下来，脑子里自然回味了一下刚才的事。",
                        kind="internal_think",
                        source="system",
                        priority=EventPriority.IDLE,
                        created_at=current_time,
                    )
                )
                scheduled.append("idle_think")
                return scheduled

        # 清醒时段（默认 07:00–次日 02:00，避开 quiet_hours 睡眠窗）的仿生心理冲动累积
        prev_hb = self._last_heartbeat_at
        self._last_heartbeat_at = current_time
        if (
            self.enable_spontaneous
            and (self.daily_wander_budget is None or self.daily_wander_budget > 0)
            and prev_hb is not None
            and not _is_quiet_hour(local_time, self.quiet_hours)
        ):
            if self.wander_date != today:
                self.wander_date = today
                self.wander_count_today = 0
                self.wander_impulse = 0.0
                return scheduled
            if self.daily_wander_budget is None or self.wander_count_today < self.daily_wander_budget:
                delta_min = max(0.0, (current_time - prev_hb).total_seconds() / 60.0)
                if delta_min > 0.0:
                    arousal, curiosity_count = self._read_drive_signals()
                    rate = 0.6 + 0.35 * curiosity_count + 0.8 * arousal
                    self.wander_impulse += delta_min * rate
                    if self.wander_impulse >= self.wander_threshold:
                        self.wander_impulse = 0.0
                        self.wander_threshold = self._rng.uniform(*self.wander_threshold_range)
                        self.wander_count_today += 1
                        target_ch, target_sid = self.last_active_target
                        self._enqueue(
                            IncomingEvent(
                                channel=target_ch,
                                session_id=target_sid,
                                content=(
                                    "这会儿没人找你，先看一眼便利贴里有没有能顺手推进的事，或者逛逛感兴趣的内容、折腾点小东西。"
                                    "有新进展、好玩发现或想聊的话题就自然跟对方说一声，不用过度拘谨。"
                                ),
                                kind="spontaneous_think",
                                source="system",
                                priority=EventPriority.IDLE,
                                created_at=current_time,
                            )
                        )
                        scheduled.append("spontaneous_think")

        return scheduled

    def _sample_idle_delay(self) -> float:
        """按当前唤醒度与好奇心动态生成聊完后的自然回味时长（不固定死时间）。"""
        if self.idle_think_minutes is not None:
            return self.idle_think_minutes
        low, high = self.idle_think_range
        arousal, curiosity_count = self._read_drive_signals()
        # 兴奋度越高、心里惦记的好奇心越多，越快自然回味；平静无事时拉长
        drive = min(1.0, max(0.0, 0.55 * arousal + 0.15 * curiosity_count))
        center = high - drive * (high - low)
        jitter = (high - low) * 0.25
        sampled = self._rng.uniform(max(low, center - jitter), min(high, center + jitter))
        return round(sampled, 2)

    def _read_drive_signals(self) -> tuple[float, int]:
        """零 LLM 成本读取当前唤醒度与好奇心条数，驱动自然起念速率。"""
        arousal = 0.3
        curiosity_count = 0
        try:
            with Session(self.engine) as session:
                state = AmygdalaRepository(session).get_or_create_emotion_state()
                arousal = float(state.arousal)
                stream_store = self.mind_stream_store or _default_mind_stream_store(session)
                curiosity_count = len(stream_store.load().get("curiosities") or [])
        except Exception:
            pass
        return arousal, curiosity_count

    def process_one(self, event: IncomingEvent, now: datetime | None = None) -> dict[str, Any]:
        """串行处理单条已通过初筛的事件（同步方法，供 worker 与测试共用）。"""
        current_time = _utc_now(now or event.created_at)
        if event.source == "external" and event.kind in {"message", "event"}:
            self.set_active_target(event.channel, event.session_id)

        # 子 Agent（worker）回报事件挂靠到当前用户活跃会话，避免回复跑偏到 agent:claude:N 侧边栏
        is_worker_callback = event.channel == "agent"
        if is_worker_callback:
            target_ch, target_sid = self.last_active_target
            think_event = IncomingEvent(
                channel=target_ch,
                session_id=target_sid,
                content=event.content,
                sender=event.sender,
                kind=event.kind,
                source=event.source,
                priority=event.priority,
                tags=list(event.tags),
                metadata=dict(event.metadata),
                created_at=event.created_at,
            )
        else:
            think_event = event

        urgent = bool(event.metadata.get("urgent", False)) or is_worker_callback
        with Session(self.engine) as session:
            service = LivingAgentService(
                session,
                self.llm_factory(),
                external_tools=self.external_tools,
                persona_store=self.persona_store,
                mind_stream_store=self.mind_stream_store,
            )

            if event.kind == "archive_context":
                try:
                    return service.archive_session_overflow(
                        event.scoped_session_id,
                        keep_recent=self.history_limit,
                        min_overflow=1,
                        now=current_time,
                    )
                finally:
                    self._pending_archives.discard(event.scoped_session_id)

            think_now = now if now is not None else datetime.now().astimezone()
            activity_label = {
                "sleep_consolidate": "正在整理记忆…",
                "internal_think": "正在内省…",
                "spontaneous_think": "正在琢磨事情…",
            }.get(event.kind, "正在思考…")
            task_summary = self._describe_event_task(event, is_worker_callback=is_worker_callback)
            self._set_activity(
                "thinking",
                task=task_summary,
                detail=activity_label,
                channel=think_event.channel,
                session_id=think_event.session_id,
                steps=[],
            )
            try:
                if event.kind == "sleep_consolidate":
                    archived_res = service.archive_all_overflow(
                        keep_recent=self.history_limit,
                        min_overflow=1,
                        now=current_time,
                    )
                    think_res = service.think(
                        trigger_event=think_event,
                        now=think_now,
                        urgent=urgent,
                        quiet_hours=self.quiet_hours,
                        history_limit=self.history_limit,
                        on_outbox=self._broadcast_outbox,
                        on_step=self._on_think_step,
                    )
                    cons_res = service.consolidate_memories(now=current_time)
                    emotion = service.amygdala.get_or_create_emotion_state()
                    emotion.rest_reset(now=current_time)
                    service.amygdala.save_emotion_state(emotion, source="sleep")
                    self.dirty = False
                    self._broadcast_outbox(think_res.get("sent_outbox"))
                    self._schedule_delayed_bubbles(think_res.get("delayed_bubbles") or [])
                    return {**think_res, "archived": archived_res, "consolidated": cons_res}

                result = service.think(
                    trigger_event=think_event,
                    now=think_now,
                    urgent=urgent,
                    quiet_hours=self.quiet_hours,
                    min_cooldown_hours=self.proactive_cooldown_hours,
                    max_unanswered=self.max_unanswered,
                    history_limit=self.history_limit,
                    on_outbox=self._broadcast_outbox,
                    on_step=self._on_think_step,
                )
            finally:
                self._set_activity(
                    "idle",
                    detail="已完成",
                    channel=str(self._activity.get("channel") or ""),
                    session_id=str(self._activity.get("session_id") or ""),
                )
            if event.kind == "internal_think":
                archived_res = service.archive_all_overflow(
                    keep_recent=self.history_limit,
                    min_overflow=1,
                    now=current_time,
                )
                result["archived"] = archived_res
                self.dirty = False
            elif event.source == "external" and event.kind in {"message", "event"}:
                self.dirty = True
                self.last_active_at = current_time
                self.next_idle_delay_minutes = self._sample_idle_delay()
                self.wander_impulse = 0.0
                self.set_active_target(event.channel, event.session_id)
                if event.kind == "message":
                    total = service.messages.count_messages(event.scoped_session_id)
                    if total >= self.history_limit + self.archive_min_overflow:
                        self._schedule_archive(event.channel, event.session_id)
            next_mins = result.get("next_check_minutes")
            if isinstance(next_mins, (int, float)) and next_mins > 0:
                self.next_check_at = current_time + timedelta(minutes=float(next_mins))
            self._maybe_schedule_hungry_notice(result.get("metabolism"), event, current_time, service.mind_stream)
            self._broadcast_outbox(result.get("sent_outbox"))
            self._schedule_delayed_bubbles(result.get("delayed_bubbles") or [])
            return result

    def _maybe_schedule_hungry_notice(
        self,
        meta: Any,
        event: IncomingEvent,
        now: datetime,
        stream_store: MindStreamStore,
    ) -> None:
        """额度跌破阈值时不停机，主动入队一条「饿了」提醒通知用户（每档最多提醒一次，投喂后重置）。"""
        if not isinstance(meta, dict) or event.metadata.get("hungry_notify"):
            return
        status = str(meta.get("status") or "normal")
        notified = int(meta.get("hungry_notified_stage") or 0)
        target_stage = 2 if status == "starving" else (1 if status == "hungry" else 0)
        if target_stage <= notified:
            return
        stream_store.mark_hungry_notified(target_stage, now=now)
        pct = round(float(meta.get("energy_ratio") or 0.0) * 100)
        msg = (
            f"今天口粮几乎见底了（只剩 {pct}%，已用 {meta.get('used_tokens', 0):,} / {meta.get('total_budget', 0):,} tokens），"
            "自然地跟对方撒娇喊一声饿瘪了、求投喂加餐。"
            if target_stage == 2
            else f"今天口粮快不够了（还剩 {pct}%，已用 {meta.get('used_tokens', 0):,} / {meta.get('total_budget', 0):,} tokens），"
            "自然地跟对方说一声有点饿了，问问能不能给加点餐。"
        )
        target_ch, target_sid = self.last_active_target
        ev = IncomingEvent(
            channel=target_ch,
            session_id=target_sid,
            content=msg,
            kind="internal_think",
            source="system",
            priority=EventPriority.IDLE,
            metadata={"urgent": True, "hungry_notify": True},
            created_at=now,
        )
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._enqueue, ev)
                return
            except RuntimeError:
                pass
        self._enqueue(ev)

    async def run_serial(self, event: IncomingEvent, now: datetime | None = None) -> dict[str, Any]:
        """在意识流锁保护下执行单条事件，供同步 HTTP 入口复用。"""
        _, lock = self._ensure_loop_primitives()
        async with lock:
            return await asyncio.to_thread(self.process_one, event, now)

    def _schedule_retry(self, event: IncomingEvent, delay: float) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return

        def _fire() -> None:
            self._retry_handles.discard(handle)
            if not self._stop:
                self._enqueue(event)

        handle = loop.call_later(delay, _fire)
        self._retry_handles.add(handle)

    async def drain_one(self) -> dict[str, Any]:
        """从优先队列取出一条事件并在意识流锁保护下执行（支持持久化入站邮箱与退避重试）。"""
        queue, lock = self._ensure_loop_primitives()
        _, _, event = await queue.get()
        raw_inbox_id = event.metadata.get("_inbox_id")
        inbox_id = int(raw_inbox_id) if isinstance(raw_inbox_id, int) else None
        try:
            if inbox_id is not None:
                with Session(self.engine) as session:
                    InboxRepository(session).mark_processing(inbox_id)
            async with lock:
                result = await asyncio.to_thread(self.process_one, event)
            if inbox_id is not None:
                with Session(self.engine) as session:
                    InboxRepository(session).mark_done(inbox_id)
            return result
        except Exception as exc:
            err_msg = str(exc)[:300] or type(exc).__name__
            attempts = int(event.metadata.get("_attempts", 0))
            if inbox_id is not None and attempts < self.max_retries:
                with Session(self.engine) as session:
                    next_attempt = InboxRepository(session).mark_retry(inbox_id, err_msg)
                event.metadata["_attempts"] = next_attempt
                delay = self.retry_delays[min(attempts, len(self.retry_delays) - 1)]
                self._schedule_retry(event, delay)
            else:
                if inbox_id is not None:
                    with Session(self.engine) as session:
                        InboxRepository(session).mark_failed(inbox_id, err_msg)
                if event.kind == "message" and event.source == "external":
                    suffix = f"（已自动重试 {self.max_retries} 次，可重发）" if (inbox_id is not None and self.max_retries > 0) else ""
                    self._broadcast_payload(
                        {
                            "type": "mind_error",
                            "channel": event.channel,
                            "session_id": event.session_id,
                            "error": f"{err_msg}{suffix}",
                        },
                        is_status=True,
                    )
            raise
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
        self._loop = asyncio.get_running_loop()
        self._ensure_loop_primitives()
        self.recover_pending_inbox()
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
        for handle in list(self._retry_handles):
            handle.cancel()
        self._retry_handles.clear()
        for task in list(self._bubble_tasks):
            task.cancel()
        if self._bubble_tasks:
            await asyncio.gather(*list(self._bubble_tasks), return_exceptions=True)
        self._bubble_tasks.clear()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
