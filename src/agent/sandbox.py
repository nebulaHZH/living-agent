"""常驻 Docker 沙箱与受控文件/Python 工具集。"""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import subprocess
from typing import Any

from src.agent.llm import ToolSpec

DEFAULT_SANDBOX_DIR = Path(__file__).resolve().parents[2] / "data" / "sandbox"

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if limit <= 0:
        return "", bool(text)
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _to_text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


class DockerSandbox:
    """挂载宿主机目录到常驻 Docker 容器，提供文件 3 件套与 Python 执行。"""

    def __init__(
        self,
        *,
        root_dir: str | Path = DEFAULT_SANDBOX_DIR,
        container_name: str = "living-agent-sandbox",
        image: str = "python:3.11-slim",
        network_mode: str = "bridge",
        proxy_url: str = "",
        memory_limit: str = "512m",
        cpu_limit: str = "1",
        pids_limit: int = 64,
        max_output_chars: int = 8000,
        max_timeout_seconds: int = 60,
        runner: CommandRunner | None = None,
        on_agent_write: Callable[[Path], None] | None = None,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.container_name = container_name
        self.image = image
        self.network_mode = (network_mode or "bridge").strip()
        self.proxy_url = (proxy_url or "").strip()
        self.memory_limit = memory_limit
        self.cpu_limit = cpu_limit
        self.pids_limit = pids_limit
        self.max_output_chars = max_output_chars
        self.max_timeout_seconds = max_timeout_seconds
        self._runner = runner or subprocess.run
        self.on_agent_write = on_agent_write

    @classmethod
    def from_env(cls) -> DockerSandbox:
        root_dir = os.getenv("SANDBOX_DIR", "").strip() or DEFAULT_SANDBOX_DIR
        container = os.getenv("SANDBOX_CONTAINER", "").strip() or "living-agent-sandbox"
        image = os.getenv("SANDBOX_IMAGE", "").strip() or "python:3.11-slim"
        network_mode = os.getenv("SANDBOX_NETWORK", "bridge").strip() or "bridge"
        proxy_url = os.getenv("SANDBOX_PROXY", "").strip()
        return cls(
            root_dir=root_dir,
            container_name=container,
            image=image,
            network_mode=network_mode,
            proxy_url=proxy_url,
        )

    def _resolve(self, rel_path: str) -> Path:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        root = self.root_dir.resolve()
        target = (root / rel_path).resolve()
        if target != root and root not in target.parents:
            raise ValueError("path_escapes_sandbox")
        return target

    def list_files(self, path: str = ".") -> list[dict[str, Any]]:
        target = self._resolve(path)
        if not target.exists():
            raise FileNotFoundError(f"path_not_found: {path}")
        if not target.is_dir():
            raise NotADirectoryError(f"not_a_directory: {path}")

        root = self.root_dir.resolve()
        items: list[dict[str, Any]] = []
        for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name)):
            items.append(
                {
                    "name": entry.name,
                    "path": str(entry.resolve().relative_to(root)),
                    "is_dir": entry.is_dir(),
                    "size": entry.stat().st_size if entry.is_file() else 0,
                }
            )
        return items

    def list_all_files(self) -> list[dict[str, Any]]:
        """递归列出沙箱内所有非隐藏普通文件（目录不存在时返回空列表）。"""
        if not self.root_dir.exists():
            return []
        root = self.root_dir.resolve()
        items: list[dict[str, Any]] = []
        for entry in root.rglob("*"):
            if not entry.is_file():
                continue
            rel = entry.relative_to(root)
            if any(part.startswith(".") for part in rel.parts):
                continue
            items.append({"name": entry.name, "path": str(rel), "size": entry.stat().st_size})
        items.sort(key=lambda item: item["path"])
        return items

    def read_file(self, path: str, max_chars: int | None = None) -> dict[str, Any]:
        target = self._resolve(path)
        if not target.is_file():
            raise FileNotFoundError(f"file_not_found: {path}")
        limit = self.max_output_chars if max_chars is None else max(1, min(int(max_chars), self.max_output_chars))
        raw = target.read_text(encoding="utf-8", errors="replace")
        content, truncated = _truncate(raw, limit)
        return {
            "path": str(target.relative_to(self.root_dir.resolve())),
            "content": content,
            "truncated": truncated,
        }

    def delete_file(self, path: str) -> dict[str, Any]:
        """删除沙箱内指定文件，并顺手清理由此变空的子目录。"""
        root = self.root_dir.resolve()
        target = self._resolve(path)
        if target == root or not target.is_file():
            raise FileNotFoundError(f"file_not_found: {path}")
        rel = str(target.relative_to(root))
        target.unlink()
        parent = target.parent
        while parent != root and parent.is_dir():
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return {"deleted": True, "path": rel}

    def write_file(self, path: str, content: str) -> dict[str, Any]:
        target = self._resolve(path)
        if target == self.root_dir.resolve():
            raise ValueError("invalid_file_path")
        target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        target.write_bytes(data)
        if self.on_agent_write is not None:
            self.on_agent_write(target)
        return {
            "path": str(target.relative_to(self.root_dir.resolve())),
            "bytes": len(data),
        }

    def write_bytes(
        self,
        path: str,
        data: bytes,
        *,
        max_bytes: int = 20 * 1024 * 1024,
    ) -> dict[str, Any]:
        """写入外部上传的原始字节（不触发 on_agent_write，允许 Watcher 感知）。"""
        if len(data) > max_bytes:
            raise ValueError("file_too_large")
        target = self._resolve(path)
        if target == self.root_dir.resolve():
            raise ValueError("invalid_file_path")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return {
            "path": str(target.relative_to(self.root_dir.resolve())),
            "bytes": len(data),
        }

    def _run_cmd(self, cmd: list[str], *, input_text: str | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        extra: dict[str, Any] = {}
        if self._runner is subprocess.run:
            no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if no_window:
                extra["creationflags"] = no_window
        try:
            return self._runner(
                cmd,
                input=input_text,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                **extra,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(f"docker_unavailable: {exc}") from exc

    def ensure_running(self) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        inspect_res = self._run_cmd(
            ["docker", "inspect", "-f", "{{.State.Running}}|{{.HostConfig.NetworkMode}}", self.container_name],
            timeout=10,
        )
        if inspect_res.returncode == 0:
            raw_state = (inspect_res.stdout or "").strip()
            parts = raw_state.split("|", 1)
            state = parts[0].strip().lower()
            existing_net = parts[1].strip() if len(parts) > 1 else ""
            # 若已有容器的网络模式与当前期望不一致，删除并按新模式重建（宿主机 /workspace 数据保留）
            if existing_net and existing_net != self.network_mode:
                self._run_cmd(["docker", "rm", "-f", self.container_name], timeout=20)
            else:
                if state == "true":
                    return
                if state == "false":
                    start_res = self._run_cmd(["docker", "start", self.container_name], timeout=20)
                    if start_res.returncode != 0:
                        err = (start_res.stderr or start_res.stdout or "failed_to_start").strip()
                        raise RuntimeError(f"docker_start_failed: {err}")
                    return

        else:
            err = (inspect_res.stderr or inspect_res.stdout or "").strip()
            if "no such object" not in err.lower() and "not found" not in err.lower():
                raise RuntimeError(f"docker_unavailable: {err}")

        root = str(self.root_dir.resolve())
        run_cmd = [
            "docker",
            "run",
            "-d",
            "--name",
            self.container_name,
            "--network",
            self.network_mode,
            "--memory",
            self.memory_limit,
            "--cpus",
            self.cpu_limit,
            "--pids-limit",
            str(self.pids_limit),
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "-w",
            "/workspace",
            "-v",
            f"{root}:/workspace",
        ]
        if self.proxy_url:
            run_cmd.extend(
                [
                    "--add-host",
                    "host.docker.internal:host-gateway",
                    "-e",
                    f"HTTP_PROXY={self.proxy_url}",
                    "-e",
                    f"HTTPS_PROXY={self.proxy_url}",
                    "-e",
                    "NO_PROXY=localhost,127.0.0.1,.local",
                ]
            )
        run_cmd.extend([self.image, "sleep", "infinity"])
        run_res = self._run_cmd(run_cmd, timeout=60)
        if run_res.returncode != 0:
            run_err = (run_res.stderr or run_res.stdout or "failed_to_run").strip()
            raise RuntimeError(f"docker_run_failed: {run_err}")

    def run_python(self, code: str, timeout_seconds: int = 30) -> dict[str, Any]:
        timeout = max(1, min(int(timeout_seconds), self.max_timeout_seconds))
        self.ensure_running()
        cmd = ["docker", "exec", "-i", "-w", "/workspace", self.container_name, "python3", "-"]
        extra: dict[str, Any] = {}
        if self._runner is subprocess.run:
            no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if no_window:
                extra["creationflags"] = no_window
        try:
            res = self._runner(
                cmd,
                input=code,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                **extra,
            )
        except subprocess.TimeoutExpired as exc:
            stdout, _ = _truncate(_to_text(exc.stdout), self.max_output_chars)
            stderr, _ = _truncate(_to_text(exc.stderr), self.max_output_chars)
            return {
                "exit_code": -1,
                "stdout": stdout,
                "stderr": stderr,
                "timed_out": True,
            }
        except FileNotFoundError as exc:
            raise RuntimeError(f"docker_unavailable: {exc}") from exc

        if self.on_agent_write is not None and self.root_dir.exists():
            for entry in self.root_dir.rglob("*"):
                if entry.is_file():
                    self.on_agent_write(entry)

        stdout, out_trunc = _truncate(_to_text(res.stdout), self.max_output_chars)
        stderr, err_trunc = _truncate(_to_text(res.stderr), self.max_output_chars)
        return {
            "exit_code": int(res.returncode),
            "stdout": stdout,
            "stderr": stderr,
            "timed_out": False,
            "truncated": out_trunc or err_trunc,
        }

    def build_tools(self) -> list[ToolSpec]:
        """构造挂载给 MindLoop / LivingAgentService 的 4 个沙箱工具。"""
        return [
            ToolSpec(
                name="sandbox_list_files",
                description="查看你工作台目录（/workspace）里放了哪些文件。",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "相对路径，默认 '.'", "default": "."},
                    },
                },
                handler=self.list_files,
            ),
            ToolSpec(
                name="sandbox_read_file",
                description="打开并阅读工作台（/workspace）里的文本文件。",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "相对文件路径"},
                        "max_chars": {"type": "integer", "description": "最大返回字符数", "default": 8000},
                    },
                    "required": ["path"],
                },
                handler=self.read_file,
            ),
            ToolSpec(
                name="sandbox_write_file",
                description="在工作台（/workspace）里写文件或保存草稿脚本。",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "相对文件路径"},
                        "content": {"type": "string", "description": "UTF-8 文本内容"},
                    },
                    "required": ["path"],
                },
                handler=self.write_file,
                high_risk=True,
            ),
            ToolSpec(
                name="sandbox_run_python",
                description="在你的工作台（/workspace）里运行一段 Python 3 脚本来做计算、解析文件或验证想法。",
                parameters={
                    "type": "object",
                    "properties": {
                        "code": {"type": "string", "description": "要执行的 Python 代码"},
                        "timeout_seconds": {"type": "integer", "description": "超时秒数（上限 60）", "default": 30},
                    },
                    "required": ["code"],
                },
                handler=self.run_python,
                high_risk=True,
            ),
        ]
