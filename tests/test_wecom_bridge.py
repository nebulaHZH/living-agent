"""企业微信长连接桥接脚本的离线单测：websocket 与 HTTP 全部使用假对象，不联网。"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.agent.llm import LLMConfigStore
from src.agent.sandbox import DockerSandbox
from src.interfaces.api import create_app
from src.interfaces.wecom_bridge import (
    BridgeConfig,
    ConnOptions,
    WecomBridge,
    build_reply_frame,
    compute_backoff,
    generate_req_id,
    load_config,
    parse_inbound_frame,
    remember_req_id,
    start_wecom_bridge,
    stop_wecom_bridge,
)
from src.services.mind import MindLoop
from src.services.watcher import SandboxWatcher
from src.storage.db import create_db_engine, init_db

CALLBACK_REQ_ID = "aibot_msg_callback_1700000000000_abcdef12"


def _callback(text: str = "你好", *, chattype: str = "single", chatid: str | None = None) -> dict[str, object]:
    body: dict[str, object] = {
        "msgid": "m1",
        "aibotid": "bot1",
        "chattype": chattype,
        "from": {"userid": "u1"},
        "msgtype": "text",
        "text": {"content": text},
    }
    if chatid is not None:
        body["chatid"] = chatid
    return {"cmd": "aibot_msg_callback", "headers": {"req_id": CALLBACK_REQ_ID}, "body": body}


class TestPureFunctions(unittest.TestCase):
    def test_generate_req_id_format(self) -> None:
        self.assertEqual(generate_req_id("stream", 1700000000000, "deadbeef"), "stream_1700000000000_deadbeef")
        self.assertRegex(generate_req_id("ping"), r"^ping_\d{13}_[0-9a-f]{8}$")

    def test_parse_inbound_single_text(self) -> None:
        msg = parse_inbound_frame(_callback())
        assert msg is not None
        self.assertEqual(
            (msg.req_id, msg.session_id, msg.sender, msg.content, msg.chattype),
            (CALLBACK_REQ_ID, "u1", "u1", "你好", "single"),
        )

    def test_parse_inbound_group_uses_chatid(self) -> None:
        msg = parse_inbound_frame(_callback(chattype="group", chatid="room9"))
        assert msg is not None
        self.assertEqual((msg.session_id, msg.sender), ("room9", "u1"))

    def test_parse_inbound_ignores_other_frames(self) -> None:
        image = _callback()
        _obj_body = image["body"]
        assert isinstance(_obj_body, dict)
        _obj_body["msgtype"] = "image"
        no_req = _callback()
        no_req["headers"] = {}
        self.assertIsNone(parse_inbound_frame(image))
        self.assertIsNone(parse_inbound_frame(no_req))
        self.assertIsNone(parse_inbound_frame(_callback("   ")))
        self.assertIsNone(parse_inbound_frame({"cmd": "aibot_event_callback", "headers": {"req_id": "x"}, "body": {}}))
        self.assertIsNone(parse_inbound_frame({"headers": {"req_id": "x"}, "errcode": 0}))

    def test_build_reply_frame_passes_req_id_through(self) -> None:
        frame = build_reply_frame("rid_1", "hi")
        self.assertEqual(
            frame,
            {
                "cmd": "aibot_respond_msg",
                "headers": {"req_id": "rid_1"},
                "body": {"msgtype": "text", "text": {"content": "hi"}},
            },
        )

    def test_build_reply_frame_truncates_to_byte_limit(self) -> None:
        frame = build_reply_frame("rid", "中" * 10000)
        body = frame["body"]
        assert isinstance(body, dict)
        text = body["text"]
        assert isinstance(text, dict)
        content = text["content"]
        assert isinstance(content, str)
        self.assertLessEqual(len(content.encode("utf-8")), 20480)
        self.assertEqual(content, "中" * 6826)  # 6826 * 3 = 20478，不会切出半个字

    def test_remember_req_id_evicts_oldest(self) -> None:
        table: OrderedDict[str, str] = OrderedDict()
        for i in range(5):
            remember_req_id(table, f"s{i}", f"r{i}", 3)
        self.assertEqual(list(table), ["s2", "s3", "s4"])

    def test_remember_req_id_refresh_moves_to_newest(self) -> None:
        table: OrderedDict[str, str] = OrderedDict()
        for key in ("a", "b", "c"):
            remember_req_id(table, key, "r_" + key, 3)
        remember_req_id(table, "a", "r_new", 3)
        remember_req_id(table, "d", "r_d", 3)
        self.assertEqual(list(table), ["c", "a", "d"])
        self.assertEqual(table["a"], "r_new")

    def test_compute_backoff_doubles_up_to_cap(self) -> None:
        self.assertEqual([compute_backoff(n) for n in range(1, 9)], [1, 2, 4, 8, 16, 30, 30, 30])
        self.assertEqual(compute_backoff(100000), 30)
        self.assertEqual(compute_backoff(3, base=0.5, cap=10), 2.0)

    def test_load_config(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            load_config({})
        self.assertIn("WECOM_BOT_ID", str(ctx.exception))
        self.assertIn("WECOM_BOT_SECRET", str(ctx.exception))
        cfg = load_config({"WECOM_BOT_ID": "b", "WECOM_BOT_SECRET": "s3cret", "AGENT_BASE_URL": "http://x:1/"})
        self.assertEqual((cfg.bot_id, cfg.base_url, cfg.ws_url), ("b", "http://x:1", "wss://openws.work.weixin.qq.com"))
        self.assertNotIn("s3cret", repr(cfg))
        with self.assertRaises(ValueError):
            load_config({"WECOM_BOT_ID": "b", "WECOM_BOT_SECRET": "s", "AGENT_BASE_URL": "file:///etc"})


class FakeWs:
    """假 websocket：对带 cmd 的出帧自动回 errcode=0 的响应帧。"""

    def __init__(self, ack_errcode: int = 0) -> None:
        self.sent: list[dict[str, object]] = []
        self.closed = False
        self.ack_errcode = ack_errcode
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()

    def feed(self, frame: dict[str, object]) -> None:
        self._queue.put_nowait(json.dumps(frame))

    def end(self) -> None:
        self._queue.put_nowait(None)

    async def send(self, message: str) -> None:
        frame = json.loads(message)
        self.sent.append(frame)
        self.feed({"headers": frame["headers"], "errcode": self.ack_errcode, "errmsg": "ok"})

    async def close(self) -> None:
        self.closed = True

    async def _iter(self) -> AsyncIterator[str | bytes]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    def __aiter__(self) -> AsyncIterator[str | bytes]:
        return self._iter()


CONFIG = BridgeConfig(bot_id="bot1", secret="s3cret", base_url="http://agent")


class TestBridge(unittest.IsolatedAsyncioTestCase):
    async def test_session_forwards_inbound_and_replies_with_req_id(self) -> None:
        ws = FakeWs()
        ws.feed(_callback("在吗"))
        posts: list[tuple[str, dict[str, object]]] = []
        gets: list[str] = []
        outbox = [
            [
                {"id": 7, "session_id": "u1", "content": "在的"},
                {"id": 8, "session_id": "nobody", "content": "无法投递"},
            ]
        ]

        def http_get(url: str) -> object:
            gets.append(url)
            return outbox.pop(0) if outbox else []

        def http_post(url: str, payload: dict[str, object]) -> object:
            posts.append((url, payload))
            return {}

        polls = 0

        async def fake_sleep(delay: float) -> None:
            nonlocal polls
            if delay == 999:  # 心跳：本用例不触发
                await asyncio.Event().wait()
            polls += 1
            if polls >= 3:
                ws.end()
            await asyncio.sleep(0)

        opts = ConnOptions(heartbeat_interval=999, poll_interval=0.01)
        bridge = WecomBridge(CONFIG, opts, sleep=fake_sleep, http_get=http_get, http_post=http_post)
        bridge._attempt = 5
        with self.assertRaises(ConnectionError):
            await bridge._session(ws)

        self.assertEqual(bridge._attempt, 0)  # 认证成功后清零重连计数
        subscribe = ws.sent[0]
        self.assertEqual(subscribe["cmd"], "aibot_subscribe")
        self.assertEqual(subscribe["body"], {"botid": "bot1", "secret": "s3cret"})
        self.assertRegex(str(subscribe["headers"]), r"aibot_subscribe_\d{13}_[0-9a-f]{8}")

        inbox = [p for u, p in posts if u == "http://agent/inbox"]
        self.assertEqual(len(inbox), 1)
        self.assertEqual(inbox[0]["channel"], "wecom")
        self.assertEqual(inbox[0]["session_id"], "u1")
        self.assertEqual(inbox[0]["content"], "在吗")
        metadata = inbox[0]["metadata"]
        assert isinstance(metadata, dict)
        self.assertEqual(metadata["req_id"], CALLBACK_REQ_ID)

        replies = [f for f in ws.sent if f["cmd"] == "aibot_respond_msg"]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["headers"], {"req_id": CALLBACK_REQ_ID})
        self.assertEqual(replies[0]["body"], {"msgtype": "text", "text": {"content": "在的"}})

        ack_urls = [u for u, _ in posts if "/ack" in u]
        self.assertEqual(ack_urls, ["http://agent/outbox/7/ack"])  # 8 号无 req_id，保留不 ack
        self.assertEqual(gets[0], "http://agent/outbox?channel=wecom")

    async def test_heartbeat_sends_ping(self) -> None:
        ws = FakeWs()
        sleeps = 0

        async def fake_sleep(delay: float) -> None:
            nonlocal sleeps
            if delay == 999:
                sleeps += 1
                if sleeps == 3:
                    ws.end()
                await asyncio.sleep(0)
                return
            await asyncio.Event().wait()  # 轮询挂起，只测心跳

        bridge = WecomBridge(
            CONFIG,
            ConnOptions(heartbeat_interval=999, poll_interval=1),
            sleep=fake_sleep,
            http_get=lambda url: [],
            http_post=lambda url, payload: {},
        )
        with self.assertRaises(ConnectionError):
            await bridge._session(ws)
        pings = [f for f in ws.sent if f["cmd"] == "ping"]
        self.assertGreaterEqual(len(pings), 2)
        self.assertRegex(json.dumps(pings[0]["headers"]), r"ping_\d{13}_[0-9a-f]{8}")

    async def test_auth_failure_raises(self) -> None:
        ws = FakeWs(ack_errcode=40001)
        bridge = WecomBridge(CONFIG, http_get=lambda url: [], http_post=lambda url, payload: {})
        with self.assertRaises(ConnectionError) as ctx:
            await bridge._session(ws)
        self.assertIn("40001", str(ctx.exception))
        self.assertNotIn("s3cret", str(ctx.exception))

    async def test_request_timeout(self) -> None:
        class SilentWs(FakeWs):
            async def send(self, message: str) -> None:  # 不回响应
                self.sent.append(json.loads(message))

        ws = SilentWs()
        bridge = WecomBridge(CONFIG, ConnOptions(request_timeout=0.05))
        with self.assertRaises(TimeoutError):
            await bridge._session(ws)

    async def test_reconnect_gives_up_after_max_attempts(self) -> None:
        delays: list[float] = []
        connects = 0

        async def fake_connect(url: str) -> FakeWs:
            nonlocal connects
            connects += 1
            raise ConnectionError("down")

        async def fake_sleep(delay: float) -> None:
            delays.append(delay)

        bridge = WecomBridge(CONFIG, ConnOptions(max_reconnect_attempts=3), connect=fake_connect, sleep=fake_sleep)
        with self.assertRaises(RuntimeError):
            await bridge.run()
        self.assertEqual(delays, [1, 2, 4])
        self.assertEqual(connects, 4)

    async def test_reconnect_unlimited_caps_delay(self) -> None:
        delays: list[float] = []

        class Stop(Exception):
            pass

        async def fake_connect(url: str) -> FakeWs:
            raise ConnectionError("down")

        async def fake_sleep(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 9:
                raise Stop()

        bridge = WecomBridge(CONFIG, ConnOptions(max_reconnect_attempts=-1), connect=fake_connect, sleep=fake_sleep)
        with self.assertRaises(Stop):
            await bridge.run()
        self.assertEqual(delays, [1, 2, 4, 8, 16, 30, 30, 30, 30])

    async def test_req_id_table_respects_queue_limit(self) -> None:
        bridge = WecomBridge(CONFIG, ConnOptions(queue_limit=2), http_post=lambda url, payload: {})
        for i in range(3):
            msg = parse_inbound_frame(
                {
                    **_callback(),
                    "headers": {"req_id": f"r{i}"},
                    "body": {"msgtype": "text", "text": {"content": "x"}, "from": {"userid": f"u{i}"}},
                }
            )
            assert msg is not None
            await bridge._on_message(msg)
        self.assertEqual(list(bridge._req_ids), ["u1", "u2"])


class TestNoNetwork(unittest.TestCase):
    def test_default_connect_not_called_on_construct(self) -> None:
        # 构造桥不应触发 websockets 导入或任何网络连接
        bridge = WecomBridge(CONFIG)
        self.assertEqual(bridge.config.ws_url, "wss://openws.work.weixin.qq.com")
        self.assertTrue(re.match(r"^http", bridge.config.base_url))


class TestStartStop(unittest.IsolatedAsyncioTestCase):
    async def test_start_skips_when_not_configured(self) -> None:
        for env in ({}, {"WECOM_BOT_ID": "only-id"}, {"WECOM_BOT_ID": "b", "WECOM_BOT_SECRET": "s", "AGENT_BASE_URL": "ftp://x"}):
            with self.assertLogs("wecom_bridge", "WARNING") as logs:
                self.assertIsNone(start_wecom_bridge(env))
            self.assertIn("未配置企微机器人，跳过启动", logs.output[0])

    async def test_start_runs_in_current_loop_and_stop_cancels(self) -> None:
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def fake_run(self: WecomBridge) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        with patch.object(WecomBridge, "run", fake_run):
            task = start_wecom_bridge({"WECOM_BOT_ID": "b", "WECOM_BOT_SECRET": "s"})
            assert task is not None
            await asyncio.wait_for(started.wait(), 1)
            await stop_wecom_bridge(task)
        self.assertTrue(cancelled.is_set())
        self.assertTrue(task.done())

    async def test_stop_tolerates_none_and_failed_task(self) -> None:
        await stop_wecom_bridge(None)

        async def boom() -> None:
            raise RuntimeError("重连耗尽")

        task = asyncio.create_task(boom())
        await asyncio.sleep(0)
        await stop_wecom_bridge(task)  # 不应向外抛


def _env_without_wecom() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("WECOM_")}


class TestWecomConfig(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.path = Path(self._tmpdir.name) / "llm_config.json"
        self.store = LLMConfigStore(self.path)
        env = patch.dict(os.environ, _env_without_wecom(), clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_save_load_roundtrip_and_masked_view(self) -> None:
        view = self.store.save(wecom_bot_id=" bot-1 ", wecom_bot_secret="s3cret-value-123")
        cfg = self.store.load()
        self.assertEqual((cfg["wecom_bot_id"], cfg["wecom_bot_secret"]), ("bot-1", "s3cret-value-123"))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["wecom_bot_secret"], "s3cret-value-123")
        self.assertEqual(view["wecom_bot_id"], "bot-1")
        self.assertTrue(view["has_wecom_bot_secret"])
        self.assertNotIn("s3cret-value-123", json.dumps(view))  # 视图不回传明文

    def test_file_value_beats_env_and_env_is_fallback(self) -> None:
        with patch.dict(os.environ, {"WECOM_BOT_ID": "env-id", "WECOM_BOT_SECRET": "env-secret"}):
            cfg = self.store.load()  # 文件无值 → 读环境变量
            self.assertEqual((cfg["wecom_bot_id"], cfg["wecom_bot_secret"]), ("env-id", "env-secret"))

            self.store.save(wecom_bot_id="file-id", wecom_bot_secret="file-secret")
            cfg = self.store.load()  # 文件有值 → 优先
            self.assertEqual((cfg["wecom_bot_id"], cfg["wecom_bot_secret"]), ("file-id", "file-secret"))

            self.store.save(wecom_bot_id="", clear_wecom_bot_secret=True)
            cfg = self.store.load()  # 清除后回落到环境变量
            self.assertEqual((cfg["wecom_bot_id"], cfg["wecom_bot_secret"]), ("env-id", "env-secret"))

    def test_blank_secret_keeps_existing_and_clear_removes_it(self) -> None:
        self.store.save(wecom_bot_id="b", wecom_bot_secret="keep-me-please")
        self.store.save(wecom_bot_secret="   ")
        self.assertEqual(self.store.load()["wecom_bot_secret"], "keep-me-please")
        self.store.save(clear_wecom_bot_secret=True)
        self.assertEqual(self.store.load()["wecom_bot_secret"], "")
        self.assertEqual(self.store.load()["wecom_bot_id"], "b")


class TestLifespan(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.engine = create_db_engine(f"sqlite:///{self._tmpdir.name}/wecom.db")
        init_db(self.engine)
        self.addCleanup(self.engine.dispose)
        self.sandbox = DockerSandbox(root_dir=Path(self._tmpdir.name) / "sandbox")
        self.settings_path = Path(self._tmpdir.name) / "llm_config.json"  # 隔离，不读真实 data/llm_config.json
        env = patch.dict(os.environ, _env_without_wecom(), clear=True)
        env.start()
        self.addCleanup(env.stop)
        for target in (MindLoop, SandboxWatcher):  # 不启动真实后台循环
            for name in ("start", "stop"):
                patcher = patch.object(target, name, AsyncMock())
                patcher.start()
                self.addCleanup(patcher.stop)

    def _app(self, *, enable_background: bool) -> FastAPI:
        return create_app(
            engine=self.engine,
            llm=None,
            sandbox=self.sandbox,
            settings_path=self.settings_path,
            enable_background=enable_background,
        )

    def _fake_task(self) -> MagicMock:
        task = MagicMock()
        task.done.return_value = False
        return task

    def test_lifespan_starts_with_saved_credentials_and_stops(self) -> None:
        LLMConfigStore(self.settings_path).save(wecom_bot_id="file-id", wecom_bot_secret="file-secret")
        fake_task = self._fake_task()
        with (
            patch("src.interfaces.api.start_wecom_bridge", return_value=fake_task) as start,
            patch("src.interfaces.api.stop_wecom_bridge", new_callable=AsyncMock) as stop,
        ):
            with TestClient(self._app(enable_background=True)):
                start.assert_called_once()
                env = start.call_args.args[0]
                self.assertEqual((env["WECOM_BOT_ID"], env["WECOM_BOT_SECRET"]), ("file-id", "file-secret"))
                stop.assert_not_called()
            stop.assert_awaited_once_with(fake_task)

    def test_lifespan_falls_back_to_env_credentials(self) -> None:
        with (
            patch.dict(os.environ, {"WECOM_BOT_ID": "env-id", "WECOM_BOT_SECRET": "env-secret"}),
            patch("src.interfaces.api.start_wecom_bridge", return_value=self._fake_task()) as start,
            patch("src.interfaces.api.stop_wecom_bridge", new_callable=AsyncMock),
        ):
            with TestClient(self._app(enable_background=True)):
                env = start.call_args.args[0]
        self.assertEqual((env["WECOM_BOT_ID"], env["WECOM_BOT_SECRET"]), ("env-id", "env-secret"))

    def test_lifespan_skips_bridge_without_complete_credentials(self) -> None:
        for saved in ({}, {"wecom_bot_id": "only-id"}, {"wecom_bot_secret": "only-secret"}):
            with self.subTest(saved=saved):
                self.settings_path.unlink(missing_ok=True)
                LLMConfigStore(self.settings_path).save(**saved)
                with self.assertLogs("wecom_bridge", "WARNING") as logs:
                    with TestClient(self._app(enable_background=True)) as client:
                        self.assertEqual(client.get("/outbox").status_code, 200)  # 启动未被阻塞
                        self.assertFalse(client.get("/settings").json()["wecom_running"])
                self.assertIn("未配置企微机器人，跳过启动", logs.output[0])

    def test_lifespan_does_not_touch_bridge_when_background_disabled(self) -> None:
        with patch("src.interfaces.api.start_wecom_bridge") as start:
            with TestClient(self._app(enable_background=False)):
                pass
        start.assert_not_called()

    def test_saving_changed_credentials_restarts_bridge(self) -> None:
        first, second = self._fake_task(), self._fake_task()
        with (
            patch("src.interfaces.api.start_wecom_bridge", side_effect=[first, second]) as start,
            patch("src.interfaces.api.stop_wecom_bridge", new_callable=AsyncMock) as stop,
        ):
            with TestClient(self._app(enable_background=True)) as client:
                resp = client.post("/settings", json={"wecom_bot_id": "b", "wecom_bot_secret": "s3cret-value-123"})
                self.assertEqual(resp.status_code, 200)
                self.assertNotIn("s3cret-value-123", resp.text)
                self.assertTrue(resp.json()["wecom_running"])
                stop.assert_awaited_once_with(first)
                self.assertEqual(start.call_count, 2)
                env = start.call_args.args[0]
                self.assertEqual((env["WECOM_BOT_ID"], env["WECOM_BOT_SECRET"]), ("b", "s3cret-value-123"))

                client.post("/settings", json={"base_url": "http://x/v1"})  # 凭据未变，不重启
                self.assertEqual(start.call_count, 2)
            stop.assert_awaited_with(second)


if __name__ == "__main__":
    unittest.main()
