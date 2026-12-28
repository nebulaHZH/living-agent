"""异步 CLI Worker 派活引擎（目录白名单 + 人工一键审批 + 结果自动回流 /inbox）。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
import os
from pathlib import Path
import subprocess
from typing import Any

from sqlalchemy.engine import Engine
from sqlmodel import Session

from src.agent.llm import ToolSpec
from src.agent.sandbox import DEFAULT_SANDBOX_DIR
from src.domain.amygdala import _utc_now
from src.domain.event import EventPriority, IncomingEvent
from src.domain.worker import WorkerJob
from src.storage.repositories import WorkerJobRepository

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]
EventCallback = Callable[[IncomingEvent], Awaitable[Any]]

_ADAPTERS: dict[str, Callable[[str], list[str]]] = {
    "claude": lambda prompt: ["claude", "-p", prompt],
    "codex": lambda prompt: ["codex", "exec", prompt],
}


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...(已截断)"


def _to_text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def _job_dict(job: WorkerJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "agent": job.agent,
        "cwd": job.cwd,
        "prompt": job.prompt,
        "status": job.status,
        "exit_code": job.exit_code,
        "output_summary": job.output_summary,
        "error": job.error,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


class WorkerManager:
    """管理外部 CLI Agent（claude / codex）的审批、异步执行与结果回流。"""

    def __init__(
        self,
        engine: Engine,
        on_event: EventCallback,
        *,
        allowed_dirs: list[str | Path] | None = None,
        timeout_seconds: int = 600,
        max_output_chars: int = 4000,
        runner: CommandRunner | None = None,
    ) -> None:
        self.engine = engine
        self.on_event = on_event
        raw_dirs = allowed_dirs if allowed_dirs is not None else [DEFAULT_SANDBOX_DIR]
        self.allowed_dirs: list[Path] = [Path(d).expanduser().resolve() for d in raw_dirs]
        self.timeout_seconds = timeout_seconds
        self.max_output_chars = max_output_chars
        self._runner = runner or subprocess.run
        self._tasks: set[asyncio.Task[None]] = set()

    @classmethod
    def from_env(cls, engine: Engine, on_event: EventCallback) -> WorkerManager:
        raw = os.getenv("WORKER_ALLOWED_DIRS", "").strip()
        if raw:
            dirs = [p.strip() for p in raw.split(",") if p.strip()]
        else:
            dirs = [str(DEFAULT_SANDBOX_DIR)]
        return cls(engine, on_event, allowed_dirs=dirs)

    def _validate_cwd(self, cwd: str) -> Path:
        raw = (cwd or ".").strip()
        base = self.allowed_dirs[0] if self.allowed_dirs else DEFAULT_SANDBOX_DIR.resolve()
        candidate = Path(raw).expanduser()
        target = (candidate if candidate.is_absolute() else base / candidate).resolve()

        default_resolved = DEFAULT_SANDBOX_DIR.resolve()
        if target == default_resolved and not target.exists():
            target.mkdir(parents=True, exist_ok=True)

        allowed = any(target == root or root in target.parents for root in self.allowed_dirs)
        if not allowed:
            raise ValueError("cwd_not_allowed")
        if not target.is_dir():
            raise ValueError("cwd_not_found")
        return target

    def request_job(self, agent: str, cwd: str, prompt: str) -> dict[str, Any]:
        """创建一条待审批任务（不直接启动任何子进程）。"""
        agent_key = (agent or "").strip().lower()
        if agent_key not in _ADAPTERS:
            raise ValueError(f"unsupported_agent: {agent}")
        task_prompt = (prompt or "").strip()
        if not task_prompt:
            raise ValueError("empty_prompt")
        resolved_cwd = self._validate_cwd(cwd)

        with Session(self.engine) as session:
            job = WorkerJobRepository(session).add_job(
                WorkerJob(
                    agent=agent_key,
                    cwd=str(resolved_cwd),
                    prompt=task_prompt,
                    status="pending_approval",
                )
            )
            return _job_dict(job)

    def list_jobs(self, *, limit: int = 20, status: str | None = None) -> list[dict[str, Any]]:
        with Session(self.engine) as session:
            rows = WorkerJobRepository(session).list_jobs(limit=limit, status=status)
            return [_job_dict(r) for r in rows]

    async def approve_job(self, job_id: int, *, now: datetime | None = None) -> dict[str, Any]:
        """批准待审批任务并在后台异步执行，立即返回 running 状态。"""
        with Session(self.engine) as session:
            repo = WorkerJobRepository(session)
            job = repo.get_job(job_id)
            if job is None:
                raise KeyError("job_not_found")
            if job.status != "pending_approval":
                raise ValueError(f"invalid_job_status: {job.status}")
            job.status = "running"
            job.started_at = _utc_now(now).isoformat()
            saved = repo.save_job(job)
            snapshot = _job_dict(saved)

        task = asyncio.create_task(self._execute_and_report(job_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return snapshot

    async def reject_job(
        self,
        job_id: int,
        reason: str = "",
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """拒绝待审批任务并回流一条事件告知 Agent。"""
        with Session(self.engine) as session:
            repo = WorkerJobRepository(session)
            job = repo.get_job(job_id)
            if job is None:
                raise KeyError("job_not_found")
            if job.status != "pending_approval":
                raise ValueError(f"invalid_job_status: {job.status}")
            job.status = "rejected"
            job.error = (reason or "用户拒绝执行").strip()
            job.finished_at = _utc_now(now).isoformat()
            saved = repo.save_job(job)
            snapshot = _job_dict(saved)

        await self.on_event(
            IncomingEvent(
                channel="agent",
                session_id=f"{snapshot['agent']}:{snapshot['id']}",
                sender=snapshot["agent"],
                content=f"委派任务 #{snapshot['id']}（{snapshot['agent']}）已被用户拒绝：{snapshot['error']}",
                kind="event",
                source="external",
                priority=EventPriority.HIGH,
                tags=["worker", snapshot["agent"], "rejected"],
                metadata={"job_id": snapshot["id"], "status": "rejected"},
            )
        )
        return snapshot

    async def _execute_and_report(self, job_id: int) -> None:
        with Session(self.engine) as session:
            job = WorkerJobRepository(session).get_job(job_id)
            if job is None:
                return
            agent = job.agent
            cwd = job.cwd
            prompt = job.prompt

        cmd = _ADAPTERS[agent](prompt)
        status = "failed"
        exit_code: int | None = None
        output_summary = ""
        error = ""

        def _invoke() -> subprocess.CompletedProcess[str]:
            return self._runner(
                cmd,
                cwd=cwd,
                text=True,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )

        try:
            res = await asyncio.to_thread(_invoke)
            exit_code = int(res.returncode)
            stdout = _to_text(res.stdout).strip()
            stderr = _to_text(res.stderr).strip()
            output_summary = _truncate(stdout, self.max_output_chars)
            if exit_code == 0:
                status = "succeeded"
            else:
                status = "failed"
                error = _truncate(stderr or f"exit_code={exit_code}", self.max_output_chars)
        except subprocess.TimeoutExpired as exc:
            exit_code = -1
            status = "failed"
            output_summary = _truncate(_to_text(exc.stdout).strip(), self.max_output_chars)
            error = f"timeout_after_{self.timeout_seconds}s"
        except FileNotFoundError as exc:
            status = "failed"
            error = f"cli_not_found: {exc}"
        except Exception as exc:
            status = "failed"
            error = str(exc)

        with Session(self.engine) as session:
            repo = WorkerJobRepository(session)
            current = repo.get_job(job_id)
            if current is None:
                return
            current.status = status
            current.exit_code = exit_code
            current.output_summary = output_summary
            current.error = error
            current.finished_at = _utc_now().isoformat()
            repo.save_job(current)

        summary_line = output_summary or error or "无输出"
        await self.on_event(
            IncomingEvent(
                channel="agent",
                session_id=f"{agent}:{job_id}",
                sender=agent,
                content=f"委派任务 #{job_id}（{agent}）已结束，状态：{status}。\n摘要：{summary_line}",
                kind="event",
                source="external",
                priority=EventPriority.HIGH,
                tags=["worker", agent, status],
                metadata={"job_id": job_id, "status": status, "exit_code": exit_code},
            )
        )

    async def wait_all(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def stop(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def build_tools(self) -> list[ToolSpec]:
        """构造挂载给 MindLoop 的派活与任务查询工具。"""
        return [
            ToolSpec(
                name="dispatch_worker",
                description=(
                    "向外部 CLI Agent（claude / codex）提交一个待审批的异步委派任务。"
                    "该工具只创建 pending_approval 记录并立即返回 job_id，需用户在网页点击「批准」后才会执行；"
                    "cwd 必须在 WORKER_ALLOWED_DIRS 白名单内（默认为沙箱目录）。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "agent": {"type": "string", "enum": ["claude", "codex"], "description": "执行器名称"},
                        "cwd": {"type": "string", "description": "工作目录（白名单内绝对路径或相对路径）"},
                        "prompt": {"type": "string", "description": "要委派给子 Agent 的完整任务说明"},
                    },
                    "required": ["agent", "cwd", "prompt"],
                },
                handler=self.request_job,
                high_risk=True,
            ),
            ToolSpec(
                name="list_worker_jobs",
                description="查询最近的外部 Agent 委派任务状态与结果摘要。",
                parameters={
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "default": 10},
                    },
                },
                handler=lambda limit=10: self.list_jobs(limit=max(1, min(int(limit), 50))),
            ),
        ]
