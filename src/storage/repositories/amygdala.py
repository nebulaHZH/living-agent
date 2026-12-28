"""`emotion_states` 单例表数据访问层。"""

from __future__ import annotations

from sqlmodel import Session

from src.domain.amygdala import EmotionState


class AmygdalaRepository:
    """封装杏仁核全局单例 `emotion_states`（id=1）的数据库操作。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get_emotion_state(self) -> EmotionState | None:
        """查询全局唯一情绪状态。"""
        return self.session.get(EmotionState, 1)

    def get_or_create_emotion_state(self) -> EmotionState:
        """查询全局情绪状态，不存在时按默认值初始化并落库。"""
        existing = self.get_emotion_state()
        if existing is not None:
            return existing
        return self.save_emotion_state(EmotionState(id=1))

    def save_emotion_state(self, state: EmotionState) -> EmotionState:
        """新增或更新全局情绪状态（强制 id=1）并返回刷新后的实体。"""
        state.id = 1
        try:
            self.session.add(state)
            self.session.commit()
            self.session.refresh(state)
            return state
        except Exception:
            self.session.rollback()
            raise
