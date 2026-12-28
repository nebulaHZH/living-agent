"""`memories` 表数据访问层。"""

from __future__ import annotations

from datetime import datetime

from sqlmodel import Session, select

from src.domain.hippocampus import Memory, cosine_similarity


class HippocampusRepository:
    """封装海马体 `memories` 表的最小 CRUD 操作。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def add_memory(self, memory: Memory) -> Memory:
        """新增一条记忆总结并返回包含自增主键的实体。"""
        return self.save_memory(memory)

    def get_memory(self, memory_id: int) -> Memory | None:
        """按主键查询记忆。"""
        return self.session.get(Memory, memory_id)

    def list_memories(self, *, limit: int | None = None) -> list[Memory]:
        """按主键倒序查询记忆列表。"""
        stmt = select(Memory).order_by(Memory.id.desc())  # type: ignore[union-attr]
        if limit is not None:
            stmt = stmt.limit(limit)
        return list(self.session.exec(stmt).all())

    def search_memories(
        self,
        query_embedding: list[float],
        *,
        now: datetime | None = None,
        limit: int = 3,
        min_similarity: float = 0.25,
        include_minimal: bool = False,
        minimal_retention_floor: float = 0.2,
    ) -> list[tuple[Memory, float]]:
        """按余弦相似度与有效留存度检索记忆；默认跳过沉底的极简残影。"""
        if not query_embedding or limit <= 0:
            return []

        scored: list[tuple[float, float, Memory]] = []
        for memory in self.list_memories():
            retention = memory.effective_retention(now)
            if not include_minimal and memory.is_minimal() and retention < minimal_retention_floor:
                continue
            sim = cosine_similarity(query_embedding, memory.embedding)
            if sim < min_similarity:
                continue
            weight = max(retention, 0.1) if include_minimal else retention
            scored.append((sim * weight, sim, memory))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [(memory, round(sim, 4)) for _, sim, memory in scored[:limit]]

    def save_memory(self, memory: Memory) -> Memory:
        """新增或更新记忆并返回刷新后的实体。"""
        try:
            self.session.add(memory)
            self.session.commit()
            self.session.refresh(memory)
            return memory
        except Exception:
            self.session.rollback()
            raise

    def delete_memory(self, memory: Memory) -> None:
        """删除一条记忆。"""
        try:
            self.session.delete(memory)
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise
