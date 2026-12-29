"""Offline tests for persistent DockerSandbox file safety, Docker flags, timeout, and think() wiring."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from sqlmodel import Session

from src.agent.llm import ToolDispatcher, ToolSpec
from src.agent.sandbox import DockerSandbox
from src.domain.event import IncomingEvent
from src.services.living import LivingAgentService
from src.storage.db import create_db_engine, init_db


def _cp(cmd: list[str], rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=cmd, returncode=rc, stdout=stdout, stderr=stderr)


class TestDockerSandbox(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name) / "sandbox"
        self.outside = Path(self._tmpdir.name) / "outside.txt"
        self.outside.write_text("secret", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_file_ops_truncation_and_escape_guards(self) -> None:
        sb = DockerSandbox(root_dir=self.root, max_output_chars=10)
        written = sb.write_file("raw/data.csv", "a,b\n1,2\n3,4\n5,6\n")
        self.assertEqual(written["path"], "raw/data.csv")
        self.assertGreater(written["bytes"], 0)

        listing = sb.list_files("raw")
        self.assertEqual([item["name"] for item in listing], ["data.csv"])

        preview = sb.read_file("raw/data.csv", max_chars=7)
        self.assertEqual(preview["content"], "a,b\n1,2")
        self.assertTrue(preview["truncated"])

        # 路径逃逸拦截：../ 与绝对路径
        with self.assertRaises(ValueError):
            sb.read_file("../outside.txt")
        with self.assertRaises(ValueError):
            sb.write_file(str(self.outside), "hack")

        # 符号链接逃逸拦截
        link = self.root / "escape.txt"
        link.symlink_to(self.outside)
        with self.assertRaises(ValueError):
            sb.read_file("escape.txt")

    def test_docker_run_security_flags_and_reuse(self) -> None:
        calls: list[tuple[list[str], str | None, int | None]] = []

        def fake_runner(cmd: list[str], *, input=None, text=True, capture_output=True, timeout=None, check=False):
            calls.append((cmd, input, timeout))
            if cmd[:2] == ["docker", "inspect"]:
                return _cp(cmd, rc=1, stderr="Error: No such object: living-agent-sandbox")
            if cmd[:2] == ["docker", "run"]:
                return _cp(cmd, rc=0, stdout="cid123\n")
            if cmd[:2] == ["docker", "exec"]:
                return _cp(cmd, rc=0, stdout="x" * 25, stderr="")
            return _cp(cmd)

        sb = DockerSandbox(root_dir=self.root, max_output_chars=12, runner=fake_runner)
        res = sb.run_python("print('hi')", timeout_seconds=999)
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["stdout"], "x" * 12)
        self.assertTrue(res["truncated"])
        self.assertFalse(res["timed_out"])

        # 验证 docker run 含全部硬隔离参数（默认 bridge 联网）
        run_cmd = calls[1][0]
        for flag in ("--network", "bridge", "--memory", "512m", "--cpus", "1", "--pids-limit", "64", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"):
            self.assertIn(flag, run_cmd)
        # 超时上限封顶为 60s
        self.assertEqual(calls[2][2], 60)
        self.assertEqual(calls[2][1], "print('hi')")

        # 旧容器网络模式不匹配时自动删除并按新模式 + 代理重建
        recreate_calls: list[list[str]] = []

        def mismatch_runner(cmd: list[str], **_kwargs):
            recreate_calls.append(cmd)
            if cmd[:2] == ["docker", "inspect"]:
                return _cp(cmd, rc=0, stdout="true|none\n")
            return _cp(cmd, rc=0, stdout="ok")

        sb_proxy = DockerSandbox(
            root_dir=self.root,
            network_mode="bridge",
            proxy_url="http://host.docker.internal:12450",
            runner=mismatch_runner,
        )
        sb_proxy.ensure_running()
        self.assertEqual(recreate_calls[1][:3], ["docker", "rm", "-f"])
        self.assertIn("HTTP_PROXY=http://host.docker.internal:12450", recreate_calls[2])
        self.assertIn("HTTPS_PROXY=http://host.docker.internal:12450", recreate_calls[2])

        # 容器已运行时复用 docker exec，不再 docker run
        calls.clear()

        def running_runner(cmd: list[str], *, input=None, text=True, capture_output=True, timeout=None, check=False):
            calls.append((cmd, input, timeout))
            if cmd[:2] == ["docker", "inspect"]:
                return _cp(cmd, rc=0, stdout="true\n")
            return _cp(cmd, rc=0, stdout="ok")

        sb_running = DockerSandbox(root_dir=self.root, runner=running_runner)
        sb_running.run_python("1+1")
        self.assertEqual([c[0][1] for c in calls], ["inspect", "exec"])

    def test_docker_start_timeout_and_daemon_unavailable(self) -> None:
        cmds: list[str] = []

        def stopped_then_timeout(cmd: list[str], *, input=None, text=True, capture_output=True, timeout=None, check=False):
            cmds.append(cmd[1])
            if cmd[:2] == ["docker", "inspect"]:
                return _cp(cmd, rc=0, stdout="false\n")
            if cmd[:2] == ["docker", "start"]:
                return _cp(cmd, rc=0)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout or 1, output=b"partial", stderr=b"slow")

        sb = DockerSandbox(root_dir=self.root, runner=stopped_then_timeout)
        res = sb.run_python("while True: pass", timeout_seconds=2)
        self.assertEqual(cmds, ["inspect", "start", "exec"])
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["exit_code"], -1)
        self.assertEqual(res["stdout"], "partial")

        def daemon_down(cmd: list[str], **_kwargs):
            return _cp(cmd, rc=1, stderr="Cannot connect to the Docker daemon")

        sb_down = DockerSandbox(root_dir=self.root, runner=daemon_down)
        with self.assertRaisesRegex(RuntimeError, "docker_unavailable"):
            sb_down.run_python("print(1)")

    def test_think_invokes_sandbox_tools(self) -> None:
        db_path = Path(self._tmpdir.name) / "agent.db"
        engine = create_db_engine(f"sqlite:///{db_path}")
        init_db(engine)
        results: list[Any] = []

        def fake_runner(cmd: list[str], **_kwargs):
            if cmd[:2] == ["docker", "inspect"]:
                return _cp(cmd, rc=0, stdout="true\n")
            return _cp(cmd, rc=0, stdout="cleaned:2\n")

        sb = DockerSandbox(root_dir=self.root, runner=fake_runner)

        class ToolCallingLLM:
            def embed(self, text: str) -> list[float]:
                return [0.1, 0.2]

            def think(
                self,
                messages: list[dict[str, Any]],
                tools: list[ToolSpec] | None = None,
                tool_dispatcher: ToolDispatcher | None = None,
                *,
                max_steps: int = 5,
                temperature: float | None = None,
            ) -> dict[str, Any]:
                assert tool_dispatcher is not None
                results.append(tool_dispatcher("sandbox_write_file", {"path": "clean.py", "content": "print('cleaned:2')"}))
                results.append(tool_dispatcher("sandbox_run_python", {"code": "print('cleaned:2')"}))
                return {"thought": "done", "should_send": True, "reply_message": "清洗完成"}

            def compress(self, topic: str, summary: str, target_max_chars: int) -> str:
                return summary

        try:
            with Session(engine) as session:
                service = LivingAgentService(session, ToolCallingLLM(), external_tools=sb.build_tools())
                out = service.think(trigger_event=IncomingEvent("web", "s1", "帮我清洗数据"))
            self.assertEqual(out["sent_outbox"]["content"], "清洗完成")
            self.assertEqual(results[0]["path"], "clean.py")
            self.assertEqual(results[1]["stdout"], "cleaned:2\n")
            self.assertTrue((self.root / "clean.py").exists())
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
