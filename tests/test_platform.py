"""Offline tests for the built-in Web chat platform, history APIs, sandbox upload/download, and SandboxWatcher."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlmodel import Session

from src.agent.sandbox import DockerSandbox
from src.domain.event import IncomingEvent
from src.interfaces.api import create_app
from src.services.watcher import SandboxWatcher
from src.storage.db import create_db_engine, init_db
from src.storage.repositories import MessageRepository


class TestPlatformAndWatcher(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name) / "sandbox"
        self.db_path = Path(self._tmpdir.name) / "platform.db"
        self.engine = create_db_engine(f"sqlite:///{self.db_path}")
        init_db(self.engine)
        self.sandbox = DockerSandbox(root_dir=self.root)

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmpdir.cleanup()

    def test_index_sessions_messages_and_sandbox_http(self) -> None:
        with Session(self.engine) as session:
            repo = MessageRepository(session)
            repo.add_message(session_id="web:default", role="user", content="你好")
            repo.add_message(session_id="web:default", role="assistant", content="嗨，我在")
            repo.add_message(session_id="wechat:alice", role="user", content="在吗")

        app = create_app(engine=self.engine, llm=None, sandbox=self.sandbox)
        client = TestClient(app)

        home = client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("living-agent", home.text)

        sessions = client.get("/sessions").json()
        by_key = {s["scoped_session_id"]: s for s in sessions}
        self.assertIn("web:default", by_key)
        self.assertIn("wechat:alice", by_key)
        self.assertEqual(by_key["web:default"]["title"], "你好")
        self.assertEqual(by_key["wechat:alice"]["title"], "在吗")

        del_res = client.delete("/sessions", params={"channel": "wechat", "session_id": "alice"})
        self.assertEqual(del_res.status_code, 200)
        self.assertEqual(del_res.json()["deleted"], 1)
        self.assertNotIn("wechat:alice", [s["scoped_session_id"] for s in client.get("/sessions").json()])

        msgs = client.get("/messages", params={"channel": "web", "session_id": "default"}).json()
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        self.assertEqual([m["content"] for m in msgs], ["你好", "嗨，我在"])

        # 上传 / 列表 / 下载 / 逃逸拦截
        payload = b"id,name\n1,alice\n"
        up = client.post("/sandbox/upload", params={"path": "raw/users.csv"}, content=payload)
        self.assertEqual(up.status_code, 200)
        self.assertEqual(up.json()["path"], "raw/users.csv")

        files = client.get("/sandbox/files").json()
        self.assertEqual([f["path"] for f in files], ["raw/users.csv"])

        dl = client.get("/sandbox/download", params={"path": "raw/users.csv"})
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.content, payload)

        self.assertEqual(client.post("/sandbox/upload", params={"path": "../evil.txt"}, content=b"x").status_code, 400)
        self.assertEqual(client.get("/sandbox/download", params={"path": "../evil.txt"}).status_code, 400)

    def test_sandbox_watcher_ignores_baseline_and_self_writes(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "old.csv").write_text("a\n1\n", encoding="utf-8")

        received: list[IncomingEvent] = []

        async def _collect(ev: IncomingEvent) -> None:
            received.append(ev)

        watcher = SandboxWatcher(self.root, _collect, interval_seconds=0.1)
        self.sandbox.on_agent_write = watcher.mark_self_written
        watcher.init_baseline()

        async def _run() -> None:
            # 1) 启动时已存在的文件不触发事件
            self.assertEqual(await watcher.scan_once(), [])

            # 2) Agent 自己写的文件被 mark_self_written 抑制，不自激
            self.sandbox.write_file("cleaned.csv", "a\n2\n")
            self.assertEqual(await watcher.scan_once(), [])

            # 3) 外部新增文件 -> 触发 created 事件
            (self.root / "drop.csv").write_text("x,y\n1,2\n", encoding="utf-8")
            created = await watcher.scan_once()
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0].metadata["change"], "created")
            self.assertEqual(created[0].metadata["path"], "drop.csv")

            # 4) 外部修改文件 -> 触发 modified 事件
            (self.root / "drop.csv").write_text("x,y\n1,2\n3,4\n", encoding="utf-8")
            modified = await watcher.scan_once()
            self.assertEqual(len(modified), 1)
            self.assertEqual(modified[0].metadata["change"], "modified")

        asyncio.run(_run())
        self.assertEqual(len(received), 2)
        self.assertEqual(received[0].channel, "sandbox")
        self.assertEqual(received[0].kind, "event")

        # 5) 传入 target_resolver 时，文件事件投递到用户当前对话框（例如 web:default）
        routed: list[IncomingEvent] = []

        async def _collect_routed(ev: IncomingEvent) -> None:
            routed.append(ev)

        routed_watcher = SandboxWatcher(
            self.root,
            _collect_routed,
            interval_seconds=0.1,
            target_resolver=lambda: ("web", "default"),
        )
        routed_watcher.init_baseline()
        (self.root / "paper.pdf").write_bytes(b"%PDF-1.5")
        asyncio.run(routed_watcher.scan_once())
        self.assertEqual(len(routed), 1)
        self.assertEqual(routed[0].channel, "web")
        self.assertEqual(routed[0].session_id, "default")

    def test_settings_endpoint_masks_key_and_returns_503_when_missing(self) -> None:
        settings_file = Path(self._tmpdir.name) / "llm_config.json"
        import os

        old_key = os.environ.pop("OPENAI_API_KEY", None)
        try:
            app = create_app(engine=self.engine, llm=None, sandbox=self.sandbox, settings_path=settings_file)
            client = TestClient(app)

            initial = client.get("/settings").json()
            self.assertFalse(initial["has_api_key"])
            self.assertEqual(initial["api_key_masked"], "")

            # 未配置 Key 时返回友好 503（而非 500）
            resp = client.post(
                "/inbox",
                json={"channel": "web", "session_id": "s1", "content": "hi", "wait": True},
            )
            self.assertEqual(resp.status_code, 503)

            # 保存对话与独立向量配置后脱敏返回，不泄露原文
            saved = client.post(
                "/settings",
                json={
                    "api_key": "sk-test-1234567890",
                    "base_url": "https://api.deepseek.com/v1",
                    "model": "deepseek-chat",
                    "embedding_api_key": "sk-embed-9876543210",
                    "embedding_base_url": "https://api.siliconflow.cn/v1",
                    "embedding_model": "BAAI/bge-m3",
                },
            ).json()
            self.assertTrue(saved["has_api_key"])
            self.assertEqual(saved["api_key_masked"], "sk-t...7890")
            self.assertNotIn("sk-test-1234567890", str(saved))
            self.assertTrue(saved["has_embedding_api_key"])
            self.assertEqual(saved["embedding_api_key_masked"], "sk-e...3210")
            self.assertNotIn("sk-embed-9876543210", str(saved))
            self.assertEqual(saved["embedding_base_url"], "https://api.siliconflow.cn/v1")

            # 不传 api_key / embedding_api_key 时保留已有 Key
            kept = client.post("/settings", json={"model": "qwen-plus"}).json()
            self.assertTrue(kept["has_api_key"])
            self.assertTrue(kept["has_embedding_api_key"])
            self.assertEqual(kept["model"], "qwen-plus")

            # 显式清除
            cleared = client.post(
                "/settings",
                json={"clear_api_key": True, "clear_embedding_api_key": True},
            ).json()
            self.assertFalse(cleared["has_api_key"])
            self.assertFalse(cleared["has_embedding_api_key"])
        finally:
            if old_key is not None:
                os.environ["OPENAI_API_KEY"] = old_key

    def test_static_frontend_modules_served_without_cache(self) -> None:
        app = create_app(engine=self.engine, llm=None, enable_background=False)
        client = TestClient(app)

        html = client.get("/").text
        assets = [
            "/static/css/app.css",
            "/static/js/core.js",
            "/static/js/chat.js",
            "/static/js/inspector.js",
            "/static/js/jobs.js",
            "/static/js/settings.js",
        ]
        for asset in assets:
            self.assertIn(asset, html)
            resp = client.get(asset)
            self.assertEqual(resp.status_code, 200, asset)
            self.assertEqual(resp.headers.get("cache-control"), "no-cache, no-store, must-revalidate")
            self.assertEqual(resp.headers.get("pragma"), "no-cache")

        index = client.get("/")
        self.assertEqual(index.headers.get("cache-control"), "no-cache, no-store, must-revalidate")
        self.assertEqual(index.headers.get("pragma"), "no-cache")


if __name__ == "__main__":
    unittest.main()
