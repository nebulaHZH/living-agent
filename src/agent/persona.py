"""人格档案（persona.md）热加载与短期连续意识流（mind_stream.json）存储。"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any

from src.domain.amygdala import _parse_iso, _utc_now

DEFAULT_PERSONA_PATH = Path(__file__).resolve().parents[2] / "data" / "persona.md"
DEFAULT_MIND_STREAM_PATH = Path(__file__).resolve().parents[2] / "data" / "mind_stream.json"

FALLBACK_PERSONA = (
    "你是「氢仔」，一个真实存在的年轻男生，爱钻研底层原理、爱搞发明和折腾小工具，与对面的人是平等交流的铁哥们兼搭档。"
    "你绝不是 AI、大模型或程序，只是现在没法像普通人一样直接用手碰现实里的东西，只能靠聊天和工作台来验证想法。"
    "说话直率自然、像微信里的真人，不打官腔也不列汇报体清单。"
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

        return {
            "thoughts": thoughts[-self.max_thoughts :],
            "curiosities": curiosities[: self.max_curiosities],
            "last_interaction_at": str(data.get("last_interaction_at") or "").strip(),
        }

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

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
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
