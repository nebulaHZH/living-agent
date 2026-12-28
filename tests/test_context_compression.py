"""Offline tests for session sliding-window archiving and in-turn tool context compression."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlmodel import Session

from src.agent.llm import OpenAILLMClient, ToolDispatcher, ToolSpec
from src.domain.event import IncomingEvent
from src.services.living import LivingAgentService
from src.services.mind import MindLoop
from src.storage.db import create_db_engine, init_db
from src.storage.repositories import HippocampusRepository, MessageRepository


class ArchiveFakeLLM:
    """支持 summarize_context 且可按需模拟异常的离线测试替身。"""

    def __init__(self) -> None:
        self.next_summary: dict[str, Any] = {
            "topic": "过程性闲聊归档",
            "summary": "2026-03-02 用户与氢仔做了几句日常寒暄。",
            "tags": ["日常"],
            "importance": "low",
            "emotion_deltas": {"valence": 0.05},
        }
        self.fail_summarize = False
        self.summarize_calls: list[tuple[str, list[dict[str, str]]]] = []
        self.next_decision: dict[str, Any] = {
            "thought": "正常回复",
            "should_send": True,
            "reply_message": "收到",
        }

    def embed(self, text: str) -> list[float]:
        return [1.0, 0.2, 0.1]

    def think(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
        tool_dispatcher: ToolDispatcher | None = None,
        *,
        max_steps: int = 8,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        return dict(self.next_decision)

    def compress(self, topic: str, summary: str, target_max_chars: int) -> str:
        return summary[:target_max_chars]

    def summarize_context(self, session_id: str, messages: list[dict[str, str]]) -> dict[str, Any]:
        self.summarize_calls.append((session_id, list(messages)))
        if self.fail_summarize:
            raise RuntimeError("llm_summary_failed")
        return dict(self.next_summary)


class TestContextCompression(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "compress.db"
        self.engine = create_db_engine(f"sqlite:///{self.db_path}")
        init_db(self.engine)
        self.llm = ArchiveFakeLLM()

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmpdir.cleanup()

    def test_archive_session_overflow_tiers_and_deletes_old_messages(self) -> None:
        t0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)
        with Session(self.engine) as session:
            msg_repo = MessageRepository(session)
            for i in range(6):
                msg_repo.add_message(
                    session_id="web:default",
                    role="user" if i % 2 == 0 else "assistant",
                    content=f"消息-{i}",
                    now=t0 + timedelta(minutes=i),
                )

            service = LivingAgentService(session, self.llm)

            # 1) 低重要度归档：写入低留存+极短半衰期记忆，并附带 context_archive 标签，随后删除旧消息
            res_low = service.archive_session_overflow("web:default", keep_recent=4, min_overflow=2, now=t0)
            self.assertTrue(res_low["archived"])
            self.assertEqual(res_low["deleted_count"], 2)
            self.assertEqual(res_low["importance"], "low")
            self.assertEqual(res_low["half_life_days"], 1.5)

            remaining = msg_repo.list_recent("web:default", limit=20)
            self.assertEqual([m.content for m in remaining], ["消息-2", "消息-3", "消息-4", "消息-5"])

            mem_low = HippocampusRepository(session).get_memory(res_low["memory_id"])
            assert mem_low is not None
            self.assertEqual(mem_low.retention, 0.55)
            self.assertEqual(mem_low.half_life_days, 1.5)
            self.assertIn("context_archive", mem_low.tags)

            # 2) 高重要度归档：写入正常留存度与 14 天半衰期
            self.llm.next_summary = {
                "topic": "论文核心结论",
                "summary": "2026-03-02 确定 MBEC 论文使用 2.5D 混合归一化 UNet++。",
                "tags": ["论文", "MBEC"],
                "importance": "high",
                "emotion_deltas": {"valence": 0.2},
            }
            res_high = service.archive_session_overflow("web:default", keep_recent=2, min_overflow=2, now=t0)
            self.assertTrue(res_high["archived"])
            self.assertEqual(res_high["deleted_count"], 2)
            self.assertEqual(res_high["importance"], "high")
            self.assertEqual(res_high["half_life_days"], 14.0)

            mem_high = HippocampusRepository(session).get_memory(res_high["memory_id"])
            assert mem_high is not None
            self.assertEqual(mem_high.retention, 0.8)
            self.assertEqual(mem_high.half_life_days, 14.0)
            self.assertNotIn("context_archive", mem_high.tags)

            # 3) 归档总结失败时，绝不删除旧工作记忆
            self.llm.fail_summarize = True
            with self.assertRaises(RuntimeError):
                service.archive_session_overflow("web:default", keep_recent=1, min_overflow=1, now=t0)
            still_there = msg_repo.list_recent("web:default", limit=20)
            self.assertEqual([m.content for m in still_there], ["消息-4", "消息-5"])

    def test_mind_loop_async_overflow_archive_and_idle_fallback(self) -> None:
        t0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)
        loop = MindLoop(
            self.engine,
            lambda: self.llm,
            debounce_seconds=0.0,
            history_limit=4,
            archive_min_overflow=2,
        )

        async def _run() -> None:
            await loop.start()
            try:
                # 连续 3 轮对话 = 6 条消息（达到 history_limit 4 + archive_min_overflow 2）
                for idx in range(3):
                    await loop.submit(
                        IncomingEvent(
                            "web",
                            "default",
                            f"第{idx}轮提问",
                            created_at=t0 + timedelta(minutes=idx),
                        )
                    )
                await asyncio.wait_for(loop._queue.join(), timeout=3.0)  # type: ignore[union-attr]
            finally:
                await loop.stop()

        asyncio.run(_run())

        with Session(self.engine) as session:
            # 后台已自动归档并清理至保留最近 4 条，海马体中新增 1 条归档记忆
            self.assertEqual(MessageRepository(session).count_messages("web:default"), 4)
            self.assertEqual(len(HippocampusRepository(session).list_memories()), 1)

        # 再写入 1 条溢出消息（总数 5 < 4+2，未达异步阈值），验证 idle_think 兜底归档
        with Session(self.engine) as session:
            MessageRepository(session).add_message(
                session_id="web:default",
                role="user",
                content="零星溢出消息",
                now=t0 + timedelta(minutes=10),
            )
        idle_res = loop.process_one(
            IncomingEvent(
                "web",
                "default",
                "空闲内省",
                kind="internal_think",
                source="system",
                created_at=t0 + timedelta(minutes=30),
            )
        )
        self.assertEqual(idle_res["archived"]["archived_count"], 1)
        with Session(self.engine) as session:
            self.assertEqual(MessageRepository(session).count_messages("web:default"), 4)
            self.assertEqual(len(HippocampusRepository(session).list_memories()), 2)

    def test_in_turn_tool_context_compaction_keeps_recent_two_turns(self) -> None:
        client = OpenAILLMClient.__new__(OpenAILLMClient)
        client.model = "mock-model"
        client.max_context_chars = 1000
        client.keep_recent_tool_turns = 2

        captured_calls: list[list[dict[str, Any]]] = []

        class _FakeCompletions:
            def create(self, **kwargs: Any) -> Any:
                captured_calls.append(kwargs["messages"])
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="已提炼前序工具要点：论文共15页。"))]
                )

        client._client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))  # type: ignore[assignment]

        base = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "请分析论文"},
        ]
        convo = list(base)
        for step in range(3):
            convo.append(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"call_{step}",
                            "type": "function",
                            "function": {"name": "sandbox_read_file", "arguments": "{}"},
                        }
                    ],
                }
            )
            convo.append(
                {
                    "role": "tool",
                    "tool_call_id": f"call_{step}",
                    "content": f"step-{step}-" + ("A" * 600),
                }
            )

        compacted = client._compact_tool_history(convo, base_len=len(base))
        self.assertEqual(len(captured_calls), 1)
        # 保留 base(2) + 摘要消息(1) + 最近 2 轮工具调用(4) = 7 条
        self.assertEqual(len(compacted), 7)
        self.assertIn("前序工具调用压缩摘要", compacted[2]["content"])
        self.assertEqual(compacted[3]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(compacted[5]["tool_calls"][0]["id"], "call_2")


if __name__ == "__main__":
    unittest.main()
