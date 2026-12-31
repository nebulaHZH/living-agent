"""核心闭环编排服务（杏仁核 ↔ 海马体 ↔ 短期对话 ↔ Outbox ↔ LLM）。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import logging
from pathlib import Path
import random
import re
from typing import Any

from sqlmodel import Session

from src.agent.llm import LLMClient, ToolSpec
from src.agent.persona import MindStreamStore, PersonaStore
from src.agent.vision import build_user_content, stored_content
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

logger = logging.getLogger(__name__)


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
        "energy": state.energy,
        "irritation": state.irritation,
        "focus": state.focus,
        "mood_hint": state.mood_hint(),
        "speech_directive": state.speech_directive(),
        "suggested_temperature": state.suggested_temperature(),
        "mood_baseline": dict(state.mood_baseline),
        "last_reason": state.last_reason,
        "updated_at": state.updated_at,
    }


def _split_bubbles(text: str, max_bubbles: int = 3) -> list[str]:
    """按空行拆分为 1~max_bubbles 条短消息气泡，超出上限的段落并入最后一条。"""
    chunks = [part.strip() for part in re.split(r"\n\s*\n+", text.strip()) if part.strip()]
    if not chunks:
        return []
    if len(chunks) <= max_bubbles:
        return chunks
    return [*chunks[: max_bubbles - 1], "\n".join(chunks[max_bubbles - 1 :])]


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
        rng: random.Random | None = None,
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
        self._rng = rng or random.Random()

    def _recall_and_apply(
        self,
        emotion: EmotionState,
        query: str,
        now: datetime,
        *,
        limit: int,
        include_minimal: bool,
        source: str = "recall",
    ) -> list[dict[str, Any]]:
        try:
            query_vec = self.llm.embed(query)
        except Exception:
            logger.warning("Embedding failed during recall; continuing without memory recall", exc_info=True)
            return []
        hits = self.hippocampus.search_memories(
            query_vec,
            now=now,
            limit=limit,
            include_minimal=include_minimal,
        )
        if not hits:
            return []

        deltas = _merge_deltas([mem.triggered_deltas(now) for mem, _ in hits])
        # 回忆只影响情绪，不扣除真实体力(energy)或覆盖当前专注(focus)
        deltas.pop("energy", None)
        deltas.pop("focus", None)
        if deltas:
            emotion.apply_deltas(deltas, now=now)
            self.amygdala.save_emotion_state(emotion, source=source)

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
                effective_cooldown = min_cooldown_hours * (2 ** max(0, unanswered - 1))
                if 0.0 <= elapsed_hours < effective_cooldown:
                    return False, "cooldown"

        return True, ""

    def _build_think_tools(
        self,
        emotion: EmotionState,
        now: datetime,
        *,
        send_message_handler: Callable[..., dict[str, Any]] | None = None,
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

        def _manage_notes(action: str, text: str = "", note_id: str = "", kind: str = "todo") -> dict[str, Any]:
            act = str(action or "").strip().lower()
            if act == "add":
                try:
                    note = self.mind_stream.add_note(text, kind=kind, author="agent", now=now)
                except ValueError as exc:
                    return {"error": str(exc)}
                return {"action": "add", "note": note}
            if act in {"done", "undone"}:
                was_done = any(n.get("id") == note_id and n.get("done") for n in self.mind_stream.load().get("notes", []))
                updated = self.mind_stream.toggle_note(note_id, done=(act == "done"), now=now)
                if not updated:
                    return {"error": "note_not_found"}
                res_payload: dict[str, Any] = {"action": act, "note": updated}
                if act == "done" and not was_done and updated.get("kind") != "routine":
                    self.mind_stream.feed_tokens(50_000, now=now)
                    res_payload["reward_tokens"] = 50_000
                return res_payload
            if act == "remove":
                ok = self.mind_stream.delete_note(note_id)
                return {"action": "remove", "deleted": ok}
            return {"error": f"unsupported_action: {act}"}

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
            ToolSpec(
                name="manage_notes",
                description="读写共享便利贴（todo 一次性待办 / routine 常驻日常习惯）：可 add 新增、done 勾选完成、remove 删除。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["add", "done", "undone", "remove"]},
                        "text": {"type": "string", "description": "action=add 时必填，简短明确的待办或日常习惯"},
                        "kind": {"type": "string", "enum": ["todo", "routine"], "default": "todo"},
                        "note_id": {"type": "string", "description": "action=done/undone/remove 时必填的便利贴 ID"},
                    },
                    "required": ["action"],
                },
                handler=_manage_notes,
            ),
        ]
        if send_message_handler is not None:
            builtins.append(
                ToolSpec(
                    name="send_message",
                    description=(
                        "立刻给对方发一条消息，且不会打断你手头继续干活。"
                        "适合先回一句（如“行，我现在就去弄”）后紧接着调工具把活干完，干完再发一条报结果。"
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "content": {"type": "string", "description": "要发给对方的自然口语消息正文"},
                            "target_channel": {"type": "string", "description": "可选，留空默认当前对话渠道"},
                            "target_session_id": {"type": "string", "description": "可选，留空默认当前会话"},
                        },
                        "required": ["content"],
                    },
                    handler=send_message_handler,
                )
            )
        all_tools = builtins + self.external_tools
        return all_tools, {t.name: t for t in all_tools}

    def think(
        self,
        *,
        trigger_event: IncomingEvent | None = None,
        now: datetime | None = None,
        max_steps: int = 12,
        quiet_hours: tuple[int, int] = (23, 8),
        min_cooldown_hours: float = 4.0,
        max_unanswered: int = 2,
        urgent: bool = False,
        history_limit: int = 12,
        on_outbox: Callable[[dict[str, Any]], None] | None = None,
        on_step: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """单一意识流思考循环：可整理海马体、调用外部工具并经两级门控发往 Outbox。"""
        current_time = _utc_now(now)
        display_now = now if (now is not None and now.tzinfo is not None) else datetime.now().astimezone()
        meta = self.mind_stream.get_metabolism(now=display_now)
        emotion = self.amygdala.get_or_create_emotion_state()
        emotion.decay_to_baseline(current_time)
        emotion.energy = float(meta["energy_ratio"])
        # 睡眠整理由 MindLoop 以 kind="sleep_consolidate" 事件触发，历史快照据此标记来源
        is_sleep = trigger_event is not None and trigger_event.kind == "sleep_consolidate"
        self.amygdala.save_emotion_state(emotion, source="sleep" if is_sleep else "decay")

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

        history = self.messages.list_recent(scoped_session, limit=history_limit)
        # 在读取 history 之后、任何外部网络调用（embed/LLM）之前立即落盘入站用户消息：
        # 既避免 prompt 中重复出现，也保证重试/异常/切换会话时绝不丢消息也不重复落库
        if (
            trigger_event is not None
            and trigger_event.kind == "message"
            and trigger_event.source == "external"
            and not trigger_event.metadata.get("_user_saved")
        ):
            user_stored = stored_content(trigger_event.content, trigger_event.attachments)
            already_last = bool(history and history[-1].role == "user" and history[-1].content == user_stored)
            if not already_last:
                self.messages.add_message(
                    session_id=scoped_session,
                    role="user",
                    content=user_stored,
                    now=current_time,
                )
            trigger_event.metadata["_user_saved"] = True

        recalled: list[dict[str, Any]] = []
        if query_text:
            recalled = self._recall_and_apply(
                emotion,
                query_text,
                current_time,
                limit=5,
                include_minimal=False,
                source="sleep" if is_sleep else "recall",
            )

        persona_text = self.persona_store.load()
        stream_state = self.mind_stream.load()
        elapsed_hint = self.mind_stream.format_elapsed_since_interaction(current_time)

        system_prompt = (
            f"{persona_text}\n\n"
            "---\n"
            "现在你是【脑（决策阶段）】，只负责调用工具、整理记忆、更新状态和规划说话意图，不直接写完整长台词。\n"
            "如果你答应了要立刻动手干某件活，可以先调 send_message 工具回对方一句，然后不中断继续调工具把活干完，干完再调 send_message 或在最后汇报；"
            "若本轮已通过 send_message 把话说完，最后 JSON 填 should_send: false 即可自然结束。\n"
            "当对话或操作中暴露出自身能力缺口、反复摩擦或体验痛点时，不要只口头安抚或认命说「做不到」："
            "先判断能否通过读源码、写沙箱工具或派子 Agent 改自己源码来根治，值得改的就顺手用 manage_notes(action=\"add\") 记成待办，或在回复里主动提出改造方案问对方要不要现在开干。\n"
            "严禁在输出里出现系统术语（watcher/沙箱/唤醒/跨轮）。按需调工具后，只输出严格 JSON：\n"
            "{\n"
            '  "thought": "此刻心里真实的念头（仅自己知道）",\n'
            '  "curiosities": ["此刻心里惦记的 1~3 个问题或点子（不更新可省略）"],\n'
            '  "emotion_deltas": {"valence": -0.3~0.3, "arousal": -0.3~0.3, "energy": -0.3~0.3, "irritation": -0.3~0.3, "focus": -0.3~0.3},\n'
            '  "reason": "情绪变化原因（可选）",\n'
            '  "should_send": true 或 false（不想开口或已通过 send_message 说完就填 false）,\n'
            '  "act": "reply | tease | ask | deflect | report | explain | silent | initiate",\n'
            '  "topic": "接哪句话茬，或想提什么要点",\n'
            '  "length": "one_liner | short | normal | rant",\n'
            '  "tone": "一句给嘴的行为指令（如：有点犯懒回一行 / 来劲了连发两句 / 认真把排查结果讲清楚）",\n'
            '  "facts": "仅当 act 为 report/explain 或刚查过工具结果时填准确要点（绝不漏关键数据），闲聊留空",\n'
            '  "memory_cue": "可选：一句模糊的熟悉感（如：好像之前提过类似的坑），没必要就 null",\n'
            '  "target_channel": "回复当前对话请留空",\n'
            '  "target_session_id": "回复当前对话请留空",\n'
            '  "next_check_minutes": null 或正数\n'
            "}"
        )
        mood_detail = f"（{emotion.last_reason}）" if emotion.last_reason else ""
        directive = emotion.speech_directive(local_hour=display_now.hour)
        pct_left = round(float(meta["energy_ratio"]) * 100)
        lines = [
            f"现在时间：{display_now.strftime('%Y-%m-%d %H:%M')}" + (f"（{elapsed_hint}）" if elapsed_hint else ""),
            f"当前状态倾向：{directive}{mood_detail}",
            f"今日口粮（Token 代谢）：剩余 {pct_left}%（已用 {meta['used_tokens']:,} / {meta['total_budget']:,}）",
        ]
        if stream_state["thoughts"]:
            lines.append("刚才心里闪过的念头：")
            for t_item in stream_state["thoughts"]:
                lines.append(f"- {t_item['text']}")
        all_notes = stream_state.get("notes", [])
        routines = [n for n in all_notes if n.get("kind") == "routine"]
        open_todos = [n for n in all_notes if n.get("kind") != "routine" and not n.get("done")]
        if routines:
            lines.append("常驻习惯/提醒（长期有效，不用勾掉，空闲时记得顺手照看）：")
            for n_item in routines:
                lines.append(f"- [{n_item['id']}] {n_item['text']}")
        if open_todos:
            lines.append("便利贴待办（空闲时可自主挑一件能做的去推进，有进展主动跟对方说，做完用 manage_notes 勾选完成）：")
            for n_item in open_todos:
                who = "对方贴的" if n_item.get("author") == "user" else "自己记的"
                lines.append(f"- [{n_item['id']}] {n_item['text']}（{who}）")
        if stream_state["curiosities"]:
            lines.append("心里一直惦记着的事：")
            for c_item in stream_state["curiosities"]:
                lines.append(f"- {c_item}")
        if recalled:
            lines.append("脑海里浮现的相关回忆：")
            for item in recalled:
                lines.append(f"- [#{item['id']}] {item['topic']}：{item['summary']}")
        if trigger_event is not None:
            review_ctx = trigger_event.metadata.get("review_context") if isinstance(trigger_event.metadata, dict) else None
            if isinstance(review_ctx, dict) and review_ctx.get("job_id"):
                jid = review_ctx.get("job_id")
                branch = str(review_ctx.get("branch_name") or "").strip()
                fname = str(review_ctx.get("file") or "").strip()
                branch_part = f"（分支 {branch}）" if branch else ""
                file_part = f"，当前正在看文件 {fname}" if fname else ""
                lines.append(
                    f"对方此刻正在侧边审阅代码 Diff：任务 #{jid}{branch_part}{file_part}。"
                    "如果对方有疑问请结合 inspect_worker_diff 解答；若提出修改意见，由你调用 continue_worker_job 通知子 Agent 在同分支继续改。"
                )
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
        # 只展开最近一条（本轮触发）用户消息的图片；历史消息里只有 [图片: 文件名] 占位
        if trigger_event is not None and trigger_event.kind == "message" and trigger_event.attachments:
            messages[-1]["content"] = build_user_content("\n".join(lines), trigger_event.attachments)

        tool_sent_outboxes: list[dict[str, Any]] = []

        def _tool_send_message(
            content: str,
            target_channel: str = "",
            target_session_id: str = "",
        ) -> dict[str, Any]:
            text = str(content or "").strip()
            if not text:
                return {"sent": False, "error": "empty_content"}
            t_ch, t_sid = _normalize_target(target_channel, target_session_id, channel, session_id)
            is_direct = (
                trigger_event is not None
                and trigger_event.kind == "message"
                and trigger_event.source == "external"
                and t_ch == trigger_event.channel
                and t_sid == trigger_event.session_id
            )
            if not is_direct and not urgent:
                quiet_now = now if (now is not None and now.tzinfo is not None) else datetime.now().astimezone()
                allowed, reason_code = self.can_send_proactive(
                    t_ch,
                    t_sid,
                    quiet_now,
                    quiet_hours=quiet_hours,
                    min_cooldown_hours=min_cooldown_hours,
                    max_unanswered=max_unanswered,
                )
                if not allowed:
                    return {"sent": False, "blocked_reason": reason_code}
            out = self.outbox.enqueue(
                channel=t_ch,
                session_id=t_sid,
                content=text,
                is_proactive=not is_direct,
                now=current_time,
            )
            self.messages.add_message(
                session_id=f"{t_ch}:{t_sid}",
                role="assistant",
                content=text,
                now=current_time,
            )
            item = _outbox_dict(out)
            tool_sent_outboxes.append(item)
            if on_outbox is not None:
                on_outbox(item)
            return {"sent": True, "outbox_id": out.id, "channel": t_ch, "session_id": t_sid}

        tools, tool_map = self._build_think_tools(
            emotion,
            current_time,
            send_message_handler=_tool_send_message,
        )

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

        think_kwargs: dict[str, Any] = {
            "tools": tools,
            "tool_dispatcher": _dispatch,
            "max_steps": max_steps,
            "temperature": emotion.suggested_temperature(),
        }
        if on_step is not None and isinstance(self.llm, object) and "on_step" in getattr(self.llm.think, "__code__", type("_", (), {"co_varnames": ()})()).co_varnames:
            think_kwargs["on_step"] = on_step
        decision = self.llm.think(messages, **think_kwargs)

        deltas = decision.get("emotion_deltas")
        if isinstance(deltas, dict) and deltas:
            clean_deltas = dict(deltas)
            # energy 由真实 Token 代谢决定，禁止 LLM 自行往下扣精力
            raw_energy_delta = clean_deltas.get("energy")
            if isinstance(raw_energy_delta, (int, float)) and raw_energy_delta < 0:
                clean_deltas.pop("energy", None)
            reason = decision.get("reason")
            emotion.apply_deltas(
                clean_deltas,
                now=current_time,
                reason=str(reason).strip() if reason is not None else None,
            )
            self.amygdala.save_emotion_state(emotion, source="sleep" if is_sleep else "decision")

        act = str(decision.get("act") or "reply").strip().lower()
        should_send = bool(decision.get("should_send", False)) and act != "silent"
        reply_message = str(decision.get("reply_message", "") or "").strip()
        target_channel, target_session_id = _normalize_target(
            decision.get("target_channel"),
            decision.get("target_session_id"),
            channel,
            session_id,
        )

        # 脑/嘴拆分：脑未直接提供 reply_message 时，由嘴（纯文本、无 JSON、无工具、无数值）生成口语台词
        speak_fn = getattr(self.llm, "speak", None)
        if should_send and not reply_message and callable(speak_fn):
            if on_step is not None:
                on_step({"kind": "speaking", "text": "正在组织回复…"})
            reply_message = self._speak_reply(
                speak_fn=speak_fn,
                persona_text=persona_text,
                history=history,
                trigger_event=trigger_event,
                decision=decision,
                act=act,
                temperature=emotion.suggested_temperature(),
            )

        bubbles = (
            [reply_message]
            if (reply_message and act in {"report", "explain"})
            else (_split_bubbles(reply_message, max_bubbles=3) if reply_message else [])
        )
        sent_outbox: dict[str, Any] | None = None
        delayed_bubbles: list[dict[str, Any]] = []
        blocked_reason = ""
        if should_send and bubbles:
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
                    content=bubbles[0],
                    is_proactive=not is_direct_reply,
                    now=current_time,
                )
                # 多条短气泡合并记为 1 条 assistant 历史，避免迅速占满短期窗口
                self.messages.add_message(
                    session_id=f"{target_channel}:{target_session_id}",
                    role="assistant",
                    content="\n".join(bubbles),
                    now=current_time,
                )
                sent_outbox = _outbox_dict(out)
                delayed_bubbles = [
                    {
                        "channel": target_channel,
                        "session_id": target_session_id,
                        "content": chunk,
                        "is_proactive": not is_direct_reply,
                    }
                    for chunk in bubbles[1:]
                ]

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

        pop_usage = getattr(self.llm, "pop_token_usage", None)
        used_tokens = int(pop_usage()) if callable(pop_usage) else 0
        meta = self.mind_stream.consume_tokens(used_tokens, now=display_now)
        if emotion.energy != float(meta["energy_ratio"]):
            emotion.energy = float(meta["energy_ratio"])
            self.amygdala.save_emotion_state(emotion, source="metabolism")

        return {
            "thought": thought_text,
            "curiosities": updated_stream["curiosities"],
            "emotion": _emotion_snapshot(emotion),
            "metabolism": meta,
            "recalled": recalled,
            "should_send": should_send,
            "act": act,
            "bubbles": bubbles,
            "sent_outbox": sent_outbox,
            "tool_sent_outboxes": tool_sent_outboxes,
            "delayed_bubbles": delayed_bubbles,
            "blocked_reason": blocked_reason,
            "next_check_minutes": next_check_minutes,
        }

    def _speak_reply(
        self,
        *,
        speak_fn: Any,
        persona_text: str,
        history: list[Any],
        trigger_event: IncomingEvent | None,
        decision: dict[str, Any],
        act: str,
        temperature: float,
    ) -> str:
        """嘴阶段：只吃 persona 语料、最近对话和脑意图，输出纯文本口语（可空行拆 1~3 条气泡）。"""
        is_work_mode = act in {"report", "explain"}
        length = str(decision.get("length") or ("normal" if is_work_mode else "short")).strip()
        topic = str(decision.get("topic") or "").strip()
        tone = str(decision.get("tone") or "").strip()
        facts = str(decision.get("facts") or "").strip()
        raw_cue = decision.get("memory_cue")
        memory_cue = str(raw_cue).strip() if isinstance(raw_cue, str) and raw_cue.strip() else ""

        mouth_system = (
            f"{persona_text}\n\n"
            "---\n"
            "直接输出你要发给对方的话（不要 JSON）。"
            "聊天框支持 Markdown 渲染（内容较长或含代码/要点时可直接用分段、列表、加粗、行内代码等）。"
            + ("" if is_work_mode else "想分两三条短消息连发时用空行隔开（最多 3 条）。")
        )
        intent_lines = [f"怎么回：act={act}，篇幅={length}"]
        if tone:
            intent_lines.append(f"状态感觉：{tone}")
        if topic:
            intent_lines.append(f"想接的点：{topic}")
        if facts:
            intent_lines.append(f"参考事实：{facts}")
        elif memory_cue and not is_work_mode and self._rng.random() < 0.4:
            # 闲聊时按 40% 概率带一点模糊熟悉感，避免每轮都刻意炫耀记性
            intent_lines.append(f"脑子里飘过的一点模糊熟悉感（不用硬提）：{memory_cue}")

        if trigger_event is not None and trigger_event.content.strip():
            intent_lines.append(f"对方/当下内容：{trigger_event.content.strip()}")

        mouth_messages: list[dict[str, Any]] = [
            {"role": "system", "content": mouth_system},
            *[{"role": m.role, "content": m.content} for m in history[-8:]],
            {"role": "user", "content": "\n".join(intent_lines)},
        ]
        return str(speak_fn(mouth_messages, temperature=temperature) or "").strip()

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
        display_now = now if (now is not None and now.tzinfo is not None) else datetime.now().astimezone()
        emotion = self.amygdala.get_or_create_emotion_state()
        emotion.decay_to_baseline(current_time)
        meta = self.mind_stream.get_metabolism(now=display_now)
        emotion.energy = float(meta["energy_ratio"])
        memories = self.hippocampus.list_memories()
        minimal_count = sum(1 for m in memories if m.is_minimal())
        stream = self.mind_stream.load()
        return {
            "emotion": _emotion_snapshot(emotion),
            "metabolism": meta,
            "memories": {
                "total": len(memories),
                "minimal": minimal_count,
                "items": [_memory_brief(m, current_time) for m in memories],
            },
            "mind_stream": {
                "thoughts": stream["thoughts"],
                "curiosities": stream["curiosities"],
                "notes": stream["notes"],
                "last_interaction_at": stream["last_interaction_at"],
                "elapsed_hint": self.mind_stream.format_elapsed_since_interaction(current_time),
            },
            "message_count": self.messages.count_messages(),
            "pending_outbox_count": self.outbox.count_pending(),
        }
