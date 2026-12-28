"""Offline tests for hot-reloaded persona.md and continuous mind stream (thoughts + curiosities)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlmodel import Session

from src.agent.llm import ToolDispatcher, ToolSpec
from src.agent.persona import MindStreamStore, PersonaStore
from src.domain.event import IncomingEvent
from src.interfaces.api import create_app
from src.interfaces.autostart import build_autostart_command
from src.services.living import LivingAgentService
from src.storage.db import create_db_engine, init_db


class CaptureLLM:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, Any]]] = []
        self.next_decision: dict[str, Any] = {
            "thought": "刚醒来，想看看外面什么情况",
            "curiosities": ["你在哪座城市？", "那个 2.5D UNet++ 能不能改成动态窗口？"],
            "should_send": True,
            "reply_message": "嗨，我醒了。",
        }

    def embed(self, text: str) -> list[float]:
        return [0.5, 0.5]

    def think(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
        tool_dispatcher: ToolDispatcher | None = None,
        *,
        max_steps: int = 8,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        self.calls.append(messages)
        return dict(self.next_decision)

    def compress(self, topic: str, summary: str, target_max_chars: int) -> str:
        return summary[:target_max_chars]


class TestPersonaAndMindStream(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.engine = create_db_engine(f"sqlite:///{self.root / 'persona.db'}")
        init_db(self.engine)
        self.llm = CaptureLLM()

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmpdir.cleanup()

    def test_mind_stream_caps_thoughts_at_5_and_curiosities_at_3(self) -> None:
        store = MindStreamStore(self.root / "mind_stream.json", max_thoughts=5, max_curiosities=3)
        t0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)
        self.assertIn("初次苏醒", store.format_elapsed_since_interaction(t0))

        for i in range(7):
            store.record(
                thought=f"念头-{i}",
                curiosities=["问题A", "问题B", "问题A", "问题C", "问题D"],
                now=t0 + timedelta(minutes=i),
                is_user_interaction=(i == 0),
            )

        state = store.load()
        self.assertEqual([x["text"] for x in state["thoughts"]], ["念头-2", "念头-3", "念头-4", "念头-5", "念头-6"])
        self.assertEqual(state["curiosities"], ["问题A", "问题B", "问题C"])
        self.assertIn("约 30 分钟", store.format_elapsed_since_interaction(t0 + timedelta(minutes=30)))

    def test_persona_hot_reload_and_continuous_thought_injection(self) -> None:
        persona_file = self.root / "persona.md"
        persona_file.write_text("我是氢仔，第一版人格设定。", encoding="utf-8")
        persona_store = PersonaStore(persona_file)
        stream_store = MindStreamStore(self.root / "mind_stream.json", max_thoughts=5, max_curiosities=3)
        t0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)

        with Session(self.engine) as session:
            service = LivingAgentService(
                session,
                self.llm,
                persona_store=persona_store,
                mind_stream_store=stream_store,
            )
            r1 = service.think(
                trigger_event=IncomingEvent("web", "default", "嗨", created_at=t0),
                now=t0,
            )
            self.assertIn("我是氢仔，第一版人格设定。", self.llm.calls[0][0]["content"])
            self.assertEqual(len(r1["curiosities"]), 2)

            # 热修改 persona.md，无需重建 service，下一轮立即生效且带上上一轮的内心独白与时间流逝
            persona_file.write_text("我是氢仔，第二版极客发明家人格。", encoding="utf-8")
            self.llm.next_decision = {
                "thought": "他半小时后回来了，我想追问那个实验设计",
                "should_send": True,
                "reply_message": "你回来啦，刚才我一直在想那个窗口设计。",
            }
            service.think(
                trigger_event=IncomingEvent("web", "default", "我回来了", created_at=t0 + timedelta(minutes=35)),
                now=t0 + timedelta(minutes=35),
            )
            sys_prompt_2 = self.llm.calls[1][0]["content"]
            user_prompt_2 = self.llm.calls[1][-1]["content"]
            self.assertIn("我是氢仔，第二版极客发明家人格。", sys_prompt_2)
            self.assertIn("刚醒来，想看看外面什么情况", user_prompt_2)
            self.assertIn("你在哪座城市？", user_prompt_2)
            self.assertIn("约 35 分钟", user_prompt_2)

    def test_persona_and_status_http_endpoints(self) -> None:
        persona_file = self.root / "persona.md"
        stream_file = self.root / "mind_stream.json"
        app = create_app(
            engine=self.engine,
            llm=self.llm,
            persona_path=persona_file,
            mind_stream_path=stream_file,
        )
        client = TestClient(app)

        saved = client.post("/persona", json={"content": "我是氢仔，桌面常驻版。"}).json()
        self.assertEqual(saved["content"], "我是氢仔，桌面常驻版。")
        self.assertEqual(client.get("/persona").json()["content"], "我是氢仔，桌面常驻版。")

        inbox_res = client.post(
            "/inbox",
            json={"channel": "web", "session_id": "default", "content": "测试一下", "wait": True},
        )
        self.assertEqual(inbox_res.status_code, 200)

        status = client.get("/status").json()
        self.assertIn("mind_stream", status)
        self.assertEqual(len(status["mind_stream"]["thoughts"]), 1)
        self.assertEqual(len(status["mind_stream"]["curiosities"]), 2)
        self.assertIn("src.interfaces.desktop", build_autostart_command(self.root))


if __name__ == "__main__":
    unittest.main()
