"""Unit and SQLite integration tests for hippocampus domain & storage layers."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import Session

from src.domain.hippocampus import Memory
from src.storage.db import create_db_engine, init_db
from src.storage.repositories import HippocampusRepository


class TestHippocampusDomain(unittest.TestCase):
    def test_decay_forgetting_and_triggered_deltas(self) -> None:
        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        mem = Memory(
            topic="深夜排查故障",
            summary="2026-01-01 深夜排查部署脚本超时，定位到依赖镜像拉取慢并改为本地缓存。",
            tags=["部署", "工具"],
            emotion_deltas={"valence": -0.4, "arousal": 0.6},
            retention=0.8,
            half_life_days=10.0,
            last_recalled_at=t0.isoformat(),
            created_at=t0.isoformat(),
        )

        t1 = t0 + timedelta(days=10)
        self.assertAlmostEqual(mem.effective_retention(t1), 0.4, places=4)
        self.assertAlmostEqual(mem.forgetting(t1), 0.6, places=4)
        self.assertEqual(mem.triggered_deltas(t1), {"valence": -0.16, "arousal": 0.24})

    def test_recall_cooldown_out_of_order_and_cap(self) -> None:
        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        mem = Memory(
            topic="周末看展",
            summary="2026-01-01 和 Alice 去看了摄影展。",
            retention=0.5,
            half_life_days=10.0,
            last_recalled_at=t0.isoformat(),
            created_at=t0.isoformat(),
        )

        # 冷却期内不改状态、不顺延时间
        self.assertFalse(mem.recall(t0 + timedelta(minutes=30), min_interval_hours=1.0))
        self.assertEqual(mem.recall_count, 0)
        self.assertEqual(mem.last_recalled_at, t0.isoformat())

        # 乱序旧时间跳过且不回拨
        self.assertFalse(mem.recall(t0 - timedelta(hours=1), min_interval_hours=1.0))
        self.assertEqual(mem.last_recalled_at, t0.isoformat())

        # 超过冷却期正常强化
        t_later = t0 + timedelta(minutes=61)
        self.assertTrue(mem.recall(t_later, boost=0.2, growth_factor=1.5))
        self.assertEqual(mem.recall_count, 1)
        self.assertEqual(mem.half_life_days, 15.0)

        # 多次召回后半衰期封顶、留存度不超 1.0
        cur = t_later
        for _ in range(15):
            cur = cur + timedelta(hours=2)
            mem.recall(cur, max_half_life_days=365.0)
        self.assertEqual(mem.half_life_days, 365.0)
        self.assertLessEqual(mem.retention, 1.0)

    def test_emphasize_exempts_and_progressive_compression(self) -> None:
        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        long_summary = "2026-01-01 在杭州西湖边散步时拍到了晚霞，还顺路买了一杯桂花乌龙，回来整理了照片放进相册。"
        mem = Memory(
            topic="西湖散步",
            summary=long_summary,
            retention=0.8,
            half_life_days=10.0,
            last_recalled_at=t0.isoformat(),
            created_at=t0.isoformat(),
        )

        # 留存度仍高时不需要缩短
        self.assertFalse(mem.needs_compression(t0 + timedelta(days=5), retention_threshold=0.4))

        # 20 天后 retention=0.2 < 0.4，触发第一轮缩短
        t_old = t0 + timedelta(days=20)
        self.assertTrue(mem.needs_compression(t_old, retention_threshold=0.4, min_chars=20))

        # 拒绝空串或未变短的总结
        self.assertFalse(mem.apply_compression("   ", now=t_old))
        self.assertFalse(mem.apply_compression(long_summary, now=t_old))

        # 第一轮缩短：不重置 retention 和 last_recalled_at
        round1 = "2026-01-01 西湖边散步拍晚霞并买了桂花乌龙。"
        self.assertTrue(mem.apply_compression(round1, now=t_old))
        self.assertEqual(mem.retention, 0.8)
        self.assertEqual(mem.last_recalled_at, t0.isoformat())

        # 冷却期（7天）内不再次缩短
        self.assertFalse(mem.needs_compression(t_old + timedelta(days=3), min_compress_interval_days=7.0))

        # 冷却期后继续缩短至 <= 20 字，进入 minimal 状态并停止缩短
        t_round2 = t_old + timedelta(days=8)
        self.assertTrue(mem.needs_compression(t_round2, min_compress_interval_days=7.0))
        round2 = "西湖边拍晚霞喝桂花乌龙"
        self.assertTrue(mem.apply_compression(round2, now=t_round2))
        self.assertTrue(mem.is_minimal(min_chars=20))
        self.assertFalse(mem.needs_compression(t_round2 + timedelta(days=30), min_chars=20))

        # 多次强调豁免缩短
        important = Memory(
            topic="重要约定",
            summary=long_summary,
            retention=0.8,
            half_life_days=10.0,
            last_recalled_at=t0.isoformat(),
            created_at=t0.isoformat(),
        )
        important.emphasize(t0 + timedelta(days=1))
        important.emphasize(t0 + timedelta(days=2))
        self.assertEqual(important.emphasis_count, 2)
        self.assertFalse(important.needs_compression(t0 + timedelta(days=400), exempt_emphasis=2))


class TestHippocampusStorage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test.db"
        self.engine = create_db_engine(f"sqlite:///{self.db_path}")
        init_db(self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmpdir.cleanup()

    def test_memory_crud_and_mutable_json(self) -> None:
        t0 = datetime(2026, 2, 1, 10, 0, tzinfo=timezone.utc)
        with Session(self.engine) as session:
            repo = HippocampusRepository(session)
            m1 = repo.add_memory(
                Memory(
                    topic="第一次见 Alice",
                    summary="2026-02-01 和 Alice 聊了她养的橘猫。",
                    tags=["Alice"],
                    emotion_deltas={"valence": 0.3},
                    last_recalled_at=t0.isoformat(),
                    created_at=t0.isoformat(),
                )
            )
            m2 = repo.add_memory(
                Memory(
                    topic="修复构建失败",
                    summary="2026-02-01 排查出依赖锁文件冲突并重新同步。",
                    tags=["构建"],
                    last_recalled_at=t0.isoformat(),
                    created_at=t0.isoformat(),
                )
            )
            m1_id, m2_id = m1.id, m2.id

        assert m1_id is not None and m2_id is not None

        with Session(self.engine) as session:
            repo = HippocampusRepository(session)
            self.assertEqual([m.id for m in repo.list_memories()], [m2_id, m1_id])
            self.assertEqual([m.id for m in repo.list_memories(limit=1)], [m2_id])

            fetched = repo.get_memory(m1_id)
            assert fetched is not None
            fetched.tags.append("猫")
            fetched.emotion_deltas["arousal"] = 0.2
            self.assertTrue(fetched.recall(t0 + timedelta(days=2)))
            repo.save_memory(fetched)

        with Session(self.engine) as session:
            repo = HippocampusRepository(session)
            reloaded = repo.get_memory(m1_id)
            assert reloaded is not None
            self.assertEqual(reloaded.tags, ["Alice", "猫"])
            self.assertEqual(reloaded.emotion_deltas, {"valence": 0.3, "arousal": 0.2})
            self.assertEqual(reloaded.recall_count, 1)

            target = repo.get_memory(m2_id)
            assert target is not None
            repo.delete_memory(target)
            self.assertIsNone(repo.get_memory(m2_id))


if __name__ == "__main__":
    unittest.main()
