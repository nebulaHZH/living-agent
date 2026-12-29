"""异步 CLI Worker 派活引擎（白名单 + Git Worktree 隔离执行 + 合并人工审批 + 结果自动回流）。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
import os
from pathlib import Path
import shutil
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
AllowedDirsProvider = Callable[[], list[str | Path]]

_ADAPTERS: dict[str, Callable[[str], list[str]]] = {
    "claude": lambda prompt: ["claude", "-p", "--permission-mode", "acceptEdits", prompt],
    "codex": lambda prompt: ["codex", "exec", "--full-auto", prompt],
}

_WORKTREE_ROOT_NAME = ".living-agent-worktrees"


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
        "branch_name": job.branch_name,
        "worktree_path": job.worktree_path,
        "diff_summary": job.diff_summary,
        "exit_code": job.exit_code,
        "output_summary": job.output_summary,
        "error": job.error,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


def _ensure_git_exclude(repo_root: Path) -> None:
    """将 worktree 目录写入 .git/info/exclude，保持宿主仓库 git status 干净。"""
    exclude_file = repo_root / ".git" / "info" / "exclude"
    if not exclude_file.parent.is_dir():
        return
    try:
        existing = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
        entry = f"{_WORKTREE_ROOT_NAME}/"
        if entry not in existing.splitlines():
            prefix = "" if (not existing or existing.endswith("\n")) else "\n"
            exclude_file.write_text(f"{existing}{prefix}{entry}\n", encoding="utf-8")
    except OSError:
        pass


class WorkerManager:
    """管理外部 CLI Agent（claude / codex）的隔离 Worktree 执行、合并审批与结果回流。"""

    def __init__(
        self,
        engine: Engine,
        on_event: EventCallback,
        *,
        allowed_dirs: list[str | Path] | None = None,
        allowed_dirs_provider: AllowedDirsProvider | None = None,
        auto_run_worktree: bool = False,
        timeout_seconds: int = 300,
        max_output_chars: int = 4000,
        runner: CommandRunner | None = None,
        git_runner: CommandRunner | None = None,
    ) -> None:
        self.engine = engine
        self.on_event = on_event
        raw_dirs = allowed_dirs if allowed_dirs is not None else [DEFAULT_SANDBOX_DIR]
        self.allowed_dirs: list[Path] = [Path(d).expanduser().resolve() for d in raw_dirs]
        self._allowed_dirs_provider = allowed_dirs_provider
        self.auto_run_worktree = auto_run_worktree
        self.timeout_seconds = timeout_seconds
        self.max_output_chars = max_output_chars
        self._runner = runner or subprocess.run
        self._git_runner = git_runner or subprocess.run
        self._tasks: set[asyncio.Task[None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    @classmethod
    def from_env(
        cls,
        engine: Engine,
        on_event: EventCallback,
        *,
        allowed_dirs_provider: AllowedDirsProvider | None = None,
        auto_run_worktree: bool = True,
    ) -> WorkerManager:
        raw = os.getenv("WORKER_ALLOWED_DIRS", "").strip()
        if raw:
            dirs = [p.strip() for p in raw.split(",") if p.strip()]
        else:
            dirs = [str(DEFAULT_SANDBOX_DIR)]
        return cls(
            engine,
            on_event,
            allowed_dirs=dirs,
            allowed_dirs_provider=allowed_dirs_provider,
            auto_run_worktree=auto_run_worktree,
        )

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """绑定主事件循环，以便在同步工作线程中调起的派活工具也能立刻异步启动。"""
        self._loop = loop

    def _effective_allowed_dirs(self) -> list[Path]:
        if self._allowed_dirs_provider is not None:
            dynamic = [Path(d).expanduser().resolve() for d in self._allowed_dirs_provider() if str(d).strip()]
            default_dir = DEFAULT_SANDBOX_DIR.resolve()
            if default_dir not in dynamic:
                dynamic.append(default_dir)
            return dynamic
        return list(self.allowed_dirs)

    def _validate_cwd(self, cwd: str) -> Path:
        allowed_list = self._effective_allowed_dirs()
        raw = (cwd or ".").strip()
        base = allowed_list[0] if allowed_list else DEFAULT_SANDBOX_DIR.resolve()
        candidate = Path(raw).expanduser()
        target = (candidate if candidate.is_absolute() else base / candidate).resolve()

        default_resolved = DEFAULT_SANDBOX_DIR.resolve()
        if target == default_resolved and not target.exists():
            target.mkdir(parents=True, exist_ok=True)

        allowed = any(target == root or root in target.parents for root in allowed_list)
        if not allowed:
            raise ValueError("cwd_not_allowed")
        if not target.is_dir():
            raise ValueError("cwd_not_found")
        return target

    def _git(self, args: list[str], cwd: Path, *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        return self._git_runner(
            ["git", *args],
            cwd=str(cwd),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )

    def _find_git_root(self, cwd: Path) -> Path | None:
        res = self._git(["rev-parse", "--show-toplevel"], cwd, timeout=10)
        if res.returncode != 0:
            return None
        top = _to_text(res.stdout).strip()
        return Path(top).resolve() if top else None

    def _spawn_execution(self, job_id: int) -> None:
        task = asyncio.create_task(self._execute_and_report(job_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _schedule_execution(self, job_id: int) -> bool:
        try:
            loop = asyncio.get_running_loop()
            self._spawn_execution(job_id)
            return True
        except RuntimeError:
            if self._loop is not None and self._loop.is_running():
                self._loop.call_soon_threadsafe(self._spawn_execution, job_id)
                return True
            return False

    def request_job(self, agent: str, cwd: str, prompt: str) -> dict[str, Any]:
        """创建委派任务：worktree 模式下自动隔离执行，否则创建待审批记录。"""
        agent_key = (agent or "").strip().lower()
        if agent_key not in _ADAPTERS:
            raise ValueError(f"unsupported_agent: {agent}")
        task_prompt = (prompt or "").strip()
        if not task_prompt:
            raise ValueError("empty_prompt")
        resolved_cwd = self._validate_cwd(cwd)

        if not self.auto_run_worktree:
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

        repo_root = self._find_git_root(resolved_cwd)
        if repo_root is None:
            raise ValueError("cwd_not_git_repo")

        with Session(self.engine) as session:
            repo = WorkerJobRepository(session)
            job = repo.add_job(
                WorkerJob(
                    agent=agent_key,
                    cwd=str(resolved_cwd),
                    prompt=task_prompt,
                    status="running",
                    started_at=_utc_now().isoformat(),
                )
            )
            assert job.id is not None
            job.branch_name = f"agent/job-{job.id}"
            job.worktree_path = str(repo_root / _WORKTREE_ROOT_NAME / f"job-{job.id}")
            saved = repo.save_job(job)
            snapshot = _job_dict(saved)

        self._schedule_execution(int(snapshot["id"]))
        return snapshot

    def list_jobs(self, *, limit: int = 20, status: str | None = None) -> list[dict[str, Any]]:
        with Session(self.engine) as session:
            rows = WorkerJobRepository(session).list_jobs(limit=limit, status=status)
            return [_job_dict(r) for r in rows]

    async def run_job(self, job_id: int) -> None:
        """供无绑定事件循环的测试显式执行已创建的 running 任务。"""
        await self._execute_and_report(job_id)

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

        self._spawn_execution(job_id)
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

    def _cleanup_worktree(self, repo_root: Path, worktree_path: str, branch_name: str) -> None:
        if worktree_path:
            wt = Path(worktree_path)
            self._git(["worktree", "remove", "--force", str(wt)], repo_root, timeout=15)
            if wt.exists():
                shutil.rmtree(wt, ignore_errors=True)
            self._git(["worktree", "prune"], repo_root, timeout=10)
        if branch_name:
            self._git(["branch", "-D", branch_name], repo_root, timeout=10)

    async def merge_job(self, job_id: int) -> dict[str, Any]:
        """人工审批后，将隔离分支合并回目标仓库当前分支并清理 worktree。"""
        with Session(self.engine) as session:
            job = WorkerJobRepository(session).get_job(job_id)
            if job is None:
                raise KeyError("job_not_found")
            if job.status != "succeeded" or not job.branch_name:
                raise ValueError(f"invalid_job_status: {job.status}")
            cwd = Path(job.cwd)
            branch_name = job.branch_name
            worktree_path = job.worktree_path
            agent = job.agent

        repo_root = self._find_git_root(cwd)
        if repo_root is None:
            raise ValueError("cwd_not_git_repo")

        def _do_merge() -> None:
            res = self._git(
                ["merge", "--no-ff", branch_name, "-m", f"Merge {branch_name} (living-agent job #{job_id})"],
                repo_root,
                timeout=30,
            )
            if res.returncode != 0:
                self._git(["merge", "--abort"], repo_root, timeout=10)
                detail = _to_text(res.stderr).strip() or _to_text(res.stdout).strip() or "merge_conflict"
                raise ValueError(f"merge_failed: {_truncate(detail, 500)}")
            self._cleanup_worktree(repo_root, worktree_path, branch_name)

        await asyncio.to_thread(_do_merge)

        with Session(self.engine) as session:
            repo = WorkerJobRepository(session)
            current = repo.get_job(job_id)
            assert current is not None
            current.status = "merged"
            saved = repo.save_job(current)
            snapshot = _job_dict(saved)

        await self.on_event(
            IncomingEvent(
                channel="agent",
                session_id=f"{agent}:{job_id}",
                sender=agent,
                content=f"任务 #{job_id} 的分支 {branch_name} 已被用户批准并合并进当前分支，worktree 已清理。",
                kind="event",
                source="external",
                priority=EventPriority.HIGH,
                tags=["worker", agent, "merged"],
                metadata={"job_id": job_id, "status": "merged", "branch_name": branch_name},
            )
        )
        return snapshot

    async def discard_job(self, job_id: int) -> dict[str, Any]:
        """丢弃隔离分支与 worktree 改动并清理现场。"""
        with Session(self.engine) as session:
            job = WorkerJobRepository(session).get_job(job_id)
            if job is None:
                raise KeyError("job_not_found")
            if job.status not in {"succeeded", "failed"} or (not job.branch_name and not job.worktree_path):
                raise ValueError(f"invalid_job_status: {job.status}")
            cwd = Path(job.cwd)
            branch_name = job.branch_name
            worktree_path = job.worktree_path
            agent = job.agent

        repo_root = self._find_git_root(cwd)
        if repo_root is not None:
            await asyncio.to_thread(self._cleanup_worktree, repo_root, worktree_path, branch_name)

        with Session(self.engine) as session:
            repo = WorkerJobRepository(session)
            current = repo.get_job(job_id)
            assert current is not None
            current.status = "discarded"
            saved = repo.save_job(current)
            snapshot = _job_dict(saved)

        await self.on_event(
            IncomingEvent(
                channel="agent",
                session_id=f"{agent}:{job_id}",
                sender=agent,
                content=f"任务 #{job_id} 的隔离分支 {branch_name} 已被用户丢弃并清理。",
                kind="event",
                source="external",
                priority=EventPriority.HIGH,
                tags=["worker", agent, "discarded"],
                metadata={"job_id": job_id, "status": "discarded", "branch_name": branch_name},
            )
        )
        return snapshot

    async def _execute_and_report(self, job_id: int) -> None:
        with Session(self.engine) as session:
            job = WorkerJobRepository(session).get_job(job_id)
            if job is None:
                return
            agent = job.agent
            cwd = Path(job.cwd)
            prompt = job.prompt
            branch_name = job.branch_name
            worktree_path = job.worktree_path

        cmd = _ADAPTERS[agent](prompt)
        status = "failed"
        exit_code: int | None = None
        output_summary = ""
        diff_summary = ""
        error = ""
        exec_cwd = cwd
        repo_root: Path | None = None
        base_sha = ""
        worktree_created = False

        if branch_name and worktree_path:
            repo_root = self._find_git_root(cwd)
            if repo_root is None:
                error = "cwd_not_git_repo"
            else:
                def _prepare_worktree() -> tuple[str, Path]:
                    wt_path = Path(worktree_path)
                    wt_path.parent.mkdir(parents=True, exist_ok=True)
                    _ensure_git_exclude(repo_root)
                    head_res = self._git(["rev-parse", "HEAD"], repo_root, timeout=10)
                    sha = _to_text(head_res.stdout).strip() if head_res.returncode == 0 else ""
                    add_res = self._git(
                        ["worktree", "add", "-b", branch_name, str(wt_path), "HEAD"],
                        repo_root,
                        timeout=30,
                    )
                    if add_res.returncode != 0:
                        detail = _to_text(add_res.stderr).strip() or _to_text(add_res.stdout).strip()
                        raise RuntimeError(f"worktree_add_failed: {detail}")
                    rel = cwd.relative_to(repo_root) if cwd != repo_root else Path(".")
                    return sha, (wt_path / rel).resolve()

                try:
                    base_sha, exec_cwd = await asyncio.to_thread(_prepare_worktree)
                    worktree_created = True
                except Exception as exc:
                    error = str(exc)

        if not error:
            def _invoke() -> subprocess.CompletedProcess[str]:
                return self._runner(
                    cmd,
                    cwd=str(exec_cwd),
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

        if worktree_created and repo_root is not None:
            wt_root = Path(worktree_path)
            if status == "succeeded":
                def _finalize_worktree() -> str:
                    st = self._git(["status", "--porcelain"], wt_root, timeout=15)
                    if _to_text(st.stdout).strip():
                        self._git(["add", "-A"], wt_root, timeout=15)
                        short_msg = prompt.replace("\n", " ")[:60]
                        self._git(
                            [
                                "-c", "user.name=living-agent",
                                "-c", "user.email=living-agent@local",
                                "commit", "-m", f"agent(job-{job_id}): {short_msg}",
                            ],
                            wt_root,
                            timeout=20,
                        )
                    diff_range = f"{base_sha}..HEAD" if base_sha else "HEAD~1..HEAD"
                    diff_res = self._git(["diff", "--stat", diff_range], wt_root, timeout=15)
                    return _truncate(_to_text(diff_res.stdout).strip(), 2000)

                diff_summary = await asyncio.to_thread(_finalize_worktree)
            else:
                await asyncio.to_thread(self._cleanup_worktree, repo_root, worktree_path, branch_name)

        with Session(self.engine) as session:
            repo = WorkerJobRepository(session)
            current = repo.get_job(job_id)
            if current is None:
                return
            current.status = status
            current.exit_code = exit_code
            current.output_summary = output_summary
            current.diff_summary = diff_summary
            current.error = error
            current.finished_at = _utc_now().isoformat()
            repo.save_job(current)

        summary_parts = [f"委派任务 #{job_id}（{agent}）已结束，状态：{status}。"]
        if branch_name and status == "succeeded":
            summary_parts.append(f"隔离分支：{branch_name}（等待用户在任务面板批准合并）")
        if diff_summary:
            summary_parts.append(f"代码改动：\n{diff_summary}")
        if output_summary or error:
            summary_parts.append(f"输出摘要：{output_summary or error}")
        await self.on_event(
            IncomingEvent(
                channel="agent",
                session_id=f"{agent}:{job_id}",
                sender=agent,
                content="\n".join(summary_parts),
                kind="event",
                source="external",
                priority=EventPriority.HIGH,
                tags=["worker", agent, status],
                metadata={
                    "job_id": job_id,
                    "status": status,
                    "exit_code": exit_code,
                    "branch_name": branch_name,
                    "diff_summary": diff_summary,
                },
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
        desc = (
            "向外部 CLI Agent（claude / codex）派发改代码任务。"
            "会自动在目标 Git 仓库的独立 worktree 分支中隔离执行（绝不碰用户当前工作区），"
            "完成后回报分支名与 diff 摘要，由用户在任务面板点击「批准合并」才会合入主分支。"
            "cwd 必须在允许的项目目录白名单内且为 Git 仓库。"
        )
        return [
            ToolSpec(
                name="dispatch_worker",
                description=desc,
                parameters={
                    "type": "object",
                    "properties": {
                        "agent": {"type": "string", "enum": ["claude", "codex"], "description": "执行器名称（本机优先用 claude）"},
                        "cwd": {"type": "string", "description": "白名单内的 Git 项目绝对路径"},
                        "prompt": {"type": "string", "description": "要委派给子 Agent 的完整改代码任务说明"},
                    },
                    "required": ["agent", "cwd", "prompt"],
                },
                handler=self.request_job,
                high_risk=True,
            ),
            ToolSpec(
                name="list_worker_jobs",
                description="查询最近的外部 Agent 改代码任务状态、隔离分支与 diff 摘要。",
                parameters={
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "default": 10},
                    },
                },
                handler=lambda limit=10: self.list_jobs(limit=max(1, min(int(limit), 50))),
            ),
        ]
