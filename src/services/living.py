"""核心闭环编排服务（杏仁核 ↔ 海马体 ↔ 短期对话 ↔ Outbox ↔ LLM）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlmodel import Session

from src.agent.llm import LLMClient, ToolSpec
from src.domain.amygdala import EmotionState, _clamp, _parse_iso, _utc_now
from src.domain.event import IncomingEvent
from src.domain.hippocampus import Memory
from src.domain.outbox import OutboxMessage
from src.storage.repositories import (
    AmygdalaRepository,
    HippocampusRepository,
    MessageRepository,
    OutboxRepository,
)


def _merge_deltas(items: list[dict[str, float]], cap: float = 0.5) -> dict[str, float]:
    """合并多条记忆的情绪冲击并对单维度限幅，避免叠加爆表。"""
    totals: dict[str, float] = {}
    for deltas in items:
        for key, value in deltas.items():
            totals[key] = totals.get(key, 0.0) + float(value)
    return {k: round(_clamp(v, -cap, cap), 4) for k, v in totals.items() if v != 0.0}


def _emotion_snapshot(state: EmotionState) -> dict[str, Any]:
    return {
        "valence": state.valence,
        "arousal": state.arousal,
        "mood_baseline": dict(state.mood_baseline),
        "last_reason": state.last_reason,
        "updated_at": state.updated_at,
    }


def _memory_brief(memory: Memory, now: datetime, similarity: float | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": memory.id,
        "topic": memory.topic,
        "summary": memory.summary,
        "tags": list(memory.tags),
        "retention": memory.effective_retention(now),
        "is_minimal": memory.is_minimal(),
        "recall_count": memory.recall_count,
        "emphasis_count": memory.emphasis_count,
    }
    if similarity is not None:
        data["similarity"] = similarity
    return data


def _outbox_dict(msg: OutboxMessage) -> dict[str, Any]:
    return {
        "id": msg.id,
        "channel": msg.channel,
        "session_id": msg.session_id,
        "content": msg.content,
        "is_proactive": msg.is_proactive,
        "delivered": msg.delivered,
        "created_at": msg.created_at,
    }


def _is_quiet_hour(dt: datetime, quiet_hours: tuple[int, int]) -> bool:
    start, end = quiet_hours
    if start == end:
        return False
    hour = dt.hour
    if start > end:
        return hour >= start or hour < end
    return start <= hour < end


class LivingAgentService:
    """串接杏仁核、海马体、短期对话与发件箱的闭环编排服务。"""

    def __init__(
        self,
        session: Session,
        llm: LLMClient,
        *,
        external_tools: list[ToolSpec] | None = None,
        allow_high_risk_tools: bool = True,
    ) -> None:
        self.amygdala = AmygdalaRepository(session)
        self.hippocampus = HippocampusRepository(session)
        self.messages = MessageRepository(session)
        self.outbox = OutboxRepository(session)
        self.llm = llm
        self.external_tools = list(external_tools or [])
        self.allow_high_risk_tools = allow_high_risk_tools

    def _recall_and_apply(
        self,
        emotion: EmotionState,
        query: str,
        now: datetime,
        *,
        limit: int,
        include_minimal: bool,
    ) -> list[dict[str, Any]]:
        query_vec = self.llm.embed(query)
        hits = self.hippocampus.search_memories(
            query_vec,
            now=now,
            limit=limit,
            include_minimal=include_minimal,
        )
        if not hits:
            return []

        deltas = _merge_deltas([mem.triggered_deltas(now) for mem, _ in hits])
        if deltas:
            emotion.apply_deltas(deltas, now=now)
            self.amygdala.save_emotion_state(emotion)

        results: list[dict[str, Any]] = []
        for mem, sim in hits:
            if mem.recall(now):
                self.hippocampus.save_memory(mem)
            results.append(_memory_brief(mem, now, similarity=sim))
        return results

    def can_send_proactive(
        self,
        channel: str,
        session_id: str,
        now: datetime,
        *,
        quiet_hours: tuple[int, int] = (23, 8),
        min_cooldown_hours: float = 4.0,
        max_unanswered: int = 2,
    ) -> tuple[bool, str]:
        """主动发声的本地零成本硬规则门控（勿扰 + 连续未回退避 + 冷却）。"""
        if _is_quiet_hour(now, quiet_hours):
            return False, "quiet_hours"

        scoped = f"{channel}:{session_id}"
        last_user = self.messages.latest_message(scoped, role="user")
        unanswered = self.outbox.count_proactive_since(
            channel,
            session_id,
            since_iso=last_user.created_at if last_user is not None else None,
        )
        if unanswered >= max_unanswered:
            return False, "unanswered_backoff"

        latest = self.outbox.latest_proactive(channel, session_id)
        if latest is not None:
            last_time = _parse_iso(latest.created_at)
            if last_time is not None:
                elapsed_hours = (now - last_time).total_seconds() / 3600.0
                if 0.0 <= elapsed_hours < min_cooldown_hours:
                    return False, "cooldown"

        return True, ""

    def _build_think_tools(
        self,
        emotion: EmotionState,
        now: datetime,
    ) -> tuple[list[ToolSpec], dict[str, ToolSpec]]:
        def _recall(query: str, limit: int = 5) -> list[dict[str, Any]]:
            return self._recall_and_apply(
                emotion,
                query,
                now,
                limit=max(1, min(int(limit), 10)),
                include_minimal=True,
            )

        def _save_memory(
            topic: str,
            summary: str,
            tags: list[str] | None = None,
            emotion_deltas: dict[str, float] | None = None,
            memory_id: int | None = None,
        ) -> dict[str, Any]:
            if memory_id is not None:
                target = self.hippocampus.get_memory(int(memory_id))
                if target is None:
                    return {"error": "memory_not_found"}
                if topic.strip():
                    target.topic = topic.strip()
                if summary.strip():
                    target.summary = summary.strip()
                if tags is not None:
                    target.tags = [str(t).strip() for t in tags if str(t).strip()]
                if emotion_deltas is not None:
                    target.emotion_deltas = dict(emotion_deltas)
                target.embedding = self.llm.embed(target.embedding_text())
                self.hippocampus.save_memory(target)
                return {"action": "update", "memory_id": target.id}
            mem = Memory(
                topic=topic.strip(),
                summary=summary.strip(),
                tags=[str(t).strip() for t in (tags or []) if str(t).strip()],
                emotion_deltas=dict(emotion_deltas or {}),
                last_recalled_at=now.isoformat(),
                created_at=now.isoformat(),
            )
            mem.embedding = self.llm.embed(mem.embedding_text())
            saved = self.hippocampus.add_memory(mem)
            return {"action": "create", "memory_id": saved.id}

        def _emphasize(memory_id: int) -> dict[str, Any]:
            target = self.hippocampus.get_memory(int(memory_id))
            if target is None:
                return {"error": "memory_not_found"}
            target.emphasize(now)
            self.hippocampus.save_memory(target)
            return {"action": "emphasize", "memory_id": target.id}

        builtins = [
            ToolSpec(
                name="recall_memories",
                description="主动按语义线索翻查全局海马体记忆（含跨渠道记忆与残影）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "default": 5},
                    },
                    "required": ["query"],
                },
                handler=_recall,
            ),
            ToolSpec(
                name="save_memory",
                description="创建或更新一条海马体总结文档（绝对日期，仅存提炼结论）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "topic": {"type": "string"},
                        "summary": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "emotion_deltas": {"type": "object"},
                        "memory_id": {"type": "integer"},
                    },
                    "required": ["topic", "summary"],
                },
                handler=_save_memory,
            ),
            ToolSpec(
                name="emphasize_memory",
                description="强调某条重要记忆，拉长半衰期并豁免缩短。",
                parameters={
                    "type": "object",
                    "properties": {"memory_id": {"type": "integer"}},
                    "required": ["memory_id"],
                },
                handler=_emphasize,
            ),
        ]
        all_tools = builtins + self.external_tools
        return all_tools, {t.name: t for t in all_tools}

    def think(
        self,
        *,
        trigger_event: IncomingEvent | None = None,
        now: datetime | None = None,
        max_steps: int = 5,
        quiet_hours: tuple[int, int] = (23, 8),
        min_cooldown_hours: float = 4.0,
        max_unanswered: int = 2,
        urgent: bool = False,
        history_limit: int = 12,
    ) -> dict[str, Any]:
        """单一意识流思考循环：可整理海马体、调用外部工具并经两级门控发往 Outbox。"""
        current_time = _utc_now(now)
        emotion = self.amygdala.get_or_create_emotion_state()
        emotion.decay_to_baseline(current_time)
        self.amygdala.save_emotion_state(emotion)

        if trigger_event is not None:
            channel = trigger_event.channel
            session_id = trigger_event.session_id
            scoped_session = trigger_event.scoped_session_id
            query_text = trigger_event.content.strip()
        else:
            channel = "web"
            session_id = "default"
            scoped_session = f"{channel}:{session_id}"
            query_text = ""

        recalled: list[dict[str, Any]] = []
        if query_text:
            recalled = self._recall_and_apply(
                emotion,
                query_text,
                current_time,
                limit=5,
                include_minimal=False,
            )

        history = self.messages.list_recent(scoped_session, limit=history_limit)
        system_prompt = (
            "你是常驻生命体的单一意识流，具备持续情绪、全局海马体记忆与工具能力。\n"
            "请先按需调用工具（整理记忆或执行外部动作），最后只输出严格 JSON：\n"
            "{\n"
            '  "thought": "内部思考（仅记日志，不会自动写入记忆）",\n'
            '  "emotion_deltas": {"valence": -0.3~0.3, "arousal": -0.3~0.3},\n'
            '  "reason": "情绪变化原因（可选）",\n'
            '  "should_send": true 或 false,\n'
            '  "target_channel": "目标渠道（留空默认原渠道）",\n'
            '  "target_session_id": "目标会话（留空默认原会话）",\n'
            '  "reply_message": "要发送的消息正文",\n'
            '  "next_check_minutes": null 或正数（前瞻唤醒间隔）\n'
            "}\n"
            "判断对方刚道别/在忙/无需回应时，设 should_send=false。"
        )
        lines = [
            f"时间：{current_time.isoformat()}",
            f"当前情绪：{emotion.mood_hint()}（valence={emotion.valence}, arousal={emotion.arousal}, reason={emotion.last_reason}）",
            f"当前渠道会话：{channel}:{session_id}",
        ]
        if recalled:
            lines.append("关联海马体记忆：")
            for item in recalled:
                lines.append(f"- [#{item['id']}] {item['topic']}：{item['summary']}")
        if trigger_event is not None:
            sender_info = f"（发送者：{trigger_event.sender}）" if trigger_event.sender else ""
            lines.append(f"触发事件[{trigger_event.kind}]{sender_info}：{trigger_event.content}")
        else:
            lines.append("触发事件[internal_think]：空闲内省与信息整理。")

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            *[{"role": m.role, "content": m.content} for m in history],
            {"role": "user", "content": "\n".join(lines)},
        ]

        tools, tool_map = self._build_think_tools(emotion, current_time)

        def _dispatch(name: str, args: dict[str, Any]) -> Any:
            spec = tool_map.get(name)
            if spec is None:
                return {"error": f"unknown_tool: {name}"}
            if spec.high_risk and not self.allow_high_risk_tools:
                return {"error": "blocked_high_risk_tool"}
            try:
                return spec.handler(**args)
            except Exception as exc:
                return {"error": str(exc)}

        decision = self.llm.think(
            messages,
            tools=tools,
            tool_dispatcher=_dispatch,
            max_steps=max_steps,
            temperature=emotion.suggested_temperature(),
        )

        # 在读取 history 之后再落盘入站用户消息，避免 prompt 中重复出现同一条消息
        if trigger_event is not None and trigger_event.kind == "message" and trigger_event.source == "external":
            self.messages.add_message(
                session_id=scoped_session,
                role="user",
                content=trigger_event.content,
                now=current_time,
            )

        deltas = decision.get("emotion_deltas")
        if isinstance(deltas, dict) and deltas:
            reason = decision.get("reason")
            emotion.apply_deltas(
                deltas,
                now=current_time,
                reason=str(reason).strip() if reason is not None else None,
            )
            self.amygdala.save_emotion_state(emotion)

        should_send = bool(decision.get("should_send", False))
        reply_message = str(decision.get("reply_message", "") or "").strip()
        target_channel = str(decision.get("target_channel") or channel).strip() or channel
        target_session_id = str(decision.get("target_session_id") or session_id).strip() or session_id

        sent_outbox: dict[str, Any] | None = None
        blocked_reason = ""
        if should_send and reply_message:
            is_direct_reply = (
                trigger_event is not None
                and trigger_event.kind == "message"
                and trigger_event.source == "external"
                and target_channel == trigger_event.channel
                and target_session_id == trigger_event.session_id
            )
            allowed = True
            if not is_direct_reply and not urgent:
                allowed, blocked_reason = self.can_send_proactive(
                    target_channel,
                    target_session_id,
                    current_time,
                    quiet_hours=quiet_hours,
                    min_cooldown_hours=min_cooldown_hours,
                    max_unanswered=max_unanswered,
                )
            if allowed:
                out = self.outbox.enqueue(
                    channel=target_channel,
                    session_id=target_session_id,
                    content=reply_message,
                    is_proactive=not is_direct_reply,
                    now=current_time,
                )
                self.messages.add_message(
                    session_id=f"{target_channel}:{target_session_id}",
                    role="assistant",
                    content=reply_message,
                    now=current_time,
                )
                sent_outbox = _outbox_dict(out)

        raw_next = decision.get("next_check_minutes")
        next_check_minutes = float(raw_next) if isinstance(raw_next, (int, float)) and raw_next > 0 else None

        return {
            "thought": str(decision.get("thought", "") or ""),
            "emotion": _emotion_snapshot(emotion),
            "recalled": recalled,
            "should_send": should_send,
            "sent_outbox": sent_outbox,
            "blocked_reason": blocked_reason,
            "next_check_minutes": next_check_minutes,
        }

    def consolidate_memories(
        self,
        now: datetime | None = None,
        *,
        retention_threshold: float = 0.4,
        min_chars: int = 20,
    ) -> dict[str, Any]:
        """扫描低留存且未豁免记忆，执行一轮渐进缩短并刷新向量。"""
        current_time = _utc_now(now)
        compressed: list[dict[str, Any]] = []
        for mem in self.hippocampus.list_memories():
            if not mem.needs_compression(
                current_time,
                retention_threshold=retention_threshold,
                min_chars=min_chars,
            ):
                continue
            target_max_chars = max(min_chars, len(mem.summary.strip()) // 2)
            shorter = self.llm.compress(mem.topic, mem.summary, target_max_chars)
            if not mem.apply_compression(shorter, now=current_time):
                continue
            mem.embedding = self.llm.embed(mem.embedding_text())
            self.hippocampus.save_memory(mem)
            compressed.append(
                {
                    "id": mem.id,
                    "topic": mem.topic,
                    "summary": mem.summary,
                    "is_minimal": mem.is_minimal(min_chars),
                }
            )
        return {"compressed_count": len(compressed), "compressed": compressed}

    def get_status(self, now: datetime | None = None) -> dict[str, Any]:
        """返回杏仁核当前状态、海马体概览、消息总数与待发 Outbox 数量。"""
        current_time = _utc_now(now)
        emotion = self.amygdala.get_or_create_emotion_state()
        emotion.decay_to_baseline(current_time)
        memories = self.hippocampus.list_memories()
        minimal_count = sum(1 for m in memories if m.is_minimal())
        return {
            "emotion": _emotion_snapshot(emotion),
            "memories": {
                "total": len(memories),
                "minimal": minimal_count,
                "items": [_memory_brief(m, current_time) for m in memories],
            },
            "message_count": self.messages.count_messages(),
            "pending_outbox_count": self.outbox.count_pending(),
        }
