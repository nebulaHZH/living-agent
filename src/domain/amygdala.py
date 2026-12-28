"""杏仁核（全局情绪体征）领域模型。"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, Column
from sqlalchemy.ext.mutable import MutableDict
from sqlmodel import Field, SQLModel

_DEFAULT_BASELINE: dict[str, float] = {"valence": 0.1, "arousal": 0.3}
_EMOTION_BOUNDS: dict[str, tuple[float, float]] = {
    "valence": (-1.0, 1.0),
    "arousal": (0.0, 1.0),
}
_DEFAULT_HALF_LIFE_HOURS: dict[str, float] = {"valence": 12.0, "arousal": 2.0}


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _parse_iso(ts: str) -> datetime | None:
    raw = (ts or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _utc_now(dt)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class EmotionState(SQLModel, table=True):
    """生命体自身的全局当下情绪体征（单例 id=1，持续更新）。"""

    __tablename__ = "emotion_states"

    id: int = Field(default=1, primary_key=True)

    # 瞬时情绪体征（随时间向 mood_baseline 指数衰减）
    valence: float = Field(default=0.1, description="效价：-1.0（难受）到 1.0（愉悦）")
    arousal: float = Field(default=0.3, description="唤醒度：0.0（平静）到 1.0（激动/紧张）")

    # 长期心境底色，瞬时情绪随时间向此回归
    mood_baseline: dict[str, float] = Field(
        default_factory=_DEFAULT_BASELINE.copy,
        sa_column=Column(MutableDict.as_mutable(JSON), nullable=False),
        description="长期心境基线，瞬时情绪随时间向此回归",
    )
    last_reason: str = Field(default="", description="最近一次情绪波动原因摘要")
    updated_at: str = Field(default_factory=_utc_now_iso, description="上次更新/衰减时间（ISO 字符串）")

    def decay_to_baseline(
        self,
        now: datetime | None = None,
        half_life_hours: dict[str, float] | None = None,
    ) -> None:
        """按分维度半衰期将瞬时情绪指数衰减回 mood_baseline。"""
        current_time = _utc_now(now)
        last_time = _parse_iso(self.updated_at)
        if last_time is None:
            self.updated_at = current_time.isoformat()
            return

        elapsed_hours = max(0.0, (current_time - last_time).total_seconds() / 3600.0)
        if elapsed_hours == 0.0:
            return

        rates = half_life_hours or _DEFAULT_HALF_LIFE_HOURS
        baseline = self.mood_baseline or {}
        for attr in ("valence", "arousal"):
            hl = rates.get(attr, 0.0)
            if attr not in baseline or hl <= 0:
                continue
            target = float(baseline[attr])
            current_val = float(getattr(self, attr))
            low, high = _EMOTION_BOUNDS[attr]
            decayed = target + (current_val - target) * (2.0 ** (-elapsed_hours / hl))
            setattr(self, attr, round(_clamp(decayed, low, high), 4))

        self.updated_at = current_time.isoformat()

    def apply_deltas(
        self,
        deltas: dict[str, float],
        now: datetime | None = None,
        reason: str | None = None,
        half_life_hours: dict[str, float] | None = None,
    ) -> None:
        """先按经过时间衰减回基线，再注入一次情绪冲击并夹紧边界。"""
        current_time = _utc_now(now)
        self.decay_to_baseline(now=current_time, half_life_hours=half_life_hours)
        for attr, delta in deltas.items():
            if attr not in _EMOTION_BOUNDS:
                continue
            low, high = _EMOTION_BOUNDS[attr]
            updated = float(getattr(self, attr)) + float(delta)
            setattr(self, attr, round(_clamp(updated, low, high), 4))

        if reason is not None:
            self.last_reason = reason
        self.updated_at = current_time.isoformat()

    def mood_hint(self) -> str:
        """将当前 (valence, arousal) 映射为简短的中文语气提示。"""
        high_arousal = self.arousal >= 0.6
        if self.valence >= 0.35:
            return "情绪明快且有活力，回复可自然流露热情。" if high_arousal else "心情舒畅平静，语气温和轻松。"
        if self.valence <= -0.35:
            return "情绪低落且有些紧张，语气更简短克制。" if high_arousal else "心情偏低沉疲惫，语调平缓收敛。"
        return "情绪中性但精力较集中，回复直接利落。" if high_arousal else "心情平和自然，保持日常从容语气。"

    def suggested_temperature(self) -> float:
        """按唤醒度保守映射到 [0.5, 0.85]，避免破坏工具调用稳定性。"""
        return round(0.5 + 0.35 * _clamp(float(self.arousal), 0.0, 1.0), 2)
