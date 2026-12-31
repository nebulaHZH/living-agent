"""POST /attachments 单测：multipart 上传落盘、格式/大小校验、返回路径可被 image_to_data_url 接受。"""

from __future__ import annotations

import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from src.agent.vision import MAX_IMAGE_BYTES, attachments_dir, image_to_data_url
from src.interfaces.api import create_app
from src.storage.db import create_db_engine, init_db
from tests.test_closed_loop import FakeLLMClient


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 16), (10, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


class AttachmentsUploadTests(unittest.TestCase):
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

    def _upload(self, data: bytes, name: str = "a.png", mime: str = "image/png"):
        return self.client.post("/attachments", files={"file": (name, data, mime)})

    def test_upload_png_saved_inside_attachments_dir(self) -> None:
        data = _png()
        res = self._upload(data)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        path = Path(body["path"])
        self.assertTrue(path.is_file())
        self.assertTrue(path.resolve().is_relative_to(attachments_dir().resolve()))
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(body["name"], path.name)
        self.assertEqual(body["size"], len(data))

    def test_non_image_rejected(self) -> None:
        res = self._upload(b"hello, this is not an image", "a.txt", "text/plain")
        self.assertEqual(res.status_code, 400)
        self.assertIn("不支持的图片格式", res.json()["detail"])

    def test_oversize_rejected(self) -> None:
        res = self._upload(_png() + b"\0" * MAX_IMAGE_BYTES)
        self.assertEqual(res.status_code, 400)
        self.assertIn("8MB", res.json()["detail"])

    def test_returned_path_accepted_by_image_to_data_url(self) -> None:
        path = Path(self._upload(_png()).json()["path"])
        self.assertTrue(image_to_data_url(path).startswith("data:image/jpeg;base64,"))


if __name__ == "__main__":
    unittest.main()
