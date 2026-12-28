"""Offline tests for async CLI WorkerManager (allowlist, approval gate, execution, callback, and HTTP API)."""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.domain.event import IncomingEvent
from src.interfaces.api import create_app
from src.services.worker import WorkerManager
from src.storage.db import create_db_engine, init_db


def _cp(cmd: list[str], rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=cmd, returncode=rc, stdout=stdout, stderr=stderr)


class TestWorkerManager(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.allowed = Path(self._tmpdir.name) / "allowed"
        self.allowed.mkdir()
        self.outside = Path(self._tmpdir.name) / "outside"
        self.outside.mkdir()
        self.db_path = Path(self._tmpdir.name) / "worker.db"
        self.engine = create_db_engine(f"sqlite:///{self.db_path}")
        init_db(self.engine)
        self.events: list[IncomingEvent] = []

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmpdir.cleanup()

    async def _on_event(self, ev: IncomingEvent) -> None:
        self.events.append(ev)

    def test_allowlist_and_approval_execution_flow(self) -> None:
        calls: list[tuple[list[str], str | None]] = []

        def fake_runner(cmd: list[str], *, cwd=None, text=True, capture_output=True, timeout=None, check=False):
            calls.append((cmd, cwd))
            return _cp(cmd, rc=0, stdout="已修复 2 个测试")

        wm = WorkerManager(self.engine, self._on_event, allowed_dirs=[self.allowed], runner=fake_runner)

        # 不支持的执行器 & 越界目录被拒绝
        with self.assertRaisesRegex(ValueError, "unsupported_agent"):
            wm.request_job("unknown", str(self.allowed), "hi")
        with self.assertRaisesRegex(ValueError, "cwd_not_allowed"):
            wm.request_job("claude", str(self.outside), "hack")
        with self.assertRaisesRegex(ValueError, "cwd_not_allowed"):
            wm.request_job("claude", "../outside", "hack")

        # 合法请求只入库为 pending_approval，不直接执行子进程
        job = wm.request_job("claude", ".", "运行单测并总结")
        self.assertEqual(job["status"], "pending_approval")
        self.assertEqual(len(calls), 0)

        async def _run() -> None:
            started = await wm.approve_job(job["id"])
            self.assertEqual(started["status"], "running")
            await wm.wait_all()

        asyncio.run(_run())
        self.assertEqual(calls[0][0], ["claude", "-p", "运行单测并总结"])
        self.assertEqual(calls[0][1], str(self.allowed.resolve()))

        jobs = wm.list_jobs()
        self.assertEqual(jobs[0]["status"], "succeeded")
        self.assertEqual(jobs[0]["exit_code"], 0)
        self.assertIn("已修复 2 个测试", jobs[0]["output_summary"])
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0].channel, "agent")
        self.assertEqual(self.events[0].metadata["status"], "succeeded")

    def test_timeout_and_missing_cli(self) -> None:
        def timeout_runner(cmd: list[str], **_kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=1, output="partial")

        def missing_runner(cmd: list[str], **_kwargs):
            raise FileNotFoundError("codex not found")

        wm_to = WorkerManager(self.engine, self._on_event, allowed_dirs=[self.allowed], timeout_seconds=1, runner=timeout_runner)
        wm_miss = WorkerManager(self.engine, self._on_event, allowed_dirs=[self.allowed], runner=missing_runner)

        j1 = wm_to.request_job("claude", str(self.allowed), "slow task")
        j2 = wm_miss.request_job("codex", str(self.allowed), "missing cli")

        async def _run() -> None:
            await wm_to.approve_job(j1["id"])
            await wm_to.wait_all()
            await wm_miss.approve_job(j2["id"])
            await wm_miss.wait_all()

        asyncio.run(_run())
        by_id = {j["id"]: j for j in wm_to.list_jobs()}
        self.assertEqual(by_id[j1["id"]]["status"], "failed")
        self.assertIn("timeout", by_id[j1["id"]]["error"])
        self.assertEqual(by_id[j2["id"]]["status"], "failed")
        self.assertIn("cli_not_found", by_id[j2["id"]]["error"])

    def test_http_jobs_approve_reject_and_conflict(self) -> None:
        def ok_runner(cmd: list[str], **_kwargs):
            return _cp(cmd, rc=0, stdout="done")

        wm = WorkerManager(self.engine, self._on_event, allowed_dirs=[self.allowed], runner=ok_runner)
        app = create_app(engine=self.engine, llm=None, worker_manager=wm)
        client = TestClient(app)

        j_approve = wm.request_job("claude", str(self.allowed), "task A")
        j_reject = wm.request_job("codex", str(self.allowed), "task B")

        self.assertEqual(len(client.get("/jobs").json()), 2)
        self.assertEqual(client.post("/jobs/999/approve").status_code, 404)

        r_ok = client.post(f"/jobs/{j_approve['id']}/approve")
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["status"], "running")
        # 重复批准返回 409
        self.assertEqual(client.post(f"/jobs/{j_approve['id']}/approve").status_code, 409)

        r_rej = client.post(f"/jobs/{j_reject['id']}/reject", json={"reason": "暂不执行"})
        self.assertEqual(r_rej.status_code, 200)
        self.assertEqual(r_rej.json()["status"], "rejected")
        self.assertEqual(client.post(f"/jobs/{j_reject['id']}/reject").status_code, 409)
        self.assertEqual(self.events[-1].metadata["status"], "rejected")


if __name__ == "__main__":
    unittest.main()
