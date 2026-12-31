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

    def test_shared_notes_sandbox_preview_delete_and_energy_guard(self) -> None:
        from src.agent.sandbox import DockerSandbox

        stream_file = self.root / "mind_stream.json"
        sb_dir = self.root / "sandbox"
        sb = DockerSandbox(root_dir=sb_dir)
        sb.write_file("notes/todo.md", "# 今日计划\n- 写单测\n")

        app = create_app(
            engine=self.engine,
            llm=self.llm,
            sandbox=sb,
            mind_stream_path=stream_file,
        )
        client = TestClient(app)

        # 1) 便利贴 HTTP CRUD（待办 + 常驻）
        r_todo = client.post("/notes", json={"text": "整理 selfcheck 脚本", "kind": "todo"})
        r_routine = client.post("/notes", json={"text": "每天逛 HN 挑 1 条聊", "kind": "routine"})
        self.assertEqual(r_todo.status_code, 200)
        self.assertEqual(r_routine.status_code, 200)
        todo_id = r_todo.json()["id"]
        routine_id = r_routine.json()["id"]

        # 待办可勾选完成；常驻保持未完成
        self.assertTrue(client.patch(f"/notes/{todo_id}", json={"done": True}).json()["done"])
        self.assertFalse(client.patch(f"/notes/{routine_id}", json={"done": True}).json()["done"])
        self.assertEqual(len(client.get("/status").json()["mind_stream"]["notes"]), 2)

        # 删除待办后仅剩常驻
        self.assertEqual(client.delete(f"/notes/{todo_id}").status_code, 200)
        self.assertEqual(len(client.get("/notes").json()), 1)

        # 2) 沙箱预览与删除（含空父目录清理）
        prev = client.get("/sandbox/preview", params={"path": "notes/todo.md"})
        self.assertEqual(prev.status_code, 200)
        self.assertIn("今日计划", prev.json()["content"])
        self.assertEqual(client.delete("/sandbox/file", params={"path": "notes/todo.md"}).status_code, 200)
        self.assertEqual(client.get("/sandbox/files").json(), [])

        # 3) 后台 spontaneous_think 不会扣穿 energy，且常驻便利贴会注入上下文
        t0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)
        self.llm.next_decision = {
            "thought": "看看常驻提醒",
            "emotion_deltas": {"energy": -0.3},
            "should_send": False,
        }
        with Session(self.engine) as session:
            svc = LivingAgentService(session, self.llm, mind_stream_store=MindStreamStore(stream_file))
            before_energy = svc.amygdala.get_or_create_emotion_state().energy
            svc.think(
                trigger_event=IncomingEvent("web", "default", "空闲起念", kind="spontaneous_think", source="system", created_at=t0),
                now=t0,
            )
            after_energy = svc.amygdala.get_or_create_emotion_state().energy
            self.assertGreaterEqual(after_energy, before_energy)
            self.assertIn("每天逛 HN 挑 1 条聊", self.llm.calls[-1][-1]["content"])

    def test_token_metabolism_feed_rewards_config_and_hungry_notice(self) -> None:
        from src.services.mind import MindLoop

        stream_file = self.root / "mind_stream.json"
        app = create_app(engine=self.engine, llm=self.llm, mind_stream_path=stream_file)
        client = TestClient(app)

        # 1) 在 /settings 里配置每日预算与喊饿阈值
        saved = client.post(
            "/settings",
            json={"daily_token_budget": 100_000, "hungry_threshold_pct": 25},
        ).json()
        self.assertEqual(saved["daily_token_budget"], 100_000)
        self.assertEqual(saved["hungry_threshold_pct"], 25)

        # 2) 完成一条待办自动奖励 +50K 口粮；手动投喂再加 +200K
        note = client.post("/notes", json={"text": "修 bug", "kind": "todo"}).json()
        client.patch(f"/notes/{note['id']}", json={"done": True})
        status1 = client.get("/status").json()
        self.assertEqual(status1["metabolism"]["bonus_tokens"], 50_000)

        fed = client.post("/metabolism/feed", json={"tokens": 200_000}).json()
        self.assertEqual(fed["total_budget"], 350_000)

        # 3) 消耗超过阈值时入队一次「饿了」通知且不中断活动
        store = MindStreamStore(stream_file)
        store.consume_tokens(300_000)  # 剩 50K / 350K = 14.3% <= 25% (hungry)

        class UsageLLM(type(self.llm)):  # type: ignore[misc]
            def pop_token_usage(self) -> int:
                return 1_000

        usage_llm = UsageLLM()
        loop = MindLoop(self.engine, lambda: usage_llm, mind_stream_store=store, quiet_hours=(0, 0))
        res = loop.process_one(IncomingEvent("web", "default", "聊聊"))
        self.assertEqual(res["metabolism"]["status"], "hungry")
        assert loop._queue is not None
        self.assertFalse(loop._queue.empty())
        _, _, queued = loop._queue.get_nowait()
        self.assertTrue(queued.metadata.get("hungry_notify"))


if __name__ == "__main__":
    unittest.main()
