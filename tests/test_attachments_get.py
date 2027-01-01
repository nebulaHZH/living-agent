"""GET /attachments/{name} 单测：正常读取、路径穿越/非法名拒绝、不存在、非图片扩展名。"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.agent.vision import attachments_dir
from src.interfaces.api import create_app
from src.storage.db import create_db_engine, init_db
from tests.test_closed_loop import FakeLLMClient


class AttachmentsGetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        env = patch.dict(os.environ, {"SANDBOX_DIR": str(root / "sandbox")})
        env.start()
        self.addCleanup(env.stop)
        engine = create_db_engine(f"sqlite:///{root / 'test.db'}")
        init_db(engine)
        self.addCleanup(engine.dispose)
        app = create_app(engine=engine, llm=FakeLLMClient(), mind_stream_path=root / "mind_stream.json")
        self.client = TestClient(app)
        self.dir = attachments_dir()
        self.dir.mkdir(parents=True, exist_ok=True)

    def test_get_existing_file(self) -> None:
        data = b"\x89PNG\r\n\x1a\nfake-bytes"
        (self.dir / "ok.png").write_bytes(data)
        res = self.client.get("/attachments/ok.png")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.content, data)
        self.assertEqual(res.headers["content-type"], "image/png")
        self.assertIn("immutable", res.headers["cache-control"])
        self.assertNotIn("no-store", res.headers["cache-control"])
        self.assertNotIn("pragma", res.headers)

    def test_invalid_names_rejected(self) -> None:
        (self.dir.parent / "secret.png").write_bytes(b"secret")
        # 能到达处理函数的非法名：HTTP 层直接 400
        for name in ["a%5Cb.png", "%2E%2E"]:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(f"/attachments/{name}").status_code, 400)
        # 被 httpx/Starlette 先行规整或路由挡掉的写法：绝不能泄露文件内容
        for name in ["..%2Fsecret.png", "a%2Fb.png", "..", ".", ""]:
            with self.subTest(name=name):
                res = self.client.get(f"/attachments/{name}")
                self.assertNotEqual(res.content, b"secret")
                self.assertNotEqual(res.headers.get("cache-control"), "public, max-age=31536000, immutable")

    def test_handler_rejects_invalid_names_directly(self) -> None:
        # 绕过 HTTP 规整，直接调用处理函数，确认校验分支本身返回 400
        route = next(r for r in self.client.app.routes if getattr(r, "path", "") == "/attachments/{name}")
        for name in ["", ".", "..", "../secret.png", "a/b.png", "a\\b.png"]:
            with self.subTest(name=name):
                with self.assertRaises(HTTPException) as ctx:
                    route.endpoint(name)
                self.assertEqual(ctx.exception.status_code, 400)

    def test_missing_file_404(self) -> None:
        self.assertEqual(self.client.get("/attachments/nope.png").status_code, 404)

    def test_non_image_extension_400(self) -> None:
        (self.dir / "note.txt").write_text("hi")
        self.assertEqual(self.client.get("/attachments/note.txt").status_code, 400)


if __name__ == "__main__":
    unittest.main()
