"""Offline closed-loop tests for unified think(), vector search, consolidation, and FastAPI."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlmodel import Session

from src.agent.llm import ToolDispatcher, ToolSpec
from src.domain.event import IncomingEvent
from src.domain.hippocampus import cosine_similarity
from src.interfaces.api import create_app
from src.services.living import LivingAgentService
from src.storage.db import create_db_engine, init_db
from src.storage.repositories import HippocampusRepository


class FakeLLMClient:
    """确定性离线 LLM + Embedding 测试替身。"""

    def __init__(self) -> None:
        self.think_calls: list[list[dict[str, Any]]] = []
        self.think_temperatures: list[float | None] = []
        self.scripted_tools: list[tuple[str, dict[str, Any]]] = []
        self.last_tool_results: list[Any] = []
        self.next_decision: dict[str, Any] = {"thought": "", "should_send": False}

    def embed(self, text: str) -> list[float]:
        # 语义向量：[猫/宠物相关, 部署/故障相关, 通用分量]
        cat = 1.0 if any(k in text for k in ("猫", "Alice", "宠物")) else 0.0
        ops = 1.0 if any(k in text for k in ("部署", "故障", "超时")) else 0.0
        return [cat, ops, 0.2]

    def think(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
        tool_dispatcher: ToolDispatcher | None = None,
        *,
        max_steps: int = 5,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        self.think_calls.append(messages)
        self.think_temperatures.append(temperature)
        self.last_tool_results = []
        if tool_dispatcher is not None and self.scripted_tools:
            for name, args in self.scripted_tools[:max_steps]:
                self.last_tool_results.append(tool_dispatcher(name, args))
            self.scripted_tools.clear()
        return dict(self.next_decision)

    def compress(self, topic: str, summary: str, target_max_chars: int) -> str:
        if len(summary) > 35:
            return "2026-01-01 深夜排查部署超时改为缓存。"
        return "部署超时改为本地缓存"


class TestClosedLoop(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "loop.db"
        self.engine = create_db_engine(f"sqlite:///{self.db_path}")
        init_db(self.engine)
        self.llm = FakeLLMClient()

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmpdir.cleanup()

    def test_cosine_similarity_edge_cases(self) -> None:
        self.assertEqual(cosine_similarity([], []), 0.0)
        self.assertEqual(cosine_similarity([1.0], [1.0, 2.0]), 0.0)
        self.assertEqual(cosine_similarity([0.0, 0.0], [1.0, 0.0]), 0.0)
        self.assertAlmostEqual(cosine_similarity([1.0, 0.0], [1.0, 0.0]), 1.0, places=4)

    def test_service_think_recall_and_consolidation(self) -> None:
        t0 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
        with Session(self.engine) as session:
            service = LivingAgentService(session, self.llm)

            # 1) 外部事件通过 save_memory 工具写入一条长记忆（部署故障）
            self.llm.scripted_tools = [
                (
                    "save_memory",
                    {
                        "topic": "部署超时排查",
                        "summary": "2026-01-01 深夜排查部署脚本超时，定位到依赖镜像拉取过慢并切换为本地缓存镜像。",
                        "tags": ["部署", "故障"],
                        "emotion_deltas": {"valence": -0.2, "arousal": 0.3},
                    },
                )
            ]
            self.llm.next_decision = {
                "thought": "记下部署超时原因",
                "emotion_deltas": {"valence": -0.3, "arousal": 0.4},
                "reason": "深夜故障告警",
                "should_send": False,
            }
            ev = service.think(
                trigger_event=IncomingEvent("system", "ops", "部署脚本超时告警", kind="event", tags=["部署"]),
                now=t0,
            )
            self.assertEqual(ev["emotion"]["last_reason"], "深夜故障告警")
            ops_mem_id = self.llm.last_tool_results[0]["memory_id"]

            # 2) 对话事件写入宠物记忆并验证主动回复写入 outbox 与 messages
            self.llm.scripted_tools = [
                (
                    "save_memory",
                    {
                        "topic": "Alice的橘猫",
                        "summary": "2026-01-01 Alice 提到她养了一只叫土豆的橘猫。",
                        "tags": ["Alice", "猫"],
                        "emotion_deltas": {"valence": 0.2},
                    },
                )
            ]
            self.llm.next_decision = {
                "thought": "记住橘猫并回复",
                "emotion_deltas": {"valence": 0.2},
                "reason": "聊到橘猫很开心",
                "should_send": True,
                "reply_message": "记住土豆啦。",
            }
            ev_cat1 = IncomingEvent("web", "s1", "Alice 养了一只橘猫", created_at=t0 + timedelta(minutes=10))
            r1 = service.think(trigger_event=ev_cat1, now=t0 + timedelta(minutes=10))
            self.assertEqual(r1["sent_outbox"]["content"], "记住土豆啦。")

            # 3) 第二轮对话：被动联想 + 主动工具均命中橘猫记忆，温度在 [0.5, 0.85]
            self.llm.scripted_tools = [("recall_memories", {"query": "猫", "limit": 5})]
            self.llm.next_decision = {
                "thought": "回忆起土豆",
                "should_send": True,
                "reply_message": "我记得你的猫。",
            }
            ev_cat2 = IncomingEvent("web", "s1", "还记得那只猫吗", created_at=t0 + timedelta(hours=2))
            r2 = service.think(trigger_event=ev_cat2, now=t0 + timedelta(hours=2))
            self.assertTrue(any(m["topic"] == "Alice的橘猫" for m in r2["recalled"]))
            self.assertTrue(any(m["topic"] == "Alice的橘猫" for m in self.llm.last_tool_results[0]))
            last_temp = self.llm.think_temperatures[-1]
            self.assertIsNotNone(last_temp)
            assert last_temp is not None
            self.assertGreaterEqual(last_temp, 0.5)
            self.assertLessEqual(last_temp, 0.85)
            self.assertIn("当前状态倾向：", self.llm.think_calls[-1][-1]["content"])

            # 4) 推进 30 天后执行两轮巩固缩短（部署故障记忆 retention 跌破 0.4）
            t_round1 = t0 + timedelta(days=30)
            c1 = service.consolidate_memories(now=t_round1, retention_threshold=0.4, min_chars=20)
            self.assertGreaterEqual(c1["compressed_count"], 1)
            ops_mem = HippocampusRepository(session).get_memory(ops_mem_id)
            assert ops_mem is not None
            self.assertFalse(ops_mem.is_minimal(20))

            c2 = service.consolidate_memories(now=t_round1 + timedelta(days=8), retention_threshold=0.4, min_chars=20)
            self.assertGreaterEqual(c2["compressed_count"], 1)
            ops_mem = HippocampusRepository(session).get_memory(ops_mem_id)
            assert ops_mem is not None
            self.assertTrue(ops_mem.is_minimal(20))
            self.assertTrue(ops_mem.embedding)

            # 5) 沉底的极简残影不再进入被动联想，但主动工具(include_minimal=True)可翻查
            passive = HippocampusRepository(session).search_memories(
                self.llm.embed("部署超时"),
                now=t_round1 + timedelta(days=8),
                include_minimal=False,
            )
            active = HippocampusRepository(session).search_memories(
                self.llm.embed("部署超时"),
                now=t_round1 + timedelta(days=8),
                include_minimal=True,
            )
            self.assertFalse(any(m.id == ops_mem_id for m, _ in passive))
            self.assertTrue(any(m.id == ops_mem_id for m, _ in active))

            # 6) status 返回正确统计（ev_cat1/ev_cat2 各存 1 user + 1 assistant）
            status = service.get_status(now=t_round1 + timedelta(days=8))
            self.assertEqual(status["memories"]["total"], 2)
            self.assertEqual(status["message_count"], 4)
            # prompt 不应出现重复连续的同一条 user 消息
            last_prompt = self.llm.think_calls[-1]
            user_contents = [m["content"] for m in last_prompt if m["role"] == "user"]
            self.assertFalse(any("还记得那只猫吗" in c for c in user_contents[:-1]))

    def test_fastapi_endpoints_without_real_key(self) -> None:
        # /status 在未提供 llm 时也可正常工作
        bare_app = create_app(engine=self.engine, llm=None)
        bare_client = TestClient(bare_app)
        resp = bare_client.get("/status")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["memories"]["total"], 0)
        self.assertEqual(resp.json()["message_count"], 0)

        # 旧入口 /chat、/event 已移除
        self.assertEqual(bare_client.post("/chat", json={"message": "hi"}).status_code, 404)
        self.assertEqual(bare_client.post("/event", json={"description": "hi"}).status_code, 404)

        # 注入 FakeLLMClient 跑通统一入口 /inbox(wait=True) -> /consolidate -> /status
        self.llm.scripted_tools = [
            (
                "save_memory",
                {
                    "topic": "项目发布",
                    "summary": "2026-01-01 顺利完成 living-agent 闭环原型发布并验证所有核心接口正常。",
                    "tags": ["发布"],
                },
            )
        ]
        self.llm.next_decision = {
            "thought": "记录发布",
            "emotion_deltas": {"valence": 0.2, "arousal": 0.1},
            "reason": "收到好消息",
            "should_send": True,
            "reply_message": "太好了。",
        }
        client = TestClient(create_app(engine=self.engine, llm=self.llm))
        inbox_resp = client.post(
            "/inbox",
            json={"channel": "web", "session_id": "s1", "content": "项目发布成功", "wait": True},
        )
        self.assertEqual(inbox_resp.status_code, 200)
        self.assertEqual(inbox_resp.json()["result"]["sent_outbox"]["content"], "太好了。")
        self.assertEqual(client.post("/consolidate", json={}).status_code, 200)
        status_resp = client.get("/status")
        self.assertEqual(status_resp.status_code, 200)
        self.assertEqual(status_resp.json()["message_count"], 2)
        self.assertEqual(status_resp.json()["memories"]["total"], 1)


if __name__ == "__main__":
    unittest.main()
