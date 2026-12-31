"""Offline tests for multi-channel Inbox, debounce, heartbeat, think(), proactive gate, Outbox, and WS."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlmodel import Session

from src.agent.llm import ToolDispatcher, ToolSpec, _parse_decision, _parse_json_object
from src.domain.event import EventPriority, IncomingEvent
from src.interfaces.api import create_app
from src.services.living import LivingAgentService
from src.services.mind import MindLoop, should_wake_for_event
from src.storage.db import create_db_engine, init_db
from src.storage.repositories import MessageRepository


class FakeMindLLM:
    def __init__(self) -> None:
        self.think_calls: list[list[dict[str, Any]]] = []
        self.scripted_tools: list[tuple[str, dict[str, Any]]] = []
        self.next_decision: dict[str, Any] = {"thought": "思考中", "should_send": False}
        self.compress_calls = 0

    def embed(self, text: str) -> list[float]:
        cat = 1.0 if any(k in text for k in ("猫", "Alice")) else 0.0
        mail = 1.0 if any(k in text for k in ("邮件", "合同", "账单")) else 0.0
        return [cat, mail, 0.2]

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
        if tool_dispatcher is not None and self.scripted_tools:
            for name, args in self.scripted_tools[:max_steps]:
                tool_dispatcher(name, args)
            self.scripted_tools.clear()
        return dict(self.next_decision)

    def compress(self, topic: str, summary: str, target_max_chars: int) -> str:
        self.compress_calls += 1
        return "极简残影"


class TestAutonomousMind(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "mind.db"
        self.engine = create_db_engine(f"sqlite:///{self.db_path}")
        init_db(self.engine)
        self.llm = FakeMindLLM()

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmpdir.cleanup()

    def test_channel_prefilter(self) -> None:
        # 垃圾邮件、未 @ 群聊、自激事件均不唤醒
        self.assertFalse(should_wake_for_event(IncomingEvent("email", "e1", "广告", metadata={"is_spam": True}))[0])
        self.assertFalse(
            should_wake_for_event(IncomingEvent("qq_group", "g1", "早安", metadata={"is_group": True}))[0]
        )
        self.assertFalse(should_wake_for_event(IncomingEvent("web", "s1", "文件变动", source="self"))[0])
        # 私聊和被 @ 群聊正常唤醒
        self.assertTrue(should_wake_for_event(IncomingEvent("wechat", "alice", "在吗"))[0])
        self.assertTrue(
            should_wake_for_event(
                IncomingEvent("qq_group", "g1", "@我 帮看下", metadata={"is_group": True, "mentioned": True})
            )[0]
        )

    def test_debounce_merges_rapid_messages_and_skips_noise(self) -> None:
        async def _run() -> None:
            loop = MindLoop(self.engine, lambda: self.llm, debounce_seconds=0.05)
            # 未 @ 群聊：仅落流水，0 LLM 调用
            dropped = await loop.submit(
                IncomingEvent("qq_group", "g1", "群友闲聊", metadata={"is_group": True})
            )
            self.assertFalse(dropped["accepted"])
            self.assertEqual(len(self.llm.think_calls), 0)
            with Session(self.engine) as session:
                self.assertEqual(len(MessageRepository(session).list_recent("qq_group:g1")), 1)

            # 微信连发 2 条：防抖合并成 1 次 think 调用
            await loop.submit(IncomingEvent("wechat", "alice", "第一句"))
            await loop.submit(IncomingEvent("wechat", "alice", "第二句"))
            await asyncio.sleep(0.08)
            res = await loop.drain_one()
            self.assertEqual(len(self.llm.think_calls), 1)
            last_user = self.llm.think_calls[0][-1]["content"]
            self.assertIn("第一句\n第二句", last_user)
            self.assertIn("emotion", res)

        asyncio.run(_run())

    def test_cross_channel_memory_external_tool_and_proactive_gate(self) -> None:
        tool_runs: list[str] = []
        ext_tool = ToolSpec(
            name="search_web",
            description="mock 外部工具",
            parameters={"type": "object", "properties": {"q": {"type": "string"}}},
            handler=lambda q: (tool_runs.append(q) or {"hit": q}),
        )
        t_day = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
        t_night = datetime(2026, 3, 1, 23, 30, tzinfo=timezone.utc)

        with Session(self.engine) as session:
            service = LivingAgentService(session, self.llm, external_tools=[ext_tool])

            # 1) 微信对话触发外部工具并保存一条跨渠道全局记忆
            self.llm.scripted_tools = [
                ("search_web", {"q": "橘猫护理"}),
                (
                    "save_memory",
                    {
                        "topic": "Alice的橘猫",
                        "summary": "2026-03-01 Alice 在微信提到家里橘猫叫土豆。",
                        "tags": ["Alice", "猫"],
                    },
                ),
            ]
            self.llm.next_decision = {
                "thought": "记住橘猫（不应自动入库）",
                "should_send": True,
                "reply_message": "记住土豆啦",
            }
            ev_wechat = IncomingEvent(
                channel="wechat",
                session_id="alice",
                sender="Alice",
                content="我猫叫土豆",
                created_at=t_day,
            )
            r1 = service.think(trigger_event=ev_wechat, now=t_day)
            self.assertEqual(tool_runs, ["橘猫护理"])
            self.assertIsNotNone(r1["sent_outbox"])
            self.assertFalse(r1["sent_outbox"]["is_proactive"])
            self.assertEqual(service.hippocampus.list_memories()[0].topic, "Alice的橘猫")

            # 2) 收到邮箱重要合同 -> 跨渠道主动发微信通知（短期 messages 隔离，海马体全局共享）
            self.llm.next_decision = {
                "thought": "重要邮件，主动在微信告知主人",
                "should_send": True,
                "target_channel": "wechat",
                "target_session_id": "owner",
                "reply_message": "你收到一封重要合同邮件",
            }
            ev_email = IncomingEvent(
                channel="email",
                session_id="thread_1",
                sender="boss@example.com",
                content="重要合同请查收",
                kind="event",
                created_at=t_day,
            )
            r2 = service.think(trigger_event=ev_email, now=t_day)
            self.assertIsNotNone(r2["sent_outbox"])
            self.assertTrue(r2["sent_outbox"]["is_proactive"])
            self.assertEqual(r2["sent_outbox"]["channel"], "wechat")
            self.assertEqual(r2["sent_outbox"]["session_id"], "owner")
            # email:thread_1 与 wechat:alice 消息隔离
            self.assertEqual(len(service.messages.list_recent("email:thread_1")), 0)

            # 3) 勿扰时段（23:30）拦截非紧急主动消息
            r_quiet = service.think(trigger_event=ev_email, now=t_night)
            self.assertIsNone(r_quiet["sent_outbox"])
            self.assertEqual(r_quiet["blocked_reason"], "quiet_hours")

            # 4) 冷却期与连续 2 次未回退避
            r_cool = service.think(trigger_event=ev_email, now=t_day + timedelta(hours=1))
            self.assertEqual(r_cool["blocked_reason"], "cooldown")

            r_second = service.think(trigger_event=ev_email, now=t_day + timedelta(hours=5))
            self.assertIsNotNone(r_second["sent_outbox"])

            r_backoff = service.think(trigger_event=ev_email, now=t_day + timedelta(hours=10))
            self.assertIsNone(r_backoff["sent_outbox"])
            self.assertEqual(r_backoff["blocked_reason"], "unanswered_backoff")

            # 5) 用户回复后重置未回退避（显式传入自定义 now 与 outbox 时钟基准对齐）
            service.messages.add_message(
                session_id="wechat:owner",
                role="user",
                content="收到啦谢谢",
                now=t_day + timedelta(hours=10, minutes=1),
            )
            r_reset = service.think(trigger_event=ev_email, now=t_day + timedelta(hours=10, minutes=5))
            self.assertIsNotNone(r_reset["sent_outbox"])

    def test_heartbeat_dirty_prospective_and_sleep_consolidate(self) -> None:
        t0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)
        loop = MindLoop(self.engine, lambda: self.llm, idle_think_minutes=15.0, sleep_hour=3)

        # 无脏数据：0 调度
        self.assertEqual(loop.heartbeat_tick(t0), [])

        # 有脏数据但未满空闲时长：0 调度
        loop.dirty = True
        loop.last_active_at = t0
        self.assertEqual(loop.heartbeat_tick(t0 + timedelta(minutes=10)), [])

        # 满空闲时长：调度 idle_think
        self.assertEqual(loop.heartbeat_tick(t0 + timedelta(minutes=20)), ["idle_think"])
        self.llm.next_decision = {"thought": "整理完成", "should_send": False, "next_check_minutes": 30}
        res = loop.process_one(
            IncomingEvent("web", "default", "空闲内省", kind="internal_think", source="system", priority=EventPriority.IDLE),
            now=t0 + timedelta(minutes=20),
        )
        self.assertFalse(loop.dirty)
        self.assertIsNotNone(loop.next_check_at)
        self.assertEqual(res["next_check_minutes"], 30)

        # 前瞻唤醒到达
        self.assertEqual(loop.heartbeat_tick(t0 + timedelta(minutes=55)), ["prospective_think"])

        # 每日睡眠整理（同一天只触发一次）
        t_sleep = datetime(2026, 3, 3, 3, 5, tzinfo=timezone.utc)
        self.assertEqual(loop.heartbeat_tick(t_sleep), ["sleep_consolidate"])
        self.assertEqual(loop.heartbeat_tick(t_sleep + timedelta(minutes=10)), [])

    def test_http_inbox_think_outbox_ack_and_websocket(self) -> None:
        app = create_app(engine=self.engine, llm=self.llm, enable_background=False)
        client = TestClient(app)

        self.llm.next_decision = {
            "thought": "直接回复",
            "should_send": True,
            "reply_message": "你好，我在呢",
        }
        with client.websocket_connect("/ws") as ws:
            resp = client.post(
                "/inbox",
                json={
                    "channel": "wechat",
                    "session_id": "alice",
                    "sender": "Alice",
                    "content": "在吗",
                    "wait": True,
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["accepted"])
            pushed = ws.receive_json()
            self.assertEqual(pushed["channel"], "wechat")
            self.assertEqual(pushed["content"], "你好，我在呢")

        pending = client.get("/outbox", params={"channel": "wechat"}).json()
        self.assertEqual(len(pending), 1)
        msg_id = pending[0]["id"]

        ack = client.post(f"/outbox/{msg_id}/ack")
        self.assertEqual(ack.status_code, 200)
        self.assertTrue(ack.json()["delivered"])
        self.assertEqual(client.get("/outbox").json(), [])

        self.llm.next_decision = {"thought": "idle", "should_send": False}
        think_resp = client.post("/think")
        self.assertEqual(think_resp.status_code, 200)
        self.assertEqual(client.get("/status").json()["pending_outbox_count"], 0)

    def test_parse_json_object_extracts_from_prose(self) -> None:
        raw = '好的，决策如下：{"thought": "ok", "should_send": true} 以上。'
        self.assertEqual(_parse_json_object(raw), {"thought": "ok", "should_send": True})

    def test_heartbeat_dedupes_idle_think_and_worker_survives_exception(self) -> None:
        t0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)
        loop = MindLoop(self.engine, lambda: self.llm, idle_think_minutes=15.0, sleep_hour=3)
        loop.dirty = True
        loop.last_active_at = t0
        self.assertEqual(loop.heartbeat_tick(t0 + timedelta(minutes=20)), ["idle_think"])
        # 入队后 dirty 已清，后续心跳不再重复塞 idle_think
        self.assertEqual(loop.heartbeat_tick(t0 + timedelta(minutes=21)), [])

        # worker 遇到单次异常不应退出，应继续消费后续事件
        class FlakyLLM(FakeMindLLM):
            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            def think(self, messages, tools=None, tool_dispatcher=None, *, max_steps=5, temperature=None):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("transient LLM outage")
                return {"thought": "recovered", "should_send": False}

        flaky = FlakyLLM()

        async def _run() -> None:
            wloop = MindLoop(self.engine, lambda: flaky, debounce_seconds=0.0)
            await wloop.start()
            try:
                with self.assertLogs("src.services.mind", level="ERROR"):
                    await wloop.submit(IncomingEvent("web", "s1", "boom"))
                    await wloop.submit(IncomingEvent("web", "s1", "after boom"))
                    await asyncio.wait_for(wloop._queue.join(), timeout=2.0)  # type: ignore[union-attr]
            finally:
                await wloop.stop()

        asyncio.run(_run())
        self.assertEqual(flaky.calls, 2)

    def test_process_one_does_not_duplicate_user_message_in_prompt(self) -> None:
        loop = MindLoop(self.engine, lambda: self.llm, debounce_seconds=0.0)
        loop.process_one(IncomingEvent("wechat", "alice", "唯一的一句话"))
        prompt = self.llm.think_calls[-1]
        matches = [m for m in prompt if m["role"] == "user" and "唯一的一句话" in m["content"]]
        self.assertEqual(len(matches), 1)

    def test_parse_decision_fallback_for_plain_text(self) -> None:
        self.assertEqual(_parse_decision(""), {})
        self.assertEqual(
            _parse_decision('{"thought": "ok", "should_send": false}'),
            {"thought": "ok", "should_send": False},
        )
        self.assertEqual(
            _parse_decision("好的，以后我就叫氢仔啦！"),
            {"thought": "", "should_send": True, "reply_message": "好的，以后我就叫氢仔啦！"},
        )

    def test_target_normalization_prevents_duplicate_prefix_and_false_cooldown(self) -> None:
        # 在夜间静默时段（01:00 UTC）验证：即使模型把 target_channel/target_session_id 误填为带冒号的格式，
        # 也应规范化回原会话并作为直接回复正常发出，不生成 web:default:default 且不被静默门控拦截。
        t_night = datetime(2026, 3, 2, 1, 0, tzinfo=timezone.utc)
        with Session(self.engine) as session:
            service = LivingAgentService(session, self.llm)

            # 场景 1：模型把 target_channel 误填为 "web:default"，target_session_id 留空
            self.llm.next_decision = {
                "thought": "回复",
                "should_send": True,
                "target_channel": "web:default",
                "target_session_id": "",
                "reply_message": "第一句正常回复",
            }
            r1 = service.think(
                trigger_event=IncomingEvent("web", "default", "你好", created_at=t_night),
                now=t_night,
            )
            self.assertEqual(r1["blocked_reason"], "")
            assert r1["sent_outbox"] is not None
            self.assertEqual(r1["sent_outbox"]["channel"], "web")
            self.assertEqual(r1["sent_outbox"]["session_id"], "default")
            self.assertFalse(r1["sent_outbox"]["is_proactive"])

            # 场景 2：模型把 target_session_id 误填为 "web:default"
            self.llm.next_decision = {
                "thought": "继续回复",
                "should_send": True,
                "target_channel": "web",
                "target_session_id": "web:default",
                "reply_message": "第二句正常回复",
            }
            r2 = service.think(
                trigger_event=IncomingEvent("web", "default", "叫你氢仔可以吗", created_at=t_night + timedelta(minutes=1)),
                now=t_night + timedelta(minutes=1),
            )
            self.assertEqual(r2["blocked_reason"], "")
            assert r2["sent_outbox"] is not None
            self.assertEqual(r2["sent_outbox"]["channel"], "web")
            self.assertEqual(r2["sent_outbox"]["session_id"], "default")
            self.assertFalse(r2["sent_outbox"]["is_proactive"])

            sessions = MessageRepository(session).list_sessions()
            self.assertEqual([s["scoped_session_id"] for s in sessions], ["web:default"])

    def test_run_serial_marks_dirty_and_schedules_idle_think_to_active_session(self) -> None:
        t0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)
        loop = MindLoop(self.engine, lambda: self.llm, idle_think_minutes=10.0)
        asyncio.run(loop.run_serial(IncomingEvent("web", "room-1", "同步聊天消息", created_at=t0), now=t0))
        self.assertTrue(loop.dirty)
        self.assertEqual(loop.last_active_target, ("web", "room-1"))

        scheduled = loop.heartbeat_tick(t0 + timedelta(minutes=12))
        self.assertEqual(scheduled, ["idle_think"])
        assert loop._queue is not None
        _, _, queued_ev = loop._queue.get_nowait()
        self.assertEqual(queued_ev.channel, "web")
        self.assertEqual(queued_ev.session_id, "room-1")

    def test_spontaneous_wander_impulse_respects_curiosity_night_and_budget(self) -> None:
        import random
        from src.agent.persona import MindStreamStore

        stream = MindStreamStore(self.root_stream if hasattr(self, "root_stream") else self.db_path.parent / "ms.json")
        stream.record(
            thought="刚读完论文",
            curiosities=["问题1", "问题2", "问题3"],
            now=datetime(2026, 3, 2, 9, 0, tzinfo=timezone.utc),
        )
        loop = MindLoop(
            self.engine,
            lambda: self.llm,
            daily_wander_budget=2,
            rng=random.Random(42),
            mind_stream_store=stream,
        )

        # 睡眠时段（02:00–07:00，例如 02:30 起）不累积也不触发
        t_night = datetime(2026, 3, 2, 2, 30, tzinfo=timezone.utc)
        self.assertEqual(loop.heartbeat_tick(t_night), [])
        self.assertEqual(loop.heartbeat_tick(t_night + timedelta(hours=2)), [])
        self.assertEqual(loop.wander_impulse, 0.0)

        # 白天（10:00 起）建立基线，经过 80 分钟有 3 个好奇心应自然触发 1 次 spontaneous_think
        t_day = datetime(2026, 3, 3, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(loop.heartbeat_tick(t_day), [])
        self.assertEqual(loop.heartbeat_tick(t_day + timedelta(minutes=80)), ["spontaneous_think"])
        self.assertEqual(loop.wander_count_today, 1)

        # 再过 120 分钟触发第 2 次，达到每日预算上限 2 次后不再触发第 3 次
        self.assertEqual(loop.heartbeat_tick(t_day + timedelta(minutes=200)), ["spontaneous_think"])
        self.assertEqual(loop.wander_count_today, 2)
        self.assertEqual(loop.heartbeat_tick(t_day + timedelta(minutes=400)), [])

    def test_dynamic_idle_delay_varies_without_fixed_minutes(self) -> None:
        import random

        loop = MindLoop(
            self.engine,
            lambda: self.llm,
            idle_think_minutes=None,
            idle_think_range=(0.5, 20.0),
            rng=random.Random(7),
        )
        samples = [loop._sample_idle_delay() for _ in range(5)]
        self.assertTrue(all(0.5 <= v <= 20.0 for v in samples))
        self.assertGreater(len(set(samples)), 1)

    def test_send_message_tool_delivers_immediately_and_continues_working(self) -> None:
        t0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)
        work_steps: list[str] = []
        pushed_live: list[dict[str, Any]] = []

        ext_tool = ToolSpec(
            name="create_branch",
            description="mock 建分支写代码工具",
            parameters={"type": "object", "properties": {"name": {"type": "string"}}},
            handler=lambda name: (work_steps.append(name) or {"ok": True, "branch": name}),
        )

        with Session(self.engine) as session:
            service = LivingAgentService(session, self.llm, external_tools=[ext_tool])
            self.llm.scripted_tools = [
                ("send_message", {"content": "行，我现在就开分支写。"}),
                ("create_branch", {"name": "feat/pi-worker"}),
                ("send_message", {"content": "搞定了，feat/pi-worker 分支和 MR 已提交。"}),
            ]
            self.llm.next_decision = {
                "thought": "活干完也报备完了，自然收工",
                "should_send": False,
            }
            res = service.think(
                trigger_event=IncomingEvent("web", "default", "帮我对接 pi 并提 MR", created_at=t0),
                now=t0,
                on_outbox=pushed_live.append,
            )

            self.assertEqual(work_steps, ["feat/pi-worker"])
            self.assertEqual(len(pushed_live), 2)
            self.assertEqual(pushed_live[0]["content"], "行，我现在就开分支写。")
            self.assertEqual(pushed_live[1]["content"], "搞定了，feat/pi-worker 分支和 MR 已提交。")
            self.assertEqual(len(res["tool_sent_outboxes"]), 2)
            self.assertIsNone(res["sent_outbox"])
            msgs = MessageRepository(session).list_recent("web:default", limit=10)
            self.assertEqual(
                [m.content for m in msgs if m.role == "assistant"],
                ["行，我现在就开分支写。", "搞定了，feat/pi-worker 分支和 MR 已提交。"],
            )

    def test_session_target_routing_prevents_crosstalk_and_agent_hijack(self) -> None:
        t0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)

        async def _run() -> None:
            loop = MindLoop(self.engine, lambda: self.llm, debounce_seconds=0.5, idle_think_minutes=0.5)
            loop.last_active_target = ("web", "room-old")
            loop.dirty = True
            loop.last_active_at = t0 - timedelta(minutes=5)

            # 1) submit() 切到新会话 room-new 时立刻更新 last_active_target，且防抖/持锁期间心跳不抢跑
            await loop.submit(IncomingEvent("web", "room-new", "新会话消息", created_at=t0))
            self.assertEqual(loop.last_active_target, ("web", "room-new"))
            self.assertEqual(loop.heartbeat_tick(t0 + timedelta(minutes=5)), [])

            # 取消防抖并持锁模拟思考中，心跳仍不应抢跑入队
            for _, h in loop._debounce_buf.values():
                h.cancel()
            loop._debounce_buf.clear()
            _, lock = loop._ensure_loop_primitives()
            async with lock:
                self.assertEqual(loop.heartbeat_tick(t0 + timedelta(minutes=5)), [])

            # 2) worker (channel="agent") 回调不得覆盖 last_active_target，且回复应回到 room-new
            self.llm.next_decision = {
                "thought": "汇报任务完成",
                "should_send": True,
                "reply_message": "job #7 改完了",
            }
            res = loop.process_one(
                IncomingEvent(
                    channel="agent",
                    session_id="claude:7",
                    sender="claude",
                    content="claude 刚把任务改完了",
                    kind="event",
                    source="external",
                    created_at=t0 + timedelta(minutes=1),
                ),
                now=t0 + timedelta(minutes=1),
            )
            self.assertEqual(loop.last_active_target, ("web", "room-new"))
            assert res["sent_outbox"] is not None
            self.assertEqual(res["sent_outbox"]["channel"], "web")
            self.assertEqual(res["sent_outbox"]["session_id"], "room-new")

            # 3) 重启重建 MindLoop 时应从数据库恢复最近的用户会话（忽略 agent: 会话）
            with Session(self.engine) as session:
                MessageRepository(session).add_message(
                    session_id="agent:claude:7", role="assistant", content="旧子代理消息", now=t0 + timedelta(minutes=2)
                )
            restarted = MindLoop(self.engine, lambda: self.llm)
            self.assertEqual(restarted.last_active_target, ("web", "room-new"))

            # 4) 手动 /think 也应作用于 last_active_target 而不是写死 web:default
            app = create_app(engine=self.engine, llm=self.llm, enable_background=False)
            self.llm.next_decision = {
                "thought": "手动内省",
                "should_send": True,
                "reply_message": "内省结果",
            }
            client = TestClient(app)
            think_resp = client.post("/think")
            self.assertEqual(think_resp.status_code, 200)
            sent = think_resp.json()["sent_outbox"]
            self.assertEqual((sent["channel"], sent["session_id"]), ("web", "room-new"))

        asyncio.run(_run())

    def test_embed_failure_degrades_gracefully_and_think_error_broadcasts_mind_error(self) -> None:
        class BrokenEmbedLLM(FakeMindLLM):
            def embed(self, text: str) -> list[float]:
                raise RuntimeError("embedding_timeout")

        broken_emb = BrokenEmbedLLM()
        broken_emb.next_decision = {"thought": "正常回复", "should_send": True, "reply_message": "收到了"}
        with Session(self.engine) as session:
            svc = LivingAgentService(session, broken_emb)
            res = svc.think(trigger_event=IncomingEvent("web", "s1", "发不了截图怎么办"))
            self.assertIsNotNone(res["sent_outbox"])
            self.assertEqual(res["sent_outbox"]["content"], "收到了")
            msgs = MessageRepository(session).list_recent("web:s1")
            self.assertEqual([m.role for m in msgs], ["user", "assistant"])

        class BrokenThinkLLM(FakeMindLLM):
            def think(self, messages, tools=None, tool_dispatcher=None, *, max_steps=5, temperature=None):
                raise RuntimeError("llm_502_bad_gateway")

        async def _run_err() -> None:
            loop = MindLoop(self.engine, lambda: BrokenThinkLLM(), debounce_seconds=0.0, max_retries=0)
            q = loop.subscribe_outbox(include_status=True)
            await loop.submit(IncomingEvent("web", "s2", "还在吗"))
            with self.assertRaisesRegex(RuntimeError, "llm_502_bad_gateway"):
                await loop.drain_one()
            await asyncio.sleep(0)
            events: list[dict[str, Any]] = []
            while not q.empty():
                events.append(q.get_nowait())
            err_events = [e for e in events if e.get("type") == "mind_error"]
            self.assertEqual(len(err_events), 1)
            self.assertIn("llm_502_bad_gateway", err_events[0]["error"])
            with Session(self.engine) as session:
                msgs = MessageRepository(session).list_recent("web:s2")
                self.assertEqual([m.content for m in msgs], ["还在吗"])

        asyncio.run(_run_err())

    def test_durable_inbox_recovers_on_restart_and_retries_without_duplicate_user_msg(self) -> None:
        from src.storage.repositories import InboxRepository

        class RetryThenOkLLM(FakeMindLLM):
            def __init__(self) -> None:
                super().__init__()
                self.tries = 0

            def think(self, messages, tools=None, tool_dispatcher=None, *, max_steps=5, temperature=None):
                self.tries += 1
                if self.tries == 1:
                    raise RuntimeError("transient_502")
                return {"thought": "重试成功", "should_send": True, "reply_message": "重试后回复成功"}

        async def _run() -> None:
            # 1) 提交进持久化邮箱，模拟未消费前直接「重启」：新 MindLoop.recover_pending_inbox() 应自动捞回
            loop1 = MindLoop(self.engine, lambda: self.llm, debounce_seconds=1.0)
            await loop1.submit(IncomingEvent("web", "dur1", "第一句"))
            await loop1.submit(IncomingEvent("web", "dur1", "第二句"))
            await loop1.stop()  # 模拟防抖期重启，内存队列清空但 SQLite 已有合并后的 pending 记录

            retry_llm = RetryThenOkLLM()
            loop2 = MindLoop(
                self.engine,
                lambda: retry_llm,
                debounce_seconds=0.0,
                max_retries=2,
                retry_delays=(0.01, 0.02),
            )
            recovered = loop2.recover_pending_inbox()
            self.assertEqual(recovered, 1)

            # 第 1 次消费报错 -> 自动退避重入队
            with self.assertRaisesRegex(RuntimeError, "transient_502"):
                await loop2.drain_one()
            await asyncio.sleep(0.03)

            # 第 2 次重试成功 -> 状态变为 done，且用户消息不重复落库
            res = await loop2.drain_one()
            self.assertEqual(res["sent_outbox"]["content"], "重试后回复成功")
            with Session(self.engine) as session:
                self.assertEqual(InboxRepository(session).recover_pending(), [])
                msgs = MessageRepository(session).list_recent("web:dur1")
                user_msgs = [m.content for m in msgs if m.role == "user"]
                self.assertEqual(user_msgs, ["第一句\n第二句"])

        asyncio.run(_run())

    def test_live_thinking_steps_broadcast_in_mind_status(self) -> None:
        class StepLLM(FakeMindLLM):
            def think(self, messages, tools=None, tool_dispatcher=None, *, max_steps=5, temperature=None, on_step=None):
                if on_step is not None:
                    on_step({"kind": "tool", "name": "read_project_file", "args": {"path": "src/interfaces/api.py"}})
                    on_step({"kind": "thought", "text": "找到入口了，准备回复"})
                return {"thought": "找到入口了", "should_send": True, "reply_message": "看完了"}

        async def _run() -> None:
            loop = MindLoop(self.engine, lambda: StepLLM(), debounce_seconds=0.0)
            q = loop.subscribe_outbox(include_status=True)
            await loop.run_serial(IncomingEvent("web", "live1", "帮我看看 api.py"))
            await asyncio.sleep(0)
            statuses: list[dict[str, Any]] = []
            while not q.empty():
                item = q.get_nowait()
                if item.get("type") == "mind_status":
                    statuses.append(item)
            step_texts = [s["text"] for st in statuses for s in st.get("steps", [])]
            self.assertTrue(any("阅读项目源码：src/interfaces/api.py" in t for t in step_texts))
            self.assertTrue(any("找到入口了，准备回复" in t for t in step_texts))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
