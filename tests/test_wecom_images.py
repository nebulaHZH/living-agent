"""企微图片链路单测：解析、落盘、降级、多模态消息构造（全程不碰网络）。"""

from __future__ import annotations

import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from sqlmodel import Session

from src.agent.vision import (
    IMAGE_FAILED_NOTICE,
    MAX_IMAGE_BYTES,
    build_user_content,
    image_to_data_url,
    save_attachment,
    stored_content,
)
from src.domain.event import IncomingEvent
from src.interfaces.api import InboxRequest
from src.interfaces.wecom_bridge import BridgeConfig, WecomBridge, parse_inbound_frame
from src.services.living import LivingAgentService
from src.storage.db import create_db_engine, init_db
from tests.test_closed_loop import FakeLLMClient

REQ_ID = "aibot_msg_callback_1700000000000_abcdef12"


def _png(size: tuple[int, int] = (2000, 1000)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _image_frame(image: dict[str, object] | None) -> dict[str, object]:
    body: dict[str, object] = {
        "msgid": "m1",
        "aibotid": "bot1",
        "chattype": "single",
        "from": {"userid": "u1"},
        "msgtype": "image",
    }
    if image is not None:
        body["image"] = image
    return {"cmd": "aibot_msg_callback", "headers": {"req_id": REQ_ID}, "body": body}


class TestParseImage(unittest.TestCase):
    def test_url_form(self) -> None:
        msg = parse_inbound_frame(_image_frame({"url": "https://x/a"}))
        assert msg is not None
        self.assertEqual(msg.content, "")
        self.assertEqual((msg.images[0].url, msg.images[0].media_id), ("https://x/a", ""))

    def test_media_id_form(self) -> None:
        msg = parse_inbound_frame(_image_frame({"media_id": "MID", "aeskey": "K"}))
        assert msg is not None
        self.assertEqual((msg.images[0].url, msg.images[0].media_id, msg.images[0].aeskey), ("", "MID", "K"))

    def test_missing_fields_returns_none(self) -> None:
        self.assertIsNone(parse_inbound_frame(_image_frame({})))
        self.assertIsNone(parse_inbound_frame(_image_frame(None)))


class TestBridgeImage(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "attachments"
        self.posts: list[dict[str, object]] = []

    def _bridge(self, download: object, template: str = "") -> WecomBridge:
        config = BridgeConfig(bot_id="b", secret="s", attachments_dir=self.dir, media_url_template=template)

        def http_post(url: str, payload: dict[str, object]) -> object:
            self.posts.append(payload)
            return {}

        return WecomBridge(config, http_post=http_post, download=download)  # type: ignore[arg-type]

    async def _send(self, bridge: WecomBridge, image: dict[str, object]) -> dict[str, object]:
        msg = parse_inbound_frame(_image_frame(image))
        assert msg is not None
        await bridge._on_message(msg)
        return self.posts[-1]

    async def test_url_downloaded_and_saved(self) -> None:
        urls: list[str] = []

        def download(url: str) -> bytes:
            urls.append(url)
            return _png()

        payload = await self._send(self._bridge(download), {"url": "https://x/a"})
        paths = payload["attachments"]
        assert isinstance(paths, list)
        self.assertEqual(len(paths), 1)
        self.assertRegex(Path(paths[0]).name, rf"^{REQ_ID}_[0-9a-f]{{8}}\.png$")
        self.assertTrue(Path(paths[0]).is_file())
        self.assertEqual(payload["content"], "[用户发来一张图片]")
        self.assertEqual(urls, ["https://x/a"])

    async def test_media_id_uses_template(self) -> None:
        urls: list[str] = []

        def download(url: str) -> bytes:
            urls.append(url)
            return _png()

        bridge = self._bridge(download, template="https://api/media?id={media_id}")
        payload = await self._send(bridge, {"media_id": "a b"})
        self.assertEqual(urls, ["https://api/media?id=a%20b"])
        self.assertEqual(len(payload["attachments"]), 1)  # type: ignore[arg-type]

    async def test_media_id_without_template_degrades(self) -> None:
        def download(url: str) -> bytes:
            raise AssertionError("不应下载")

        payload = await self._send(self._bridge(download), {"media_id": "MID"})
        self.assertEqual(payload["attachments"], [])
        self.assertEqual(payload["content"], IMAGE_FAILED_NOTICE)

    async def test_download_failure_degrades(self) -> None:
        def download(url: str) -> bytes:
            raise OSError("网络不通")

        with self.assertLogs("wecom_bridge", level="WARNING"):
            payload = await self._send(self._bridge(download), {"url": "https://x/a"})
        self.assertEqual(payload["attachments"], [])
        self.assertEqual(payload["content"], IMAGE_FAILED_NOTICE)

    async def test_oversize_degrades(self) -> None:
        big = b"\x89PNG\r\n\x1a\n" + b"0" * MAX_IMAGE_BYTES
        payload = await self._send(self._bridge(lambda url: big), {"url": "https://x/a"})
        self.assertEqual(payload["attachments"], [])
        self.assertEqual(payload["content"], IMAGE_FAILED_NOTICE)
        self.assertFalse(self.dir.exists())

    async def test_unsupported_format_degrades(self) -> None:
        payload = await self._send(self._bridge(lambda url: b"not an image"), {"url": "https://x/a"})
        self.assertEqual(payload["attachments"], [])
        self.assertEqual(payload["content"], IMAGE_FAILED_NOTICE)


class TestMultimodal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "attachments"

    def test_build_user_content_compresses_to_jpeg(self) -> None:
        path = save_attachment(_png(), REQ_ID, self.root)
        content = build_user_content("看图", [str(path)], self.root)
        assert isinstance(content, list)
        self.assertEqual(content[0], {"type": "text", "text": "看图"})
        url = content[1]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))
        import base64

        img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
        self.assertEqual(img.format, "JPEG")
        self.assertEqual(max(img.size), 1024)

    def test_path_outside_root_degrades(self) -> None:
        outside = Path(self._tmp.name) / "secret.png"
        outside.write_bytes(_png())
        content = build_user_content("看图", [str(outside)], self.root)
        self.assertEqual(content, f"看图\n{IMAGE_FAILED_NOTICE}")

    def test_container_path_falls_back_to_basename(self) -> None:
        path = save_attachment(_png(), REQ_ID, self.root)
        url = image_to_data_url(Path(f"/workspace/attachments/{path.name}"), self.root)
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))

    def test_traversal_paths_still_rejected(self) -> None:
        save_attachment(_png(), REQ_ID, self.root)
        for bad in ("../../etc/passwd", "/etc/passwd", "foo/../../etc/passwd", "/workspace/attachments/..", ".."):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                image_to_data_url(Path(bad), self.root)

    def test_inside_root_path_unchanged(self) -> None:
        path = save_attachment(_png(), REQ_ID, self.root)
        self.assertTrue(image_to_data_url(path, self.root).startswith("data:image/jpeg;base64,"))

    def test_service_expands_only_latest_message_images(self) -> None:
        engine = create_db_engine("sqlite://")
        init_db(engine)
        llm = FakeLLMClient()
        with patch.dict(os.environ, {"SANDBOX_DIR": self._tmp.name}):
            path = save_attachment(_png(), REQ_ID, self.root)
            with Session(engine) as session:
                service = LivingAgentService(session, llm)
                service.think(
                    trigger_event=IncomingEvent("wecom", "u1", "看这个", attachments=[str(path)]),
                )
                service.think(trigger_event=IncomingEvent("wecom", "u1", "再聊聊"))
        first, second = llm.think_calls
        self.assertIsInstance(first[-1]["content"], list)
        self.assertEqual(first[-1]["content"][1]["type"], "image_url")
        self.assertIsInstance(second[-1]["content"], str)  # 最新一条无图，保持纯文本
        history = [m for m in second if m["role"] == "user" and "看这个" in str(m["content"])]
        self.assertEqual(len(history), 1)
        self.assertIsInstance(history[0]["content"], str)  # 历史只留占位，不重复展开 base64
        self.assertIn(f"[图片: {path.name}]", history[0]["content"])
        self.assertNotIn("base64", str(second))

    def test_stored_content_placeholder(self) -> None:
        self.assertEqual(stored_content("hi", []), "hi")
        self.assertEqual(stored_content("hi", ["/a/b/x.png"]), "hi\n[图片: x.png]")


class TestInboxRequestCompat(unittest.TestCase):
    def test_attachments_optional_and_not_shared(self) -> None:
        a = InboxRequest(content="hi")
        self.assertEqual(a.attachments, [])
        a.attachments.append("x")
        self.assertEqual(InboxRequest(content="hi").attachments, [])
        self.assertEqual(InboxRequest(content="hi", attachments=["p.png"]).attachments, ["p.png"])


if __name__ == "__main__":
    unittest.main()
