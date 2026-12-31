"""Unit and SQLite integration tests for amygdala domain & storage layers."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import inspect
from sqlmodel import Session, SQLModel

from src.domain.amygdala import EmotionState
from src.storage.db import create_db_engine, init_db
from src.storage.repositories import AmygdalaRepository


class TestAmygdalaDomain(unittest.TestCase):
    def test_domain_tables_registered(self) -> None:
        self.assertEqual(
            set(SQLModel.metadata.tables.keys()),
            {"emotion_states", "memories", "messages", "inbox_events", "outbox_messages", "worker_jobs"},
        )
        cols = set(SQLModel.metadata.tables["emotion_states"].columns.keys())
        self.assertTrue({"id", "valence", "arousal", "mood_baseline", "last_reason", "updated_at"}.issubset(cols))
        self.assertTrue({"user_id", "caution", "warmth"}.isdisjoint(cols))

    def test_emotion_state_decay_and_deltas(self) -> None:
        fresh = EmotionState()
        self.assertEqual(fresh.id, 1)
        self.assertEqual(
            (fresh.valence, fresh.arousal),
            (fresh.mood_baseline["valence"], fresh.mood_baseline["arousal"]),
        )
        self.assertTrue(fresh.updated_at)

        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        state = EmotionState(valence=0.1, arousal=0.3, updated_at=t0.isoformat())

        # 注入强烈冲击并验证边界夹紧与 reason 记录
        state.apply_deltas({"valence": -1.5, "arousal": 0.9}, now=t0, reason="被 A 训斥")
        self.assertEqual(state.valence, -1.0)
        self.assertEqual(state.arousal, 1.0)
        self.assertEqual(state.last_reason, "被 A 训斥")

        # 2 小时后直接 apply_deltas（reason=None 保留旧归因）：
        # arousal 半衰期 2h：1.0 -> 0.65；valence 半衰期 12h：0.1 + (-1.1) * 2**(-2/12) + 0.1
        state.apply_deltas({"valence": 0.1}, now=t0 + timedelta(hours=2))
        expected_valence = round(0.1 + (-1.0 - 0.1) * (2.0 ** (-2.0 / 12.0)) + 0.1, 4)
        self.assertAlmostEqual(state.arousal, 0.65, places=4)
        self.assertAlmostEqual(state.valence, expected_valence, places=4)
        self.assertEqual(state.last_reason, "被 A 训斥")

    def test_mood_hint_and_temperature(self) -> None:
        self.assertEqual(EmotionState(arousal=0.0).suggested_temperature(), 0.5)
        self.assertEqual(EmotionState(arousal=1.0).suggested_temperature(), 0.85)
        self.assertIn("紧张", EmotionState(valence=-0.6, arousal=0.8).mood_hint())
        self.assertIn("低沉", EmotionState(valence=-0.6, arousal=0.2).mood_hint())
        self.assertIn("活力", EmotionState(valence=0.6, arousal=0.8).mood_hint())
        self.assertIn("舒畅", EmotionState(valence=0.6, arousal=0.2).mood_hint())
        self.assertIn("集中", EmotionState(valence=0.0, arousal=0.8).mood_hint())
        self.assertIn("平和", EmotionState(valence=0.0, arousal=0.2).mood_hint())


class TestAmygdalaStorage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "nested" / "test.db"
        self.engine = create_db_engine(f"sqlite:///{self.db_path}")
        init_db(self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmpdir.cleanup()

    def test_init_db_creates_domain_tables(self) -> None:
        self.assertTrue(self.db_path.exists())
        table_names = set(inspect(self.engine).get_table_names())
        self.assertEqual(table_names, {"emotion_states", "memories", "messages", "inbox_events", "outbox_messages", "worker_jobs"})

    def test_singleton_emotion_state_crud(self) -> None:
        t0 = datetime(2026, 2, 1, 10, 0, tzinfo=timezone.utc)

        with Session(self.engine) as session:
            repo = AmygdalaRepository(session)
            self.assertIsNone(repo.get_emotion_state())

            s1 = repo.get_or_create_emotion_state()
            s2 = repo.get_or_create_emotion_state()
            self.assertEqual(s1.id, 1)
            self.assertEqual(s2.id, 1)

            s1.apply_deltas({"arousal": 0.5, "valence": -0.3}, now=t0, reason="深夜被吵醒")
            s1.decay_to_baseline(now=t0 + timedelta(hours=2))
            s1.mood_baseline["arousal"] = 0.25
            repo.save_emotion_state(s1)

        with Session(self.engine) as session:
            repo = AmygdalaRepository(session)
            loaded = repo.get_emotion_state()
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.id, 1)
            # arousal: 0.3 + 0.5 = 0.8 -> 2h 半衰期回到 0.55
            self.assertAlmostEqual(loaded.arousal, 0.55, places=4)
            self.assertEqual(loaded.last_reason, "深夜被吵醒")
            self.assertEqual(loaded.mood_baseline["arousal"], 0.25)


class TestEmotionHistory(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.engine = create_db_engine(f"sqlite:///{self.tmp / 'test.db'}")
        init_db(self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmpdir.cleanup()

    def _read_lines(self, path: Path) -> list[dict[str, object]]:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_single_save_appends_one_complete_line(self) -> None:
        path = self.tmp / "hist.jsonl"
        with Session(self.engine) as session:
            repo = AmygdalaRepository(session, history_path=path)
            state = EmotionState(valence=0.4, arousal=0.5, energy=0.6, irritation=0.2, focus=0.3, last_reason="测试")
            repo.save_emotion_state(state, source="recall")

        rows = self._read_lines(path)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(
            set(row),
            {"ts", "source", "valence", "arousal", "energy", "irritation", "focus", "mood_hint", "last_reason"},
        )
        self.assertEqual(row["source"], "recall")
        self.assertEqual(row["ts"], state.updated_at)
        self.assertEqual(
            [row[k] for k in ("valence", "arousal", "energy", "irritation", "focus")],
            [0.4, 0.5, 0.6, 0.2, 0.3],
        )
        self.assertEqual(row["mood_hint"], state.mood_hint())
        self.assertEqual(row["last_reason"], "测试")

    def test_three_saves_append_in_order(self) -> None:
        path = self.tmp / "hist.jsonl"
        with Session(self.engine) as session:
            repo = AmygdalaRepository(session, history_path=path)
            state = EmotionState()
            for i, src in enumerate(("a", "b", "c")):
                state.valence = round(0.1 * i, 2)
                repo.save_emotion_state(state, source=src)

        rows = self._read_lines(path)
        self.assertEqual([r["source"] for r in rows], ["a", "b", "c"])
        self.assertEqual([r["valence"] for r in rows], [0.0, 0.1, 0.2])

    def test_unwritable_path_does_not_raise(self) -> None:
        blocker = self.tmp / "file"
        blocker.write_text("x", encoding="utf-8")
        for bad in (blocker / "sub" / "h.jsonl", self.tmp):  # 父路径是文件 / 路径本身是目录
            with Session(self.engine) as session:
                repo = AmygdalaRepository(session, history_path=bad)
                state = repo.get_or_create_emotion_state()
                state.valence = 0.5
                saved = repo.save_emotion_state(state, source="x")
                self.assertEqual(saved.valence, 0.5)

    def test_default_path_is_next_to_temp_db(self) -> None:
        with Session(self.engine) as session:
            repo = AmygdalaRepository(session)
            self.assertEqual(repo.history_path, (self.tmp / "emotion_history.jsonl").resolve())
            repo.save_emotion_state(EmotionState(), source="x")
        self.assertTrue((self.tmp / "emotion_history.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
