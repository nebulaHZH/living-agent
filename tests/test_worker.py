"""Offline tests for async CLI WorkerManager (allowlist, approval gate, execution, callback, and HTTP API)."""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.agent.project_reader import ProjectReader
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
        self.assertEqual(calls[0][0][:4], ["claude", "-p", "--permission-mode", "acceptEdits"])
        self.assertIn("--allowedTools", calls[0][0])
        self.assertEqual(calls[0][0][-1], "运行单测并总结")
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

    def test_project_reader_allowlist_and_sensitive_guards(self) -> None:
        (self.allowed / "hello.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
        (self.allowed / ".env").write_text("SECRET=123\n", encoding="utf-8")
        (self.outside / "secret.txt").write_text("nope", encoding="utf-8")

        reader = ProjectReader(lambda: [self.allowed])
        roots = reader.list_files("")
        self.assertIn(str(self.allowed.resolve()), roots["allowed_dirs"])

        listing = reader.list_files(str(self.allowed))
        self.assertTrue(any(e["name"] == "hello.py" for e in listing["entries"]))

        content = reader.read_file(str(self.allowed / "hello.py"), start_line=2, end_line=3)
        self.assertIn("2: line2", content["content"])
        self.assertNotIn("1: line1", content["content"])

        with self.assertRaisesRegex(ValueError, "path_not_allowed"):
            reader.read_file(str(self.outside / "secret.txt"))
        with self.assertRaisesRegex(ValueError, "sensitive_file_blocked"):
            reader.read_file(str(self.allowed / ".env"))

    def test_worktree_isolation_merge_and_discard_flow(self) -> None:
        repo = self.allowed / "demo_repo"
        repo.mkdir()
        git_env = {"cwd": str(repo), "check": True, "capture_output": True, "text": True}
        subprocess.run(["git", "init"], **git_env)
        subprocess.run(["git", "config", "user.name", "tester"], **git_env)
        subprocess.run(["git", "config", "user.email", "tester@local"], **git_env)
        (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], **git_env)
        subprocess.run(["git", "commit", "-m", "init"], **git_env)

        def edit_runner(cmd: list[str], *, cwd=None, **_kwargs):
            # 在隔离的 worktree 目录中修改 app.py，绝不碰原仓库
            wt_file = Path(str(cwd)) / "app.py"
            wt_file.write_text("v = 2\n", encoding="utf-8")
            return _cp(cmd, rc=0, stdout="已将 v 更新为 2")

        wm = WorkerManager(
            self.engine,
            self._on_event,
            allowed_dirs=[self.allowed],
            auto_run_worktree=True,
            runner=edit_runner,
        )

        # 非 git 目录被拒绝
        with self.assertRaisesRegex(ValueError, "cwd_not_git_repo"):
            wm.request_job("claude", str(self.allowed), "修改代码")

        # 1) 派活 -> 隔离 worktree 修改 -> 主工作区未变 -> 人工批准合并 -> 生效并清理
        job1 = wm.request_job("claude", str(repo), "把 v 改成 2")
        self.assertEqual(job1["status"], "running")
        self.assertTrue(job1["branch_name"].startswith("agent/job-"))

        asyncio.run(wm.run_job(job1["id"]))
        # 合并前原仓库仍为 v = 1
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "v = 1\n")
        by_id = {j["id"]: j for j in wm.list_jobs()}
        self.assertEqual(by_id[job1["id"]]["status"], "succeeded")
        self.assertIn("app.py", by_id[job1["id"]]["diff_summary"])

        app = create_app(
            engine=self.engine,
            llm=None,
            worker_manager=wm,
            settings_path=Path(self._tmpdir.name) / "settings.json",
        )
        client = TestClient(app)

        # 验证 /settings 热保存 allowed_project_dirs
        saved_cfg = client.post("/settings", json={"allowed_project_dirs": [str(repo)]}).json()
        self.assertEqual(saved_cfg["allowed_project_dirs"], [str(repo)])

        # 批准合并后原仓库变为 v = 2，worktree 被清理
        merged = client.post(f"/jobs/{job1['id']}/merge")
        self.assertEqual(merged.status_code, 200)
        self.assertEqual(merged.json()["status"], "merged")
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "v = 2\n")
        self.assertFalse(Path(job1["worktree_path"]).exists())

        # 2) 丢弃清理流程：不合并，直接清理 worktree
        job2 = wm.request_job("claude", str(repo), "试一下别的改动")
        asyncio.run(wm.run_job(job2["id"]))
        discarded = client.post(f"/jobs/{job2['id']}/discard")
        self.assertEqual(discarded.status_code, 200)
        self.assertEqual(discarded.json()["status"], "discarded")
        self.assertFalse(Path(job2["worktree_path"]).exists())

    def test_multi_round_review_continue_and_restart_endpoint(self) -> None:
        repo = self.allowed / "collab_repo"
        repo.mkdir()
        git_env = {"cwd": str(repo), "check": True, "capture_output": True, "text": True}
        subprocess.run(["git", "init"], **git_env)
        subprocess.run(["git", "config", "user.name", "tester"], **git_env)
        subprocess.run(["git", "config", "user.email", "tester@local"], **git_env)
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        subprocess.run(["git", "add", "calc.py"], **git_env)
        subprocess.run(["git", "commit", "-m", "init"], **git_env)

        recorded_cmds: list[list[str]] = []

        def multi_round_runner(cmd: list[str], *, cwd=None, **_kwargs):
            recorded_cmds.append(cmd)
            wt_file = Path(str(cwd)) / "calc.py"
            if len(recorded_cmds) == 1:
                wt_file.write_text("def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n", encoding="utf-8")
                return _cp(cmd, rc=0, stdout="已新增 sub 函数")
            wt_file.write_text(
                "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a * b\n",
                encoding="utf-8",
            )
            return _cp(cmd, rc=0, stdout="已按审核意见补上 mul 函数")

        wm = WorkerManager(
            self.engine,
            self._on_event,
            allowed_dirs=[self.allowed],
            auto_run_worktree=True,
            runner=multi_round_runner,
        )

        # 第 1 轮：创建 worktree 并传 --session-id
        job = wm.request_job("claude", str(repo), "新增 sub 函数并写单测")
        self.assertTrue(bool(job["session_id"]))
        asyncio.run(wm.run_job(job["id"]))
        self.assertIn("--session-id", recorded_cmds[0])
        self.assertIn(job["session_id"], recorded_cmds[0])

        # 氢仔用 inspect_job_diff 审阅第 1 轮真实 diff
        d1 = wm.inspect_job_diff(job["id"])
        self.assertEqual(d1["rounds"], 1)
        self.assertIn("def sub", d1["diff"])
        with self.assertRaisesRegex(ValueError, "invalid_diff_path"):
            wm.inspect_job_diff(job["id"], path="--all")

        # 第 2 轮：同一 worktree + 同一 claude 会话（--resume）继续改
        cont = wm.continue_job(job["id"], "顺便把 mul 也补上")
        self.assertEqual(cont["rounds"], 2)
        asyncio.run(wm.run_job(job["id"], prompt_override="顺便把 mul 也补上", is_followup=True))
        self.assertIn("--resume", recorded_cmds[1])
        self.assertIn(job["session_id"], recorded_cmds[1])

        # 累计 diff 同时包含第 1 轮与第 2 轮改动
        d2 = wm.inspect_job_diff(job["id"])
        self.assertEqual(d2["rounds"], 2)
        self.assertIn("def sub", d2["diff"])
        self.assertIn("def mul", d2["diff"])

        # 合并后两轮改动一起落入主分支 + 测试 /system/restart 接口
        restarted: list[bool] = []
        app = create_app(
            engine=self.engine,
            llm=None,
            worker_manager=wm,
            restart_fn=lambda: restarted.append(True),
        )
        client = TestClient(app)
        # HTTP 查看完整 diff、读取完整原文件与路径越界拦截
        diff_resp = client.get(f"/jobs/{job['id']}/diff")
        self.assertEqual(diff_resp.status_code, 200)
        self.assertIn("def mul", diff_resp.json()["diff"])

        file_resp = client.get(f"/jobs/{job['id']}/file", params={"path": "calc.py"})
        self.assertEqual(file_resp.status_code, 200)
        self.assertIn("def mul", file_resp.json()["content"])
        self.assertEqual(client.get(f"/jobs/{job['id']}/file", params={"path": "../outside"}).status_code, 409)

        m = client.post(f"/jobs/{job['id']}/merge")
        self.assertEqual(m.status_code, 200)
        self.assertEqual(m.json()["status"], "merged")
        # 合并后 worktree 已清理，再 continue 应返回 409
        self.assertEqual(
            client.post(f"/jobs/{job['id']}/continue", json={"feedback": "再改一下"}).status_code,
            409,
        )
        final_code = (repo / "calc.py").read_text(encoding="utf-8")
        self.assertIn("def sub", final_code)
        self.assertIn("def mul", final_code)

        rs = client.post("/system/restart")
        self.assertEqual(rs.status_code, 200)
        self.assertTrue(rs.json()["restarting"])

    def test_conversation_stream_json_and_api(self) -> None:
        import json

        traces: list[dict[str, Any]] = []
        stream_lines = "\n".join(
            [
                json.dumps({"type": "system", "subtype": "init", "session_id": "s1"}),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file_path": "app.py"}},
                                {"type": "tool_use", "id": "tu_2", "name": "Bash", "input": {"command": "pytest -q"}},
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [
                                {"type": "tool_result", "tool_use_id": "tu_1", "content": "print(1)", "is_error": False},
                                {"type": "tool_result", "tool_use_id": "tu_2", "content": "1 passed", "is_error": False},
                            ]
                        },
                    }
                ),
                json.dumps({"type": "result", "result": "检查完毕，单测通过。"}),
            ]
        )

        def stream_runner(cmd: list[str], **_kwargs):
            return _cp(cmd, rc=0, stdout=stream_lines)

        wm = WorkerManager(
            self.engine,
            self._on_event,
            allowed_dirs=[self.allowed],
            runner=stream_runner,
            on_trace=traces.append,
        )
        job = wm.request_job("claude", str(self.allowed), "检查 app.py 并跑单测")

        async def _run() -> None:
            await wm.approve_job(job["id"])
            await wm.wait_all()

        asyncio.run(_run())

        events = [t["event"] for t in traces]
        self.assertIn("round_start", events)
        self.assertIn("tool_use", events)
        self.assertIn("tool_result", events)
        self.assertIn("round_end", events)

        app = create_app(engine=self.engine, llm=None, worker_manager=wm)
        client = TestClient(app)
        resp = client.get(f"/jobs/{job['id']}/conversation")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data["turns"]), 1)
        turn = data["turns"][0]
        self.assertEqual(turn["prompt"], "检查 app.py 并跑单测")
        self.assertEqual(turn["reply"], "检查完毕，单测通过。")
        self.assertEqual([s["tool"] for s in turn["steps"]], ["Read", "Bash"])
        self.assertEqual(turn["steps"][0]["summary"], "app.py")
        self.assertEqual(turn["steps"][1]["output"], "1 passed")
        self.assertEqual(client.get("/jobs/999/conversation").status_code, 404)

    def test_agy_cli_cmd_building_and_continue(self) -> None:
        import os
        from src.services.worker import _build_cli_cmd

        old_env = {k: os.environ.pop(k, None) for k in ("AGY_MODE", "AGY_MODEL", "AGY_EFFORT")}
        try:
            self.assertEqual(
                _build_cli_cmd("agy", "修复 bug"),
                ["agy", "--mode", "accept-edits", "-p", "修复 bug"],
            )
            os.environ["AGY_MODE"] = "auto"
            os.environ["AGY_MODEL"] = "Gemini 4 Neon"
            os.environ["AGY_EFFORT"] = "medium"
            self.assertEqual(
                _build_cli_cmd("agy", "继续完善测试", resume=True),
                ["agy", "--mode", "auto", "--model", "Gemini 4 Neon", "--effort", "medium", "--continue", "-p", "继续完善测试"],
            )
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


    def test_pi_agent_command_and_session_flow(self) -> None:
        from unittest.mock import patch

        from src.services.worker import _SUPPORTED_AGENTS, _build_cli_cmd

        self.assertIn("pi", _SUPPORTED_AGENTS)

        # provider / model 走环境变量注入，顺序与 pi CLI 一致
        with patch.dict("os.environ", {"PI_PROVIDER": "deepseek", "PI_MODEL": "deepseek-flash"}, clear=False):
            cmd = _build_cli_cmd("pi", "修一下这个 bug")
        self.assertEqual(cmd[:4], ["pi", "-p", "--mode", "json"])
        self.assertEqual(cmd[cmd.index("--provider") + 1], "deepseek")
        self.assertEqual(cmd[cmd.index("--model") + 1], "deepseek-flash")
        self.assertEqual(cmd[-1], "修一下这个 bug")
        self.assertNotIn("--continue", cmd)

        # 没配环境变量时不留空的 --provider/--model；跟进轮走 --continue
        with patch.dict("os.environ", {"PI_PROVIDER": "", "PI_MODEL": ""}, clear=False):
            bare = _build_cli_cmd("pi", "继续说", resume=True)
        self.assertNotIn("--provider", bare)
        self.assertNotIn("--model", bare)
        self.assertIn("--continue", bare)
        self.assertEqual(bare[-1], "继续说")

        # 走完整条链路：pi 任务入库、分配 session_id、审批后执行
        calls: list[tuple[list[str], str | None]] = []

        def pi_runner(cmd: list[str], *, cwd=None, **_kwargs):
            calls.append((cmd, cwd))
            return _cp(cmd, rc=0, stdout="pi 已改完")

        with patch.dict("os.environ", {"PI_PROVIDER": "deepseek", "PI_MODEL": "deepseek-flash"}, clear=False):
            wm = WorkerManager(self.engine, self._on_event, allowed_dirs=[self.allowed], runner=pi_runner)
            job = wm.request_job("pi", str(self.allowed), "加个日志")
            self.assertTrue(bool(job["session_id"]))
            self.assertEqual(job["status"], "pending_approval")
            asyncio.run(wm.approve_job(job["id"]))
            asyncio.run(wm.wait_all())

        self.assertEqual(calls[0][0][0], "pi")
        self.assertIn("--provider", calls[0][0])
        self.assertEqual(calls[0][0][-1], "加个日志")
        done = wm.list_jobs()[0]
        self.assertEqual(done["status"], "succeeded")
        self.assertIn("pi 已改完", done["output_summary"])


if __name__ == "__main__":
    unittest.main()
