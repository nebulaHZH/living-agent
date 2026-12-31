"""`emotion_states` 单例表数据访问层。"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from sqlmodel import Session

from src.domain.amygdala import EmotionState

logger = logging.getLogger(__name__)

_HISTORY_FILENAME = "emotion_history.jsonl"


def _default_history_path(session: Session) -> Path:
    """历史文件默认放在数据库同级目录；内存库或取不到路径时回退到用户目录。"""
    try:
        db_path = getattr(getattr(session.get_bind(), "url", None), "database", None)
        if isinstance(db_path, str) and db_path and db_path != ":memory:":
            return Path(db_path).resolve().parent / _HISTORY_FILENAME
    except Exception:
        pass
    return Path.home() / ".living-agent" / _HISTORY_FILENAME


class AmygdalaRepository:
    """封装杏仁核全局单例 `emotion_states`（id=1）的数据库操作。"""

    def __init__(self, session: Session, history_path: Path | None = None) -> None:
        self.session = session
        self.history_path = history_path or _default_history_path(session)

    def get_emotion_state(self) -> EmotionState | None:
        """查询全局唯一情绪状态。"""
        return self.session.get(EmotionState, 1)

    def get_or_create_emotion_state(self) -> EmotionState:
        """查询全局情绪状态，不存在时按默认值初始化并落库。"""
        existing = self.get_emotion_state()
        if existing is not None:
            return existing
        return self.save_emotion_state(EmotionState(id=1), source="init")

    def save_emotion_state(self, state: EmotionState, *, source: str = "") -> EmotionState:
        """新增或更新全局情绪状态（强制 id=1）并返回刷新后的实体；成功后追加一行历史快照。"""
        state.id = 1
        try:
            self.session.add(state)
            self.session.commit()
            self.session.refresh(state)
        except Exception:
            self.session.rollback()
            raise
        self._append_history(state, source)
        return state

    def _append_history(self, state: EmotionState, source: str) -> None:
        """追加 JSONL 快照；任何失败都只记日志，不影响主流程。

        文件只追加（append-only），刻意不做轮转/截断；以后需要再加，不是遗漏。
        """
        try:
            record = {
                "ts": state.updated_at,
                "source": source,
                "valence": state.valence,
                "arousal": state.arousal,
                "energy": state.energy,
                "irritation": state.irritation,
                "focus": state.focus,
                "mood_hint": state.mood_hint(),
                "last_reason": state.last_reason,
            }
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            with self.history_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            logger.warning("failed to append emotion history to %s", self.history_path, exc_info=True)
