"""Offline tests for humanlike speech: amygdala state migration, brain/mouth split, multi-bubbles, and eval."""

from __future__ import annotations

import asyncio
import json
import random
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlmodel import Session

from scripts.eval_humanlike import SCENARIOS, score_replies
from src.agent.llm import ToolDispatcher, ToolSpec
from src.domain.amygdala import EmotionState
from src.domain.event import IncomingEvent
from src.interfaces.api import create_app
from src.services.living import LivingAgentService, _split_bubbles
from src.services.mind import MindLoop
from src.storage.db import create_db_engine, init_db
from src.storage.repositories import AmygdalaRepository, MessageRepository, OutboxRepository


class SplitBrainMouthLLM:
    def __init__(self) -> None:
        self.brain_calls: list[list[dict[str, Any]]] = []
        self.mouth_calls: list[list[dict[str, Any]]] = []
        self.next_decision: dict[str, Any] = {}
        self.next_speech: str = "行啊"

    def embed(self, text: str) -> list[float]:
        return [0.5, 0.5]

    def think(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
        tool_dispatcher: ToolDispatcher | None = None,
        *,
        max_steps: int = 5,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        self.brain_calls.append(messages)
        return dict(self.next_decision)

    def speak(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float | None = None,
        presence_penalty: float = 0.35,
        frequency_penalty: float = 0.25,
    ) -> str:
        self.mouth_calls.append(messages)
        return self.next_speech

    def compress(self, topic: str, summary: str, target_max_chars: int) -> str:
        return summary[:target_max_chars]


class TestHumanlikeSpeech(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "humanlike.db"
        self.engine = create_db_engine(f"sqlite:///{self.db_path}")
        init_db(self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmpdir.cleanup()

    def test_legacy_emotion_states_migration_preserves_data(self) -> None:
        legacy_path = Path(self._tmpdir.name) / "legacy.db"
        conn = sqlite3.connect(legacy_path)
        conn.execute(
            """
            CREATE TABLE emotion_states (
                id INTEGER PRIMARY KEY,
                valence REAL NOT NULL,
                arousal REAL NOT NULL,
                mood_baseline JSON NOT NULL,
                last_reason VARCHAR NOT NULL,
                updated_at VARCHAR NOT NULL
            )
            """
        )
        t0 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO emotion_states VALUES (1, -0.4, 0.8, ?, ?, ?)",
            ('{"valence": 0.1, "arousal": 0.3}', "旧原因", t0),
        )
        conn.commit()
        conn.close()

        eng = create_db_engine(f"sqlite:///{legacy_path}")
        try:
            init_db(eng)
            with Session(eng) as session:
                state = AmygdalaRepository(session).get_emotion_state()
                assert state is not None
                self.assertEqual(state.last_reason, "旧原因")
                self.assertAlmostEqual(state.valence, -0.4, places=4)
                self.assertAlmostEqual(state.energy, 0.7, places=4)
                self.assertAlmostEqual(state.irritation, 0.1, places=4)
                self.assertAlmostEqual(state.focus, 0.2, places=4)
        finally:
            eng.dispose()

    def test_speech_directive_and_new_state_decay(self) -> None:
        t0 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
        s = EmotionState(energy=0.2, irritation=0.7, focus=0.8, updated_at=t0.isoformat())
        directive = s.speech_directive(local_hour=23)
        self.assertIn("精力偏低", directive)
        self.assertIn("烦躁", directive)
        self.assertIn("琢磨别的事", directive)

        # 3h 后 irritation (3h 半衰期) 从 0.7 向 0.1 衰减一半到 0.4
        s.decay_to_baseline(now=t0 + timedelta(hours=3))
        self.assertAlmostEqual(s.irritation, 0.4, places=4)

    def test_sleep_consolidate_event_tags_emotion_history_as_sleep(self) -> None:
        llm = SplitBrainMouthLLM()
        llm.next_decision = {"thought": "整理一下", "emotion_deltas": {"energy": 0.2}, "should_send": False}
        event = IncomingEvent("web", "s1", "sleep", kind="sleep_consolidate", source="system")

        with Session(self.engine) as session:
            LivingAgentService(session, llm).think(trigger_event=event)

        history = Path(self._tmpdir.name) / "emotion_history.jsonl"
        sources = [json.loads(line)["source"] for line in history.read_text(encoding="utf-8").splitlines()]
        self.assertIn("sleep", sources)
        self.assertNotIn("decay", sources)
        self.assertNotIn("decision", sources)

    def test_brain_mouth_split_and_work_vs_casual_cue(self) -> None:
        llm = SplitBrainMouthLLM()
        llm.next_decision = {
            "thought": "他问我身份，别背设定",
            "emotion_deltas": {"energy": -0.1, "irritation": 0.1},
            "should_send": True,
            "act": "tease",
            "topic": "随口回名字",
            "length": "one_liner",
            "tone": "轻松带过",
            "memory_cue": "好像之前他刚给取过名",
        }
        llm.next_speech = "氢仔啊 刚起的名这就忘了？"

        with Session(self.engine) as session:
            # 固定 rng 使 random()=0.1 < 0.4 触发模糊熟悉感注入
            class LowRng(random.Random):
                def random(self) -> float:
                    return 0.1

            svc = LivingAgentService(session, llm, rng=LowRng())
            res = svc.think(trigger_event=IncomingEvent("web", "s1", "你知道自己是谁吗？"))

        self.assertEqual(len(llm.brain_calls), 1)
        self.assertEqual(len(llm.mouth_calls), 1)
        self.assertEqual(res["sent_outbox"]["content"], "氢仔啊 刚起的名这就忘了？")
        # 嘴的 prompt 里不含 JSON 字段指令或情绪数值
        mouth_system = llm.mouth_calls[0][0]["content"]
        mouth_user = llm.mouth_calls[0][-1]["content"]
        self.assertNotIn("emotion_deltas", mouth_system)
        self.assertNotIn("valence=", mouth_user)
        self.assertIn("模糊熟悉感", mouth_user)

        # 干活汇报模式：准确传递 facts 给嘴
        llm.next_decision = {
            "thought": "把报错行告诉他",
            "should_send": True,
            "act": "report",
            "topic": "orders.csv 报错",
            "length": "normal",
            "facts": "第 14 行日期格式是 2026/13/01 非法月份",
        }
        llm.next_speech = "看了一眼，第 14 行日期写成了 2026/13/01，月份越界了"
        with Session(self.engine) as session:
            svc = LivingAgentService(session, llm)
            svc.think(trigger_event=IncomingEvent("web", "s1", "报错在哪"))
        self.assertIn("2026/13/01", llm.mouth_calls[-1][-1]["content"])

    def test_multi_bubble_delayed_delivery_and_single_history_row(self) -> None:
        self.assertEqual(_split_bubbles("第一句\n\n第二句\n\n第三句\n\n第四句", max_bubbles=3), ["第一句", "第二句", "第三句\n第四句"])

        llm = SplitBrainMouthLLM()
        llm.next_decision = {"thought": "连发两条", "should_send": True, "act": "reply", "length": "short"}
        llm.next_speech = "等等 我想想\n\n刚想到个骚操作 你听听看"

        async def _run() -> list[dict[str, Any]]:
            loop = MindLoop(self.engine, lambda: llm, debounce_seconds=0.0, bubble_delay_range=(0.01, 0.02))
            await loop.start()
            q = loop.subscribe_outbox()
            try:
                await loop.run_serial(IncomingEvent("web", "s1", "有啥好点子"))
                first = await asyncio.wait_for(q.get(), timeout=1.0)
                second = await asyncio.wait_for(q.get(), timeout=1.0)
                return [first, second]
            finally:
                loop.unsubscribe_outbox(q)
                await loop.stop()

        pushed = asyncio.run(_run())
        self.assertEqual([p["content"] for p in pushed], ["等等 我想想", "刚想到个骚操作 你听听看"])
        with Session(self.engine) as session:
            # 短期 messages 表只存 1 条合并后的 assistant 记录，不撑爆窗口
            msgs = MessageRepository(session).list_recent("web:s1")
            assistant_msgs = [m for m in msgs if m.role == "assistant"]
            self.assertEqual(len(assistant_msgs), 1)
            self.assertIn("刚想到个骚操作", assistant_msgs[0].content)
            # Outbox 里确实有两条独立气泡
            self.assertEqual(len(OutboxRepository(session).list_pending(channel="web", session_id="s1")), 2)

    def test_brain_model_settings_and_eval_metrics(self) -> None:
        settings_file = Path(self._tmpdir.name) / "llm_config.json"
        app = create_app(engine=self.engine, llm=None, settings_path=settings_file)
        client = TestClient(app)
        saved = client.post(
            "/settings",
            json={"api_key": "sk-1234567890", "model": "deepseek-chat", "brain_model": "gpt-4o-mini"},
        ).json()
        self.assertEqual(saved["model"], "deepseek-chat")
        self.assertEqual(saved["brain_model"], "gpt-4o-mini")

        self.assertEqual(len(SCENARIOS), 20)
        metrics = score_replies(
            ["氢仔啊 刚起的名这就忘了？", "总的来说，建议你：\n1. 重启\n2. 排查", "行\n\n等我看看", ""],
            [1, 1, 2, 0],
        )
        self.assertEqual(metrics["spoken"], 3)
        self.assertGreater(metrics["cliche_rate"], 0.0)
        self.assertGreater(metrics["list_format_rate"], 0.0)
        self.assertGreater(metrics["question_ending_rate"], 0.0)
        self.assertGreater(metrics["multi_bubble_rate"], 0.0)


if __name__ == "__main__":
    unittest.main()
