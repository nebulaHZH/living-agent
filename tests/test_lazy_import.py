"""openai / websockets 缺失时，相关模块仍可导入；真正构造客户端或建立连接时才报错。"""

from __future__ import annotations

import asyncio
import importlib
import sys
import unittest
from unittest.mock import patch

_CACHED = ("src.agent", "src.agent.llm", "src.agent.web_tools")


class TestLazyOpenAIImport(unittest.TestCase):
    def _without_openai(self):
        # patch.dict 退出时会还原 sys.modules，因此这里清缓存不会污染其他测试。
        ctx = patch.dict(sys.modules, {"openai": None})
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        for name in _CACHED:
            sys.modules.pop(name, None)

    def test_web_tools_importable_without_openai(self) -> None:
        self._without_openai()
        web_tools = importlib.import_module("src.agent.web_tools")
        self.assertIsNone(sys.modules["openai"])
        with self.assertRaises(ValueError):
            web_tools.validate_public_url("http://127.0.0.1:8000/status")

    def test_client_construction_requires_openai(self) -> None:
        self._without_openai()
        llm = importlib.import_module("src.agent.llm")
        with self.assertRaises(ImportError) as cm:
            llm.OpenAILLMClient(api_key="sk-test")
        self.assertIn("openai", str(cm.exception))


class TestLazyWebsocketsImport(unittest.TestCase):
    def test_wecom_bridge_importable_without_websockets(self) -> None:
        # patch.dict 退出时还原 sys.modules，清缓存不会污染其他测试。
        ctx = patch.dict(sys.modules, {"websockets": None})
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        for name in ("src.interfaces", "src.interfaces.wecom_bridge"):
            sys.modules.pop(name, None)

        importlib.import_module("src.interfaces")
        bridge = importlib.import_module("src.interfaces.wecom_bridge")
        self.assertIsNone(sys.modules["websockets"])  # 顶层导入会在上一步抛 ImportError

        with self.assertRaises(ImportError):
            asyncio.run(bridge._default_connect("wss://example.invalid"))  # 连接函数内才导入


if __name__ == "__main__":
    unittest.main()
