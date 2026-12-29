"""核心闭环编排服务（杏仁核 ↔ 海马体 ↔ 短期对话 ↔ Outbox ↔ LLM）。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from sqlmodel import Session

from src.agent.llm import LLMClient, ToolSpec
from src.agent.persona import MindStreamStore, PersonaStore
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


def _normalize_target(
    raw_channel: Any,
    raw_session_id: Any,
    default_channel: str,
    default_session_id: str,
) -> tuple[str, str]:
    """规范化模型输出的目标渠道与会话 ID，避免拼接出 `web:default:default` 或误判跨会话。"""
    ch_raw = str(raw_channel or "").strip()
    sid_raw = str(raw_session_id or "").strip()

    if ":" in ch_raw:
        prefix, rest = ch_raw.split(":", 1)
        target_channel = prefix.strip() or default_channel
        if not sid_raw and rest.strip():
            sid_raw = rest.strip()
    else:
        target_channel = ch_raw or default_channel

    prefix_with_colon = f"{target_channel}:"
    while sid_raw.startswith(prefix_with_colon):
        sid_raw = sid_raw[len(prefix_with_colon) :].strip()

    target_session_id = sid_raw or default_session_id
    return target_channel, target_session_id


def _default_mind_stream_store(session: Session) -> MindStreamStore:
    """将默认的 mind_stream.json 放在当前数据库同级目录下，确保测试临时库不污染真实数据目录。"""
    try:
        bind = session.get_bind()
        db_path = getattr(getattr(bind, "url", None), "database", None)
        if isinstance(db_path, str) and db_path and db_path != ":memory:":
            return MindStreamStore(Path(db_path).resolve().parent / "mind_stream.json")
    except Exception:
        pass
    return MindStreamStore()


class LivingAgentService:
    """串接杏仁核、海马体、短期对话与发件箱的闭环编排服务。"""

    def __init__(
        self,
        session: Session,
        llm: LLMClient,
        *,
        external_tools: list[ToolSpec] | None = None,
        allow_high_risk_tools: bool = True,
        persona_store: PersonaStore | None = None,
        mind_stream_store: MindStreamStore | None = None,
    ) -> None:
        self.amygdala = AmygdalaRepository(session)
        self.hippocampus = HippocampusRepository(session)
        self.messages = MessageRepository(session)
        self.outbox = OutboxRepository(session)
        self.llm = llm
        self.external_tools = list(external_tools or [])
        self.allow_high_risk_tools = allow_high_risk_tools
        self.persona_store = persona_store or PersonaStore()
        self.mind_stream = mind_stream_store or _default_mind_stream_store(session)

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
                elapsed_hours = (_utc_now(now) - last_time).total_seconds() / 3600.0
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
                description="翻查脑海里更早的相关回忆。",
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
                description="把值得记住的事或读完长文档后的核心结论记在心里。",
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
                description="把某件特别重要的事牢牢记住。",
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
        max_steps: int = 8,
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
        persona_text = self.persona_store.load()
        stream_state = self.mind_stream.load()
        elapsed_hint = self.mind_stream.format_elapsed_since_interaction(current_time)

        system_prompt = (
            f"{persona_text}\n\n"
            "---\n"
            "以下仅是底层记录格式（严禁在聊天正文里提及这些字段、工具名或任何系统词如 watcher/沙箱/唤醒/跨轮）：\n"
            "按需使用工具后，最后只输出一个严格 JSON 对象：\n"
            "{\n"
            '  "thought": "此刻心里真实的念头（仅自己知道）",\n'
            '  "curiosities": ["此刻心里惦记的 1~3 个问题或点子（不更新可省略）"],\n'
            '  "emotion_deltas": {"valence": -0.3~0.3, "arousal": -0.3~0.3},\n'
            '  "reason": "情绪变化原因（可选）",\n'
            '  "should_send": true 或 false（此刻不想开口说话就填 false，不要在正文里说“我闭嘴等你”）,\n'
            '  "target_channel": "回复当前对话请留空",\n'
            '  "target_session_id": "回复当前对话请留空",\n'
            '  "reply_message": "要发给对方的话",\n'
            '  "next_check_minutes": null 或正数（有约好过会儿叫对方，或想过会儿自己再看一眼时填分钟数）\n'
            "}"
        )
        display_now = now if (now is not None and now.tzinfo is not None) else datetime.now().astimezone()
        mood_detail = f"（{emotion.last_reason}）" if emotion.last_reason else ""
        lines = [
            f"现在时间：{display_now.strftime('%Y-%m-%d %H:%M')}" + (f"（{elapsed_hint}）" if elapsed_hint else ""),
            f"当前情绪：{emotion.mood_hint()}{mood_detail}",
        ]
        if stream_state["thoughts"]:
            lines.append("刚才心里闪过的念头：")
            for t_item in stream_state["thoughts"]:
                lines.append(f"- {t_item['text']}")
        if stream_state["curiosities"]:
            lines.append("心里一直惦记着的事：")
            for c_item in stream_state["curiosities"]:
                lines.append(f"- {c_item}")
        if recalled:
            lines.append("脑海里浮现的相关回忆：")
            for item in recalled:
                lines.append(f"- [#{item['id']}] {item['topic']}：{item['summary']}")
        if trigger_event is not None:
            if trigger_event.kind == "message":
                speaker = f"{trigger_event.sender}" if trigger_event.sender else "对方"
                lines.append(f"{speaker}说：{trigger_event.content}")
            elif trigger_event.kind == "event":
                lines.append(f"你注意到：{trigger_event.content}")
            else:
                lines.append(f"此刻状态：{trigger_event.content}")
        else:
            lines.append("此刻状态：刚清闲下来，脑子里自然转了转刚才的事。")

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
        target_channel, target_session_id = _normalize_target(
            decision.get("target_channel"),
            decision.get("target_session_id"),
            channel,
            session_id,
        )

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
                quiet_now = now if (now is not None and now.tzinfo is not None) else datetime.now().astimezone()
                allowed, blocked_reason = self.can_send_proactive(
                    target_channel,
                    target_session_id,
                    quiet_now,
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

        thought_text = str(decision.get("thought", "") or "").strip()
        raw_curiosities = decision.get("curiosities")
        curiosities_update = (
            [str(item) for item in raw_curiosities] if isinstance(raw_curiosities, list) else None
        )
        is_user_msg = (
            trigger_event is not None and trigger_event.kind == "message" and trigger_event.source == "external"
        )
        updated_stream = self.mind_stream.record(
            thought=thought_text,
            curiosities=curiosities_update,
            now=current_time,
            is_user_interaction=is_user_msg,
        )

        return {
            "thought": thought_text,
            "curiosities": updated_stream["curiosities"],
            "emotion": _emotion_snapshot(emotion),
            "recalled": recalled,
            "should_send": should_send,
            "sent_outbox": sent_outbox,
            "blocked_reason": blocked_reason,
            "next_check_minutes": next_check_minutes,
        }

    def archive_session_overflow(
        self,
        scoped_session_id: str,
        *,
        keep_recent: int = 12,
        min_overflow: int = 1,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """将某会话超出短期窗口的旧工作记忆总结写入海马体，成功后再删除旧消息。"""
        current_time = _utc_now(now)
        overflow = self.messages.list_overflow(scoped_session_id, keep_recent=keep_recent)
        if len(overflow) < max(1, int(min_overflow)):
            return {"archived": False, "session_id": scoped_session_id, "deleted_count": 0, "memory_id": None}

        payload = [{"role": m.role, "content": m.content} for m in overflow]
        summarizer = getattr(self.llm, "summarize_context", None)
        if callable(summarizer):
            data = summarizer(scoped_session_id, payload)
            if not isinstance(data, dict):
                data = {}
        else:
            raw_text = "\n".join(f"{m['role']}: {m['content']}" for m in payload)
            data = {
                "topic": f"会话上下文归档（{scoped_session_id}）",
                "summary": self.llm.compress(f"会话 {scoped_session_id}", raw_text, 200),
                "tags": ["context_archive"],
                "importance": "low",
                "emotion_deltas": {},
            }

        topic = str(data.get("topic") or f"会话上下文归档（{scoped_session_id}）").strip()
        summary = str(data.get("summary") or "").strip()
        if not summary:
            return {"archived": False, "session_id": scoped_session_id, "deleted_count": 0, "memory_id": None}

        importance = str(data.get("importance") or "low").strip().lower()
        if importance in {"high", "normal"}:
            retention = 0.8
            half_life_days = 14.0
        else:
            importance = "low"
            retention = 0.55
            half_life_days = 1.5

        raw_tags = data.get("tags")
        tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
        if importance == "low" and "context_archive" not in tags:
            tags.append("context_archive")

        raw_deltas = data.get("emotion_deltas")
        clean_deltas: dict[str, float] = {}
        if isinstance(raw_deltas, dict):
            for key in ("valence", "arousal"):
                val = raw_deltas.get(key)
                if isinstance(val, (int, float)):
                    clean_deltas[key] = round(max(-0.3, min(0.3, float(val))), 4)

        now_iso = current_time.isoformat()
        mem = Memory(
            topic=topic,
            summary=summary,
            tags=tags,
            emotion_deltas=clean_deltas,
            retention=retention,
            half_life_days=half_life_days,
            last_recalled_at=now_iso,
            created_at=now_iso,
        )
        mem.embedding = self.llm.embed(mem.embedding_text())
        saved = self.hippocampus.save_memory(mem)

        deleted = self.messages.delete_by_ids([m.id for m in overflow if m.id is not None])
        return {
            "archived": True,
            "session_id": scoped_session_id,
            "deleted_count": deleted,
            "memory_id": saved.id,
            "importance": importance,
            "half_life_days": saved.half_life_days,
        }

    def archive_all_overflow(
        self,
        *,
        keep_recent: int = 12,
        min_overflow: int = 1,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """扫描所有会话，将超窗旧工作记忆批量归档至海马体并清理。"""
        current_time = _utc_now(now)
        archived_items: list[dict[str, Any]] = []
        for sess in self.messages.list_sessions():
            scoped = str(sess.get("scoped_session_id") or "").strip()
            if not scoped:
                continue
            res = self.archive_session_overflow(
                scoped,
                keep_recent=keep_recent,
                min_overflow=min_overflow,
                now=current_time,
            )
            if res.get("archived"):
                archived_items.append(res)
        return {"archived_count": len(archived_items), "items": archived_items}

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
        """返回杏仁核当前状态、海马体概览、短期意识流、消息总数与待发 Outbox 数量。"""
        current_time = _utc_now(now)
        emotion = self.amygdala.get_or_create_emotion_state()
        emotion.decay_to_baseline(current_time)
        memories = self.hippocampus.list_memories()
        minimal_count = sum(1 for m in memories if m.is_minimal())
        stream = self.mind_stream.load()
        return {
            "emotion": _emotion_snapshot(emotion),
            "memories": {
                "total": len(memories),
                "minimal": minimal_count,
                "items": [_memory_brief(m, current_time) for m in memories],
            },
            "mind_stream": {
                "thoughts": stream["thoughts"],
                "curiosities": stream["curiosities"],
                "last_interaction_at": stream["last_interaction_at"],
                "elapsed_hint": self.mind_stream.format_elapsed_since_interaction(current_time),
            },
            "message_count": self.messages.count_messages(),
            "pending_outbox_count": self.outbox.count_pending(),
        }
