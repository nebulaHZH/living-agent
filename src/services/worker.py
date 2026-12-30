"""异步 CLI Worker 派活引擎（白名单 + Git Worktree 隔离执行 + 多轮续聊评审 + 合并人工审批）。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any
import uuid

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
TraceCallback = Callable[[dict[str, Any]], None]
AllowedDirsProvider = Callable[[], list[str | Path]]

SELF_REPO_ROOT = Path(__file__).resolve().parents[2]
_SUPPORTED_AGENTS = {"claude", "codex", "pi", "agy"}
_WORKTREE_ROOT_NAME = ".living-agent-worktrees"


_CLAUDE_ALLOWED_TOOLS = (
    "Read,Edit,Write,Glob,Grep,"
    "Bash(uv run python -m unittest *),"
    "Bash(pytest *),"
    "Bash(git status*),"
    "Bash(git diff*)"
)


def _build_cli_cmd(agent: str, prompt: str, *, session_id: str = "", resume: bool = False) -> list[str]:
    if agent == "claude":
        cmd = [
            "claude",
            "-p",
            "--permission-mode",
            "acceptEdits",
            "--allowedTools",
            _CLAUDE_ALLOWED_TOOLS,
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if session_id:
            cmd.extend(["--resume" if resume else "--session-id", session_id])
        cmd.append(prompt)
        return cmd
    if agent == "codex":
        return ["codex", "exec", "--full-auto", prompt]
    if agent == "pi":
        cmd = ["pi", "-p", "--mode", "json"]
        provider = os.environ.get("PI_PROVIDER", "").strip()
        model = os.environ.get("PI_MODEL", "").strip()
        if provider:
            cmd.extend(["--provider", provider])
        if model:
            cmd.extend(["--model", model])
        if resume:
            cmd.append("--continue")
        cmd.append(prompt)
        return cmd
    if agent == "agy":
        mode = os.environ.get("AGY_MODE", "").strip() or "accept-edits"
        cmd = ["agy", "--mode", mode]
        model = os.environ.get("AGY_MODEL", "").strip()
        effort = os.environ.get("AGY_EFFORT", "").strip()
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if resume:
            cmd.append("--continue")
        cmd.extend(["-p", prompt])
        return cmd
    raise ValueError(f"unsupported_agent: {agent}")


def _resolve_cli_executable(name: str) -> str:
    """解析 CLI 可执行文件路径（支持 Windows .CMD/.EXE 及 agy / npm 全局目录兜底）。"""
    found = shutil.which(name)
    if found:
        return found
    candidates: list[Path] = []
    if name == "agy":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            candidates.append(Path(local_app) / "agy" / "bin" / "agy.exe")
        candidates.append(Path.home() / ".local" / "bin" / "agy")
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        npm_dir = Path(appdata) / "npm"
        candidates.extend([npm_dir / f"{name}.cmd", npm_dir / f"{name}.exe"])
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return name


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...(已截断)"


def _to_text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def _summarize_tool_input(raw_input: Any) -> str:
    if isinstance(raw_input, dict):
        for key in ("file_path", "path", "command", "pattern", "query", "url", "description"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                return _truncate(val.strip().replace("\n", " "), 160)
        for val in raw_input.values():
            if isinstance(val, str) and val.strip():
                return _truncate(val.strip().replace("\n", " "), 160)
        if raw_input:
            return _truncate(json.dumps(raw_input, ensure_ascii=False), 160)
        return ""
    if isinstance(raw_input, str):
        return _truncate(raw_input.strip().replace("\n", " "), 160)
    return ""


def _extract_tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


class _ClaudeStreamParser:
    """增量解析 `claude -p --output-format stream-json --verbose` 输出的 JSONL 事件。"""

    def __init__(self, *, max_step_output: int = 1500) -> None:
        self.max_step_output = max_step_output
        self.steps: list[dict[str, Any]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        self._text_parts: list[str] = []
        self.result_text: str = ""
        self.parsed_any_json: bool = False

    def feed_line(self, raw_line: str) -> list[dict[str, Any]]:
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            return []
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(obj, dict):
            return []
        self.parsed_any_json = True
        ev_type = obj.get("type")
        emitted: list[dict[str, Any]] = []

        if ev_type == "assistant":
            blocks = (obj.get("message") or {}).get("content")
            if isinstance(blocks, list):
                for block in blocks:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_use":
                        tid = str(block.get("id") or f"t_{len(self.steps) + 1}")
                        step = {
                            "id": tid,
                            "tool": str(block.get("name") or "tool"),
                            "summary": _summarize_tool_input(block.get("input")),
                            "output": "",
                            "is_error": False,
                        }
                        self.steps.append(step)
                        self._by_id[tid] = step
                        emitted.append({"event": "tool_use", "step": dict(step)})
                    elif btype == "text":
                        txt = str(block.get("text") or "").strip()
                        if txt:
                            self._text_parts.append(txt)
        elif ev_type == "user":
            blocks = (obj.get("message") or {}).get("content")
            if isinstance(blocks, list):
                for block in blocks:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    tid = str(block.get("tool_use_id") or "")
                    out_text = _truncate(_extract_tool_result_text(block.get("content")).strip(), self.max_step_output)
                    is_err = bool(block.get("is_error"))
                    target = self._by_id.get(tid)
                    if target is not None:
                        target["output"] = out_text
                        target["is_error"] = is_err
                        emitted.append({"event": "tool_result", "step": dict(target)})
        elif ev_type == "result":
            res = obj.get("result")
            if isinstance(res, str) and res.strip():
                self.result_text = res.strip()

        return emitted

    def final_reply(self, raw_stdout: str) -> str:
        if self.result_text:
            return self.result_text
        if self._text_parts:
            return "\n\n".join(self._text_parts)
        return raw_stdout.strip()


def _make_turn(
    round_num: int,
    prompt: str,
    *,
    status: str = "running",
    started_at: str = "",
) -> dict[str, Any]:
    return {
        "round": int(round_num),
        "prompt": prompt,
        "steps": [],
        "reply": "",
        "error": "",
        "exit_code": None,
        "diff_summary": "",
        "status": status,
        "started_at": started_at,
        "finished_at": "",
    }


def _job_title(job: WorkerJob) -> str:
    if (job.title or "").strip():
        return job.title.strip()
    first = (job.prompt or "").strip().splitlines()[0].strip() if (job.prompt or "").strip() else ""
    for prefix in ("目标：", "目标:", "背景：", "背景:"):
        if first.startswith(prefix):
            first = first[len(prefix) :].strip()
    if not first:
        return f"{job.agent} 任务"
    return first[:24] + ("…" if len(first) > 24 else "")


def _is_self_repo(cwd: str) -> bool:
    try:
        target = Path(cwd).expanduser().resolve()
        root = SELF_REPO_ROOT.resolve()
        return target == root or root in target.parents
    except OSError:
        return False


def _job_dict(job: WorkerJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "agent": job.agent,
        "title": _job_title(job),
        "is_self_repo": _is_self_repo(job.cwd),
        "cwd": job.cwd,
        "prompt": job.prompt,
        "status": job.status,
        "branch_name": job.branch_name,
        "worktree_path": job.worktree_path,
        "base_sha": job.base_sha,
        "session_id": job.session_id,
        "rounds": job.rounds,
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
    """管理外部 CLI Agent（claude / codex）的隔离 Worktree 执行、多轮协作评审与合并审批。"""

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
        on_trace: TraceCallback | None = None,
    ) -> None:
        self.engine = engine
        self.on_event = on_event
        self.on_trace = on_trace
        raw_dirs = allowed_dirs if allowed_dirs is not None else [DEFAULT_SANDBOX_DIR]
        self.allowed_dirs: list[Path] = [Path(d).expanduser().resolve() for d in raw_dirs]
        self._allowed_dirs_provider = allowed_dirs_provider
        self.auto_run_worktree = auto_run_worktree
        self.timeout_seconds = timeout_seconds
        self.max_output_chars = max_output_chars
        self._custom_runner = runner is not None
        self._runner = runner or subprocess.run
        self._git_runner = git_runner or subprocess.run
        self._tasks: set[asyncio.Task[None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._recover_stale_jobs()

    def _recover_stale_jobs(self) -> int:
        """启动时清理上次进程退出/重启遗留的僵尸 running 任务，避免前端永久显示执行中。"""
        now_iso = _utc_now().isoformat()
        recovered = 0
        try:
            with Session(self.engine) as session:
                repo = WorkerJobRepository(session)
                for job in repo.list_jobs(limit=100, status="running"):
                    job.status = "failed"
                    job.error = job.error or "interrupted_by_restart"
                    job.finished_at = now_iso
                    conv = list(job.conversation or [])
                    if conv and conv[-1].get("status") == "running":
                        conv[-1] = {**conv[-1], "status": "failed", "error": job.error, "finished_at": now_iso}
                        job.conversation = conv
                    repo.save_job(job)
                    recovered += 1
        except Exception:
            pass
        return recovered

    @classmethod
    def from_env(
        cls,
        engine: Engine,
        on_event: EventCallback,
        *,
        allowed_dirs_provider: AllowedDirsProvider | None = None,
        auto_run_worktree: bool = True,
        on_trace: TraceCallback | None = None,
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
            on_trace=on_trace,
        )

    def _emit_trace(self, payload: dict[str, Any]) -> None:
        if self.on_trace is None:
            return
        try:
            self.on_trace({"type": "worker_trace", **payload})
        except Exception:
            pass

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
        extra: dict[str, Any] = {}
        if self._git_runner is subprocess.run:
            extra["encoding"] = "utf-8"
            extra["errors"] = "replace"
            no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if no_window:
                extra["creationflags"] = no_window
        return self._git_runner(
            ["git", *args],
            cwd=str(cwd),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
            **extra,
        )

    def _find_git_root(self, cwd: Path) -> Path | None:
        res = self._git(["rev-parse", "--show-toplevel"], cwd, timeout=10)
        if res.returncode != 0:
            return None
        top = _to_text(res.stdout).strip()
        return Path(top).resolve() if top else None

    def _spawn_execution(
        self,
        job_id: int,
        *,
        prompt_override: str | None = None,
        is_followup: bool = False,
    ) -> None:
        task = asyncio.create_task(
            self._execute_and_report(job_id, prompt_override=prompt_override, is_followup=is_followup)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _schedule_execution(
        self,
        job_id: int,
        *,
        prompt_override: str | None = None,
        is_followup: bool = False,
    ) -> bool:
        try:
            asyncio.get_running_loop()
            self._spawn_execution(job_id, prompt_override=prompt_override, is_followup=is_followup)
            return True
        except RuntimeError:
            if self._loop is not None and self._loop.is_running():
                self._loop.call_soon_threadsafe(
                    lambda: self._spawn_execution(job_id, prompt_override=prompt_override, is_followup=is_followup)
                )
                return True
            return False

    def request_job(self, agent: str, cwd: str, prompt: str, title: str = "") -> dict[str, Any]:
        """创建委派任务：worktree 模式下自动隔离执行，否则创建待审批记录。"""
        agent_key = (agent or "").strip().lower()
        if agent_key not in _SUPPORTED_AGENTS:
            raise ValueError(f"unsupported_agent: {agent}")
        task_prompt = (prompt or "").strip()
        if not task_prompt:
            raise ValueError("empty_prompt")
        task_title = (title or "").strip()[:40]
        resolved_cwd = self._validate_cwd(cwd)

        if not self.auto_run_worktree:
            with Session(self.engine) as session:
                job = WorkerJobRepository(session).add_job(
                    WorkerJob(
                        agent=agent_key,
                        title=task_title,
                        cwd=str(resolved_cwd),
                        prompt=task_prompt,
                        status="pending_approval",
                        conversation=[_make_turn(1, task_prompt, status="pending_approval")],
                    )
                )
                return _job_dict(job)

        repo_root = self._find_git_root(resolved_cwd)
        if repo_root is None:
            raise ValueError("cwd_not_git_repo")

        now_iso = _utc_now().isoformat()
        with Session(self.engine) as session:
            repo = WorkerJobRepository(session)
            job = repo.add_job(
                WorkerJob(
                    agent=agent_key,
                    title=task_title,
                    cwd=str(resolved_cwd),
                    prompt=task_prompt,
                    status="running",
                    session_id=str(uuid.uuid4()) if agent_key in ("claude", "pi", "agy") else "",
                    rounds=1,
                    started_at=now_iso,
                    conversation=[_make_turn(1, task_prompt, status="running", started_at=now_iso)],
                )
            )
            assert job.id is not None
            job.branch_name = f"agent/job-{job.id}"
            job.worktree_path = str(repo_root / _WORKTREE_ROOT_NAME / f"job-{job.id}")
            saved = repo.save_job(job)
            snapshot = _job_dict(saved)

        self._emit_trace(
            {
                "job_id": int(snapshot["id"]),
                "round": 1,
                "event": "round_start",
                "prompt": task_prompt,
                "started_at": now_iso,
            }
        )
        self._schedule_execution(int(snapshot["id"]))
        return snapshot

    def continue_job(self, job_id: int, feedback: str) -> dict[str, Any]:
        """在同一个 worktree 分支与子 Agent 会话中发起下一轮修改意见（多轮协作）。"""
        note = (feedback or "").strip()
        if not note:
            raise ValueError("empty_feedback")

        now_iso = _utc_now().isoformat()
        with Session(self.engine) as session:
            repo = WorkerJobRepository(session)
            job = repo.get_job(int(job_id))
            if job is None:
                raise KeyError("job_not_found")
            if job.status not in {"succeeded", "failed"}:
                raise ValueError(f"invalid_job_status: {job.status}")
            if not job.worktree_path or not job.branch_name or not Path(job.worktree_path).is_dir():
                raise ValueError("worktree_not_available")
            turns = list(job.conversation or [])
            if not turns and job.prompt:
                turns.append(
                    {
                        **_make_turn(1, job.prompt, status=job.status, started_at=job.started_at),
                        "reply": job.output_summary,
                        "error": job.error,
                        "exit_code": job.exit_code,
                        "diff_summary": job.diff_summary,
                        "finished_at": job.finished_at,
                    }
                )
            job.rounds = int(job.rounds or 1) + 1
            job.status = "running"
            job.error = ""
            turns.append(_make_turn(job.rounds, note, status="running", started_at=now_iso))
            job.conversation = turns
            saved = repo.save_job(job)
            snapshot = _job_dict(saved)

        self._emit_trace(
            {
                "job_id": int(job_id),
                "round": int(snapshot["rounds"]),
                "event": "round_start",
                "prompt": note,
                "started_at": now_iso,
            }
        )
        self._schedule_execution(int(job_id), prompt_override=note, is_followup=True)
        return snapshot

    def get_job_conversation(self, job_id: int) -> dict[str, Any]:
        """返回指定任务按轮次记录的氢仔 ↔ 子 Agent 交互轨迹（兼容历史旧任务兜底）。"""
        with Session(self.engine) as session:
            job = WorkerJobRepository(session).get_job(int(job_id))
            if job is None:
                raise KeyError("job_not_found")
            turns = [dict(t) for t in (job.conversation or []) if isinstance(t, dict)]
            if not turns and (job.prompt or job.output_summary or job.error):
                turns = [
                    {
                        **_make_turn(1, job.prompt, status=job.status, started_at=job.started_at),
                        "reply": job.output_summary,
                        "error": job.error,
                        "exit_code": job.exit_code,
                        "diff_summary": job.diff_summary,
                        "finished_at": job.finished_at,
                    }
                ]
            has_diff = bool(job.branch_name and job.worktree_path and Path(job.worktree_path).is_dir())
            return {
                "job_id": int(job.id or job_id),
                "title": _job_title(job),
                "agent": job.agent,
                "status": job.status,
                "branch_name": job.branch_name,
                "rounds": int(job.rounds or 1),
                "has_diff": has_diff,
                "turns": turns,
            }

    def inspect_job_diff(self, job_id: int, path: str = "", max_chars: int = 12000) -> dict[str, Any]:
        """查看指定任务隔离 worktree 相对基线的完整提交记录与 git diff，供氢仔审核。"""
        with Session(self.engine) as session:
            job = WorkerJobRepository(session).get_job(int(job_id))
            if job is None:
                raise KeyError("job_not_found")
            wt_str = job.worktree_path
            branch_name = job.branch_name
            base_sha = job.base_sha
            rounds = job.rounds
            status = job.status

        if not wt_str or not Path(wt_str).is_dir():
            raise ValueError("worktree_not_available")
        wt_root = Path(wt_str)
        diff_range = f"{base_sha}..HEAD" if base_sha else "HEAD~1..HEAD"

        log_res = self._git(["log", "--oneline", diff_range], wt_root, timeout=15)
        stat_res = self._git(["diff", "--stat", diff_range], wt_root, timeout=15)

        diff_args = ["diff", diff_range]
        clean_path = (path or "").strip()
        if clean_path:
            if clean_path.startswith("-") or ".." in Path(clean_path).parts:
                raise ValueError("invalid_diff_path")
            diff_args.extend(["--", clean_path])
        diff_res = self._git(diff_args, wt_root, timeout=15)

        limit = max(500, min(int(max_chars), 20000))
        raw_diff = _to_text(diff_res.stdout).strip()
        return {
            "job_id": int(job_id),
            "status": status,
            "branch_name": branch_name,
            "rounds": rounds,
            "commits": _to_text(log_res.stdout).strip(),
            "diff_stat": _to_text(stat_res.stdout).strip(),
            "diff": _truncate(raw_diff, limit),
            "truncated": len(raw_diff) > limit,
        }

    def read_job_file(self, job_id: int, path: str, max_chars: int = 40000) -> dict[str, Any]:
        """读取指定任务隔离 worktree 内的完整源码文件（只读、防越界）。"""
        clean_path = (path or "").strip()
        if not clean_path or clean_path.startswith("-") or ".." in Path(clean_path).parts:
            raise ValueError("invalid_file_path")
        with Session(self.engine) as session:
            job = WorkerJobRepository(session).get_job(int(job_id))
            if job is None:
                raise KeyError("job_not_found")
            wt_str = job.worktree_path
        if not wt_str or not Path(wt_str).is_dir():
            raise ValueError("worktree_not_available")
        wt_root = Path(wt_str).resolve()
        target = (wt_root / clean_path).resolve()
        if target != wt_root and wt_root not in target.parents:
            raise ValueError("path_not_allowed")
        if not target.is_file():
            raise ValueError("file_not_found")
        name_lower = target.name.lower()
        if name_lower in {".env", "llm_config.json", "id_rsa", "id_ed25519"} or name_lower.startswith(".env.") or ".git" in target.parts:
            raise ValueError("sensitive_file_blocked")
        text = target.read_text(encoding="utf-8", errors="replace")
        limit = max(1000, min(int(max_chars), 100000))
        return {
            "job_id": int(job_id),
            "path": clean_path,
            "total_lines": len(text.splitlines()),
            "content": text[:limit],
            "truncated": len(text) > limit,
        }

    def list_jobs(self, *, limit: int = 20, status: str | None = None) -> list[dict[str, Any]]:
        with Session(self.engine) as session:
            rows = WorkerJobRepository(session).list_jobs(limit=limit, status=status)
            return [_job_dict(r) for r in rows]

    async def run_job(
        self,
        job_id: int,
        *,
        prompt_override: str | None = None,
        is_followup: bool = False,
    ) -> None:
        """供无绑定事件循环的测试显式执行已创建的 running 任务。"""
        await self._execute_and_report(job_id, prompt_override=prompt_override, is_followup=is_followup)

    async def approve_job(self, job_id: int, *, now: datetime | None = None) -> dict[str, Any]:
        """批准待审批任务并在后台异步执行，立即返回 running 状态。"""
        with Session(self.engine) as session:
            repo = WorkerJobRepository(session)
            job = repo.get_job(job_id)
            if job is None:
                raise KeyError("job_not_found")
            if job.status != "pending_approval":
                raise ValueError(f"invalid_job_status: {job.status}")
            now_iso = _utc_now(now).isoformat()
            job.status = "running"
            job.started_at = now_iso
            turns = [dict(t) for t in (job.conversation or []) if isinstance(t, dict)]
            if turns:
                turns[-1]["status"] = "running"
                turns[-1]["started_at"] = now_iso
            else:
                turns = [_make_turn(1, job.prompt, status="running", started_at=now_iso)]
            job.conversation = turns
            saved = repo.save_job(job)
            snapshot = _job_dict(saved)

        self._emit_trace(
            {
                "job_id": job_id,
                "round": int(snapshot["rounds"]),
                "event": "round_start",
                "prompt": snapshot["prompt"],
                "started_at": now_iso,
            }
        )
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
                content=f"用户拒绝了让 {snapshot['agent']} 处理「{snapshot['title']}」：{snapshot['error']}",
                kind="event",
                source="external",
                priority=EventPriority.HIGH,
                tags=["worker", snapshot["agent"], "rejected"],
                metadata={"job_id": snapshot["id"], "title": snapshot["title"], "status": "rejected"},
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
                content=f"用户已批准把「{snapshot['title']}」的改动合并进当前分支，临时工作树已清理。",
                kind="event",
                source="external",
                priority=EventPriority.HIGH,
                tags=["worker", agent, "merged"],
                metadata={"job_id": job_id, "title": snapshot["title"], "status": "merged", "branch_name": branch_name},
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
                content=f"用户已丢弃「{snapshot['title']}」的改动并清理了临时工作树。",
                kind="event",
                source="external",
                priority=EventPriority.HIGH,
                tags=["worker", agent, "discarded"],
                metadata={"job_id": job_id, "title": snapshot["title"], "status": "discarded", "branch_name": branch_name},
            )
        )
        return snapshot

    async def _execute_and_report(
        self,
        job_id: int,
        *,
        prompt_override: str | None = None,
        is_followup: bool = False,
    ) -> None:
        with Session(self.engine) as session:
            job = WorkerJobRepository(session).get_job(job_id)
            if job is None:
                return
            agent = job.agent
            cwd = Path(job.cwd)
            prompt = (prompt_override if prompt_override is not None else job.prompt).strip()
            branch_name = job.branch_name
            worktree_path = job.worktree_path
            base_sha = job.base_sha
            session_id = job.session_id
            rounds = int(job.rounds or 1)

        cmd = _build_cli_cmd(agent, prompt, session_id=session_id, resume=is_followup)
        status = "failed"
        exit_code: int | None = None
        output_summary = ""
        diff_summary = ""
        error = ""
        exec_cwd = cwd
        repo_root: Path | None = None
        worktree_ready = False

        if branch_name and worktree_path:
            repo_root = self._find_git_root(cwd)
            if repo_root is None:
                error = "cwd_not_git_repo"
            elif is_followup:
                wt_path = Path(worktree_path)
                if not wt_path.is_dir():
                    error = "worktree_not_available"
                else:
                    rel = cwd.relative_to(repo_root) if cwd != repo_root else Path(".")
                    exec_cwd = (wt_path / rel).resolve()
                    worktree_ready = True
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
                    worktree_ready = True
                except Exception as exc:
                    error = str(exc)

        parser = _ClaudeStreamParser()
        exec_cmd = list(cmd)
        if not self._custom_runner and exec_cmd:
            exec_cmd[0] = _resolve_cli_executable(exec_cmd[0])
        if not error:
            if not self._custom_runner and agent == "claude":
                raw_lines: list[str] = []

                async def _invoke_streaming() -> tuple[int, str, str]:
                    extra: dict[str, Any] = {}
                    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    if no_window:
                        extra["creationflags"] = no_window
                    proc = await asyncio.create_subprocess_exec(
                        *exec_cmd,
                        cwd=str(exec_cwd),
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        limit=4 * 1024 * 1024,
                        **extra,
                    )
                    assert proc.stdout is not None and proc.stderr is not None

                    async def _drain_stdout() -> None:
                        while True:
                            line_bytes = await proc.stdout.readline()
                            if not line_bytes:
                                break
                            line_str = line_bytes.decode("utf-8", errors="replace")
                            raw_lines.append(line_str)
                            for tr in parser.feed_line(line_str):
                                self._emit_trace({"job_id": job_id, "round": rounds, **tr})

                    stderr_task = asyncio.create_task(proc.stderr.read())
                    try:
                        await asyncio.wait_for(_drain_stdout(), timeout=self.timeout_seconds)
                        rc = await asyncio.wait_for(proc.wait(), timeout=10)
                        err_bytes = await stderr_task
                        return int(rc), "".join(raw_lines), err_bytes.decode("utf-8", errors="replace")
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
                        stderr_task.cancel()
                        raise subprocess.TimeoutExpired(
                            cmd=cmd,
                            timeout=self.timeout_seconds,
                            output="".join(raw_lines),
                        )

                try:
                    exit_code, stdout_raw, stderr_raw = await _invoke_streaming()
                    reply_text = parser.final_reply(stdout_raw) if parser.parsed_any_json else stdout_raw.strip()
                    output_summary = _truncate(reply_text, self.max_output_chars)
                    if exit_code == 0:
                        status = "succeeded"
                    else:
                        status = "failed"
                        error = _truncate(stderr_raw.strip() or f"exit_code={exit_code}", self.max_output_chars)
                except subprocess.TimeoutExpired as exc:
                    exit_code = -1
                    status = "failed"
                    partial = _to_text(exc.output if hasattr(exc, "output") else exc.stdout).strip()
                    reply_text = parser.final_reply(partial) if parser.parsed_any_json else partial
                    output_summary = _truncate(reply_text, self.max_output_chars)
                    error = f"timeout_after_{self.timeout_seconds}s"
                except FileNotFoundError as exc:
                    status = "failed"
                    error = f"cli_not_found: {exc}"
                except Exception as exc:
                    status = "failed"
                    error = str(exc)
            else:
                def _invoke() -> subprocess.CompletedProcess[str]:
                    extra: dict[str, Any] = {}
                    if not self._custom_runner:
                        extra["stdin"] = subprocess.DEVNULL
                        extra["encoding"] = "utf-8"
                        extra["errors"] = "replace"
                        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        if no_window:
                            extra["creationflags"] = no_window
                    return self._runner(
                        exec_cmd,
                        cwd=str(exec_cwd),
                        text=True,
                        capture_output=True,
                        timeout=self.timeout_seconds,
                        check=False,
                        **extra,
                    )

                try:
                    res = await asyncio.to_thread(_invoke)
                    exit_code = int(res.returncode)
                    stdout = _to_text(res.stdout).strip()
                    stderr = _to_text(res.stderr).strip()
                    if agent == "claude" and stdout:
                        for raw_line in stdout.splitlines():
                            for tr in parser.feed_line(raw_line):
                                self._emit_trace({"job_id": job_id, "round": rounds, **tr})
                    reply_text = parser.final_reply(stdout) if parser.parsed_any_json else stdout
                    output_summary = _truncate(reply_text, self.max_output_chars)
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

        if worktree_ready and repo_root is not None:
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
                                "commit", "-m", f"agent(job-{job_id} r{rounds}): {short_msg}",
                            ],
                            wt_root,
                            timeout=20,
                        )
                    diff_range = f"{base_sha}..HEAD" if base_sha else "HEAD~1..HEAD"
                    diff_res = self._git(["diff", "--stat", diff_range], wt_root, timeout=15)
                    return _truncate(_to_text(diff_res.stdout).strip(), 2000)

                diff_summary = await asyncio.to_thread(_finalize_worktree)
            elif not is_followup:
                # 仅首轮失败时清理空 worktree；多轮续聊失败保留现场以便复查或重试
                await asyncio.to_thread(self._cleanup_worktree, repo_root, worktree_path, branch_name)

        finished_iso = _utc_now().isoformat()
        with Session(self.engine) as session:
            repo = WorkerJobRepository(session)
            current = repo.get_job(job_id)
            if current is None:
                return
            current.status = status
            current.exit_code = exit_code
            current.base_sha = base_sha
            current.output_summary = output_summary
            if diff_summary or not is_followup:
                current.diff_summary = diff_summary
            current.error = error
            current.finished_at = finished_iso
            turns = [dict(t) for t in (current.conversation or []) if isinstance(t, dict)]
            matched_turn: dict[str, Any] | None = None
            for t in reversed(turns):
                if int(t.get("round") or 0) == rounds:
                    matched_turn = t
                    break
            if matched_turn is None:
                matched_turn = _make_turn(rounds, prompt, status=status, started_at=current.started_at)
                turns.append(matched_turn)
            matched_turn["steps"] = [dict(s) for s in parser.steps]
            matched_turn["reply"] = output_summary
            matched_turn["error"] = error
            matched_turn["exit_code"] = exit_code
            matched_turn["diff_summary"] = diff_summary
            matched_turn["status"] = status
            matched_turn["finished_at"] = finished_iso
            current.conversation = turns
            saved_job = repo.save_job(current)
            job_title = _job_title(saved_job)

        self._emit_trace(
            {
                "job_id": job_id,
                "round": rounds,
                "event": "round_end",
                "status": status,
                "reply": output_summary,
                "error": error,
                "diff_summary": diff_summary,
                "finished_at": finished_iso,
            }
        )

        round_note = f"（第 {rounds} 轮）" if rounds > 1 else ""
        if status == "succeeded":
            summary_parts = [f"{agent} 刚把「{job_title}」{round_note}改完了。"]
            if branch_name:
                summary_parts.append(
                    f"你可以调用 inspect_worker_diff(job_id={job_id}) 审阅改动；"
                    f"还要继续改就调用 continue_worker_job(job_id={job_id})，满意了就告诉用户可以在任务面板点「批准合并」。"
                )
        else:
            summary_parts = [f"{agent} 处理「{job_title}」{round_note}时出错了。"]
        if diff_summary:
            summary_parts.append(f"代码改动：\n{diff_summary}")
        if output_summary or error:
            summary_parts.append(f"回报摘要：{output_summary or error}")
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
                    "title": job_title,
                    "status": status,
                    "rounds": rounds,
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
        """构造挂载给 MindLoop 的派活、审阅与多轮协作工具。"""
        desc = (
            "向外部编码代理（claude / codex）派发写代码与写单测任务。"
            "会在目标 Git 仓库的独立 worktree 分支中隔离执行（绝不碰用户当前工作区）；"
            f"你自己的本体源码位于 {SELF_REPO_ROOT}（若在白名单内，你可以读自己源码并派 claude 给自己升级能力）。"
            "派活时应明确要求对方顺带编写并跑通单测；完成后你应调用 inspect_worker_diff 审阅改动，"
            "不满意就用 continue_worker_job 多轮沟通，验收满意后再让用户在任务面板点「批准合并」。"
        )
        return [
            ToolSpec(
                name="dispatch_worker",
                description=desc,
                parameters={
                    "type": "object",
                    "properties": {
                        "agent": {"type": "string", "enum": ["claude", "codex", "pi", "agy"], "description": "执行器名称（支持 claude / codex / pi / agy）"},
                        "title": {"type": "string", "description": "一句简短人话概括这次要改什么（如「给联网工具加 HN 搜索」），便于在列表与对话中自然指代"},
                        "cwd": {"type": "string", "description": "白名单内的 Git 项目绝对路径"},
                        "prompt": {"type": "string", "description": "完整需求与验收标准（含要求编写并运行单测）"},
                    },
                    "required": ["agent", "cwd", "prompt"],
                },
                handler=self.request_job,
                high_risk=True,
            ),
            ToolSpec(
                name="inspect_worker_diff",
                description="查看指定委派任务在隔离 worktree 中相对基线的真实 git diff 与提交记录，用于 Code Review 验收。",
                parameters={
                    "type": "object",
                    "properties": {
                        "job_id": {"type": "integer", "description": "任务 ID"},
                        "path": {"type": "string", "description": "可选，仅看某个文件/目录的 diff", "default": ""},
                        "max_chars": {"type": "integer", "default": 12000},
                    },
                    "required": ["job_id"],
                },
                handler=self.inspect_job_diff,
            ),
            ToolSpec(
                name="continue_worker_job",
                description="在同一任务、同一 worktree 分支和同一个 claude 会话中继续发送审核意见或补充需求，支持多轮打磨。",
                parameters={
                    "type": "object",
                    "properties": {
                        "job_id": {"type": "integer", "description": "要继续协作的任务 ID"},
                        "feedback": {"type": "string", "description": "你的审核意见、发现的问题或下一步修改要求"},
                    },
                    "required": ["job_id", "feedback"],
                },
                handler=self.continue_job,
                high_risk=True,
            ),
            ToolSpec(
                name="list_worker_jobs",
                description="查询最近的外部 Agent 改代码任务状态、轮次、隔离分支与 diff 摘要。",
                parameters={
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "default": 10},
                    },
                },
                handler=lambda limit=10: self.list_jobs(limit=max(1, min(int(limit), 50))),
            ),
        ]
