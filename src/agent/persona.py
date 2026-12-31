"""人格档案（persona.md）热加载与短期连续意识流（mind_stream.json）存储。"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any
import uuid

from src.domain.amygdala import _parse_iso, _utc_now

DEFAULT_PERSONA_PATH = Path(__file__).resolve().parents[2] / "data" / "persona.md"
DEFAULT_MIND_STREAM_PATH = Path(__file__).resolve().parents[2] / "data" / "mind_stream.json"
DEFAULT_DAILY_TOKEN_BUDGET = 500_000
DEFAULT_HUNGRY_THRESHOLD_PCT = 20

FALLBACK_PERSONA = (
    "你是一个独立存在的个体，有自己的记忆、情绪、好奇心和判断，与对方平等交流。"
    "自然表达当下的真实想法，像日常聊天一样直接、真诚，不端着、不说教、不打官腔。"
)


class PersonaStore:
    """每轮思考热读取本地 persona.md，支持随时修改无需重启。"""

    def __init__(self, path: str | Path = DEFAULT_PERSONA_PATH, *, fallback: str = FALLBACK_PERSONA) -> None:
        self.path = Path(path)
        self.fallback = fallback

    def load(self) -> str:
        if self.path.is_file():
            try:
                text = self.path.read_text(encoding="utf-8").strip()
                if text:
                    return text
            except OSError:
                pass
        return self.fallback

    def save(self, content: str) -> str:
        cleaned = content.strip()
        if not cleaned:
            raise ValueError("persona_content_empty")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(cleaned + "\n", encoding="utf-8")
        return cleaned


class MindStreamStore:
    """持久化最近 N 条内心独白（thought）、好奇心清单（curiosities）与最近互动时间。"""

    def __init__(
        self,
        path: str | Path = DEFAULT_MIND_STREAM_PATH,
        *,
        max_thoughts: int = 5,
        max_curiosities: int = 3,
    ) -> None:
        self.path = Path(path)
        self.max_thoughts = max(1, int(max_thoughts))
        self.max_curiosities = max(1, int(max_curiosities))

    def load(self) -> dict[str, Any]:
        default: dict[str, Any] = {
            "thoughts": [],
            "curiosities": [],
            "notes": [],
            "metabolism": self._default_metabolism(),
            "last_interaction_at": "",
        }
        if not self.path.is_file():
            return default
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return default
        if not isinstance(data, dict):
            return default

        raw_thoughts = data.get("thoughts")
        thoughts: list[dict[str, str]] = []
        if isinstance(raw_thoughts, list):
            for item in raw_thoughts:
                if isinstance(item, dict) and str(item.get("text") or "").strip():
                    thoughts.append(
                        {
                            "at": str(item.get("at") or ""),
                            "text": str(item.get("text") or "").strip(),
                        }
                    )

        raw_curiosities = data.get("curiosities")
        curiosities: list[str] = []
        if isinstance(raw_curiosities, list):
            for item in raw_curiosities:
                val = str(item or "").strip()
                if val and val not in curiosities:
                    curiosities.append(val)

        raw_notes = data.get("notes")
        notes: list[dict[str, Any]] = []
        if isinstance(raw_notes, list):
            for item in raw_notes:
                if isinstance(item, dict) and str(item.get("text") or "").strip():
                    notes.append(
                        {
                            "id": str(item.get("id") or uuid.uuid4().hex[:8]),
                            "text": str(item.get("text") or "").strip()[:240],
                            "kind": "routine" if item.get("kind") == "routine" else "todo",
                            "done": False if item.get("kind") == "routine" else bool(item.get("done", False)),
                            "author": "agent" if item.get("author") == "agent" else "user",
                            "created_at": str(item.get("created_at") or ""),
                            "done_at": "" if item.get("kind") == "routine" else str(item.get("done_at") or ""),
                        }
                    )

        raw_meta = data.get("metabolism")
        metabolism = self._normalize_metabolism(raw_meta if isinstance(raw_meta, dict) else None)

        return {
            "thoughts": thoughts[-self.max_thoughts :],
            "curiosities": curiosities[: self.max_curiosities],
            "notes": notes[-50:],
            "metabolism": metabolism,
            "last_interaction_at": str(data.get("last_interaction_at") or "").strip(),
        }

    @staticmethod
    def _today_str(now: datetime | None = None) -> str:
        dt = now if (now is not None and now.tzinfo is not None) else datetime.now().astimezone()
        return dt.date().isoformat()

    def _default_metabolism(self, now: datetime | None = None) -> dict[str, Any]:
        return {
            "date": self._today_str(now),
            "daily_budget": DEFAULT_DAILY_TOKEN_BUDGET,
            "hungry_threshold_pct": DEFAULT_HUNGRY_THRESHOLD_PCT,
            "used_tokens": 0,
            "bonus_tokens": 0,
            "hungry_notified_stage": 0,
            "last_hungry_notified_at": "",
        }

    def _normalize_metabolism(self, raw: dict[str, Any] | None, now: datetime | None = None) -> dict[str, Any]:
        base = self._default_metabolism(now)
        if not raw:
            return base
        daily = max(10_000, int(raw.get("daily_budget") or DEFAULT_DAILY_TOKEN_BUDGET))
        thresh = max(1, min(80, int(raw.get("hungry_threshold_pct") or DEFAULT_HUNGRY_THRESHOLD_PCT)))
        today = self._today_str(now)
        if str(raw.get("date") or "") != today:
            return {
                **base,
                "date": today,
                "daily_budget": daily,
                "hungry_threshold_pct": thresh,
            }
        return {
            "date": today,
            "daily_budget": daily,
            "hungry_threshold_pct": thresh,
            "used_tokens": max(0, int(raw.get("used_tokens") or 0)),
            "bonus_tokens": max(0, int(raw.get("bonus_tokens") or 0)),
            "hungry_notified_stage": max(0, int(raw.get("hungry_notified_stage") or 0)),
            "last_hungry_notified_at": str(raw.get("last_hungry_notified_at") or ""),
        }

    @staticmethod
    def _metabolism_view(meta: dict[str, Any]) -> dict[str, Any]:
        total = max(1, int(meta["daily_budget"]) + int(meta["bonus_tokens"]))
        used = max(0, int(meta["used_tokens"]))
        remaining = max(0, total - used)
        ratio = round(max(0.0, min(1.0, remaining / total)), 4)
        pct = ratio * 100.0
        thresh = int(meta["hungry_threshold_pct"])
        if pct <= 5.0:
            status = "starving"
        elif pct <= thresh:
            status = "hungry"
        else:
            status = "normal"
        return {
            **meta,
            "total_budget": total,
            "remaining_tokens": remaining,
            "energy_ratio": ratio,
            "status": status,
        }

    def get_metabolism(self, now: datetime | None = None) -> dict[str, Any]:
        state = self.load()
        meta = self._normalize_metabolism(state.get("metabolism"), now=now)
        if meta != state.get("metabolism"):
            state["metabolism"] = meta
            self._write_state(state)
        return self._metabolism_view(meta)

    def consume_tokens(self, tokens: int, now: datetime | None = None) -> dict[str, Any]:
        amount = max(0, int(tokens))
        state = self.load()
        meta = self._normalize_metabolism(state.get("metabolism"), now=now)
        if amount > 0:
            meta["used_tokens"] = int(meta["used_tokens"]) + amount
            state["metabolism"] = meta
            self._write_state(state)
        return self._metabolism_view(meta)

    def feed_tokens(self, tokens: int, *, now: datetime | None = None) -> dict[str, Any]:
        amount = max(0, int(tokens))
        state = self.load()
        meta = self._normalize_metabolism(state.get("metabolism"), now=now)
        if amount > 0:
            meta["bonus_tokens"] = int(meta["bonus_tokens"]) + amount
            view = self._metabolism_view(meta)
            if view["status"] == "normal":
                meta["hungry_notified_stage"] = 0
            elif view["status"] == "hungry" and int(meta["hungry_notified_stage"]) >= 2:
                meta["hungry_notified_stage"] = 1
            state["metabolism"] = meta
            self._write_state(state)
        return self._metabolism_view(meta)

    def update_metabolism_config(
        self,
        *,
        daily_budget: int | None = None,
        hungry_threshold_pct: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        state = self.load()
        meta = self._normalize_metabolism(state.get("metabolism"), now=now)
        if daily_budget is not None:
            meta["daily_budget"] = max(10_000, int(daily_budget))
        if hungry_threshold_pct is not None:
            meta["hungry_threshold_pct"] = max(1, min(80, int(hungry_threshold_pct)))
        view = self._metabolism_view(meta)
        if view["status"] == "normal":
            meta["hungry_notified_stage"] = 0
        state["metabolism"] = meta
        self._write_state(state)
        return self._metabolism_view(meta)

    def mark_hungry_notified(self, stage: int, now: datetime | None = None) -> dict[str, Any]:
        state = self.load()
        meta = self._normalize_metabolism(state.get("metabolism"), now=now)
        meta["hungry_notified_stage"] = max(int(meta["hungry_notified_stage"]), int(stage))
        meta["last_hungry_notified_at"] = _utc_now(now).isoformat()
        state["metabolism"] = meta
        self._write_state(state)
        return self._metabolism_view(meta)

    def _write_state(self, state: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    def add_note(
        self,
        text: str,
        *,
        kind: str = "todo",
        author: str = "user",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        cleaned = str(text or "").strip()
        if not cleaned:
            raise ValueError("empty_note")
        state = self.load()
        note_kind = "routine" if str(kind or "").strip().lower() == "routine" else "todo"
        note = {
            "id": uuid.uuid4().hex[:8],
            "text": cleaned[:240],
            "kind": note_kind,
            "done": False,
            "author": "agent" if author == "agent" else "user",
            "created_at": _utc_now(now).isoformat(),
            "done_at": "",
        }
        state["notes"] = [*state["notes"], note][-50:]
        self._write_state(state)
        return note

    def toggle_note(
        self,
        note_id: str,
        *,
        done: bool | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        target_id = str(note_id or "").strip()
        if not target_id:
            return None
        state = self.load()
        for note in state["notes"]:
            if note["id"] == target_id:
                if note.get("kind") == "routine":
                    return note
                next_done = (not bool(note["done"])) if done is None else bool(done)
                note["done"] = next_done
                note["done_at"] = _utc_now(now).isoformat() if next_done else ""
                self._write_state(state)
                return note
        return None

    def delete_note(self, note_id: str) -> bool:
        target_id = str(note_id or "").strip()
        if not target_id:
            return False
        state = self.load()
        before = len(state["notes"])
        state["notes"] = [n for n in state["notes"] if n["id"] != target_id]
        if len(state["notes"]) == before:
            return False
        self._write_state(state)
        return True

    def record(
        self,
        *,
        thought: str = "",
        curiosities: list[str] | None = None,
        now: datetime | None = None,
        is_user_interaction: bool = False,
    ) -> dict[str, Any]:
        state = self.load()
        current_time = _utc_now(now)
        now_iso = current_time.isoformat()

        clean_thought = thought.strip()
        if clean_thought:
            thoughts = list(state["thoughts"])
            thoughts.append({"at": now_iso, "text": clean_thought[:400]})
            state["thoughts"] = thoughts[-self.max_thoughts :]

        if curiosities is not None:
            cleaned: list[str] = []
            for item in curiosities:
                val = str(item or "").strip()
                if val and val not in cleaned:
                    cleaned.append(val[:160])
                if len(cleaned) >= self.max_curiosities:
                    break
            state["curiosities"] = cleaned

        if is_user_interaction:
            state["last_interaction_at"] = now_iso

        self._write_state(state)
        return state

    def format_elapsed_since_interaction(self, now: datetime | None = None) -> str:
        """返回可读的距上次互动时间描述，用于增强时间流逝体感。"""
        state = self.load()
        last_iso = state.get("last_interaction_at") or ""
        if not last_iso:
            return "初次苏醒（尚无历史互动记录）"
        last_dt = _parse_iso(last_iso)
        if last_dt is None:
            return ""
        delta_sec = max(0.0, (_utc_now(now) - last_dt).total_seconds())
        if delta_sec < 60:
            return f"距上次互动约 {int(delta_sec)} 秒"
        if delta_sec < 3600:
            return f"距上次互动约 {int(delta_sec // 60)} 分钟"
        hours = delta_sec / 3600.0
        if hours < 24:
            return f"距上次互动约 {hours:.1f} 小时"
        return f"距上次互动约 {hours / 24.0:.1f} 天"
