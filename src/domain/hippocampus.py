"""海马体（记忆总结与遗忘/渐进缩短）领域模型。"""

from __future__ import annotations

from datetime import datetime
import math

from sqlalchemy import JSON, Column
from sqlalchemy.ext.mutable import MutableDict, MutableList
from sqlmodel import Field, SQLModel

from src.domain.amygdala import _clamp, _parse_iso, _utc_now, _utc_now_iso


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """计算两个向量的余弦相似度；空向量、维度不匹配或零向量返回 0.0。"""
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class Memory(SQLModel, table=True):
    """海马体中的单条记忆总结文档（永不硬删，最低缩至一句残影）。"""

    __tablename__ = "memories"

    id: int | None = Field(default=None, primary_key=True)
    topic: str = Field(description="一句话主题/线索")
    summary: str = Field(default="", description="提炼后的事件/行动/感知总结")

    tags: list[str] = Field(
        default_factory=list,
        sa_column=Column(MutableList.as_mutable(JSON), nullable=False),
        description="关联线索标签（人、项目、地点、工具、感官等）",
    )
    emotion_deltas: dict[str, float] = Field(
        default_factory=dict,
        sa_column=Column(MutableDict.as_mutable(JSON), nullable=False),
        description="回忆起该记忆时对杏仁核的满强度情绪冲击值",
    )
    embedding: list[float] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
        description="记忆语义向量（用于余弦相似度召回）",
    )

    retention: float = Field(default=0.8, description="留存度：0.0 到 1.0（遗忘度 = 1 - retention）")
    half_life_days: float = Field(default=14.0, description="遗忘半衰期（天），回忆/强调会拉长")
    recall_count: int = Field(default=0, description="被回忆/召回次数")
    emphasis_count: int = Field(default=0, description="被强调记住的次数")
    last_recalled_at: str = Field(default_factory=_utc_now_iso, description="最近回忆/强化时间（ISO）")
    last_compressed_at: str = Field(default="", description="最近一次缩短总结时间（ISO）")
    created_at: str = Field(default_factory=_utc_now_iso, description="创建时间（ISO）")

    def embedding_text(self) -> str:
        """拼接用于生成记忆向量的文本。"""
        parts = [self.topic.strip()]
        if self.tags:
            parts.append(" ".join(t.strip() for t in self.tags if t.strip()))
        if self.summary.strip():
            parts.append(self.summary.strip())
        return "\n".join(p for p in parts if p)

    def effective_retention(self, now: datetime | None = None) -> float:
        """读时计算经过时间衰减后的有效留存度（不改库）。"""
        base = _clamp(float(self.retention), 0.0, 1.0)
        if base == 0.0:
            return 0.0

        anchor = _parse_iso(self.last_recalled_at) or _parse_iso(self.created_at)
        if anchor is None or self.half_life_days <= 0:
            return round(base, 4)

        delta_days = max(0.0, (_utc_now(now) - anchor).total_seconds() / 86400.0)
        decayed = base * (2.0 ** (-delta_days / self.half_life_days))
        return round(_clamp(decayed, 0.0, 1.0), 4)

    def forgetting(self, now: datetime | None = None) -> float:
        """返回当前遗忘度（0.0=完全清晰，1.0=几乎遗忘）。"""
        return round(1.0 - self.effective_retention(now), 4)

    def triggered_deltas(self, now: datetime | None = None) -> dict[str, float]:
        """按当前有效留存度缩放情绪冲击值，供服务层喂给杏仁核。"""
        strength = self.effective_retention(now)
        if strength == 0.0 or not self.emotion_deltas:
            return {}
        return {k: round(float(v) * strength, 4) for k, v in self.emotion_deltas.items()}

    def _reinforce(
        self,
        current_time: datetime,
        boost: float,
        growth_factor: float,
        max_half_life_days: float,
    ) -> None:
        self.retention = round(_clamp(self.effective_retention(current_time) + boost, 0.0, 1.0), 4)
        base_half_life = max(1.0, float(self.half_life_days))
        self.half_life_days = round(min(max_half_life_days, base_half_life * growth_factor), 2)
        self.last_recalled_at = current_time.isoformat()

    def recall(
        self,
        now: datetime | None = None,
        *,
        boost: float = 0.2,
        growth_factor: float = 1.5,
        max_half_life_days: float = 365.0,
        min_interval_hours: float = 1.0,
    ) -> bool:
        """被召回时强化留存度并拉长半衰期；冷却期或乱序旧时间跳过且不改状态。"""
        current_time = _utc_now(now)
        last_time = _parse_iso(self.last_recalled_at)
        if last_time is not None:
            elapsed_hours = (current_time - last_time).total_seconds() / 3600.0
            if elapsed_hours < 0.0 or (min_interval_hours > 0 and elapsed_hours < min_interval_hours):
                return False

        self._reinforce(current_time, boost, growth_factor, max_half_life_days)
        self.recall_count += 1
        return True

    def emphasize(
        self,
        now: datetime | None = None,
        *,
        boost: float = 0.25,
        growth_factor: float = 2.0,
        max_half_life_days: float = 365.0,
    ) -> None:
        """被明确强调记住时大幅强化，并累计豁免缩短计数。"""
        self._reinforce(_utc_now(now), boost, growth_factor, max_half_life_days)
        self.emphasis_count += 1

    def is_minimal(self, min_chars: int = 20) -> bool:
        """是否已缩短至最低残影字数（不再继续缩短，也不硬删）。"""
        return len(self.summary.strip()) <= min_chars

    def needs_compression(
        self,
        now: datetime | None = None,
        *,
        retention_threshold: float = 0.4,
        min_chars: int = 20,
        exempt_emphasis: int = 2,
        min_compress_interval_days: float = 7.0,
    ) -> bool:
        """判断当前是否应执行一轮渐进缩短（多次强调或已达字数下限则豁免）。"""
        if self.emphasis_count >= exempt_emphasis or self.is_minimal(min_chars):
            return False

        current_time = _utc_now(now)
        if self.effective_retention(current_time) >= retention_threshold:
            return False

        last_compressed = _parse_iso(self.last_compressed_at)
        if last_compressed is not None:
            elapsed_days = (current_time - last_compressed).total_seconds() / 86400.0
            if elapsed_days < 0.0 or elapsed_days < min_compress_interval_days:
                return False
        return True

    def apply_compression(self, shorter_summary: str, now: datetime | None = None) -> bool:
        """写入更短的总结文本（不刷新 retention 或 last_recalled_at）。"""
        text = shorter_summary.strip()
        if not text or len(text) >= len(self.summary.strip()):
            return False
        self.summary = text
        self.last_compressed_at = _utc_now(now).isoformat()
        return True
