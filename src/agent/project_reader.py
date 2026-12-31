"""本地项目白名单只读工具（供氢仔直接查看代码与 Git 状态，不开放写权限）。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
import subprocess
from typing import Any

from src.agent.llm import ToolSpec

_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".living-agent-worktrees", ".mypy_cache"}
_SENSITIVE_NAMES = {".env", "llm_config.json", "id_rsa", "id_ed25519"}
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


def _is_sensitive(path: Path) -> bool:
    name = path.name.lower()
    if name in _SENSITIVE_NAMES or name.startswith(".env."):
        return True
    if name.endswith(_SENSITIVE_SUFFIXES):
        return True
    return ".git" in path.parts


class ProjectReader:
    """在白名单项目目录内提供只读列目录、读文件与 Git 状态查询。"""

    def __init__(self, get_allowed_dirs: Callable[[], Sequence[str | Path]]) -> None:
        self._get_allowed_dirs = get_allowed_dirs

    def allowed_roots(self) -> list[Path]:
        roots: list[Path] = []
        for raw in self._get_allowed_dirs():
            p = Path(raw).expanduser().resolve()
            if p.is_dir() and p not in roots:
                roots.append(p)
        return roots

    def _resolve(self, raw_path: str) -> Path:
        roots = self.allowed_roots()
        if not roots:
            raise ValueError("no_allowed_project_dirs")
        cleaned = (raw_path or "").strip()
        if not cleaned:
            return roots[0]
        candidate = Path(cleaned).expanduser()
        target = (candidate if candidate.is_absolute() else roots[0] / candidate).resolve()
        if not any(target == root or root in target.parents for root in roots):
            raise ValueError("path_not_allowed")
        return target

    def list_files(self, path: str = "", max_entries: int = 80) -> dict[str, Any]:
        roots = self.allowed_roots()
        if not path.strip():
            return {
                "allowed_dirs": [str(r) for r in roots],
                "hint": "传入其中某个目录路径即可查看文件列表；如需开放更多目录，请让用户在「设置」中添加。",
            }
        target = self._resolve(path)
        if not target.is_dir():
            raise ValueError("not_a_directory")
        limit = max(1, min(int(max_entries), 200))
        entries: list[dict[str, Any]] = []
        for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if child.name in _SKIP_DIRS:
                continue
            entries.append({"name": child.name, "type": "dir" if child.is_dir() else "file", "path": str(child)})
            if len(entries) >= limit:
                break
        return {"path": str(target), "entries": entries, "truncated": len(entries) >= limit}

    def read_file(self, path: str, start_line: int = 1, end_line: int = 200) -> dict[str, Any]:
        target = self._resolve(path)
        if not target.is_file():
            raise ValueError("file_not_found")
        if _is_sensitive(target):
            raise ValueError("sensitive_file_blocked")
        start = max(1, int(start_line))
        end = max(start, min(int(end_line), start + 299))
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        selected = lines[start - 1 : end]
        numbered = "\n".join(f"{idx}: {line}" for idx, line in enumerate(selected, start=start))
        if len(numbered) > 12000:
            numbered = numbered[:12000] + "\n...(已截断)"
        return {
            "path": str(target),
            "start_line": start,
            "end_line": min(end, len(lines)),
            "total_lines": len(lines),
            "content": numbered,
        }

    def git_status(self, path: str = "") -> dict[str, Any]:
        target = self._resolve(path)
        if not target.is_dir():
            target = target.parent
        extra: dict[str, Any] = {"encoding": "utf-8", "errors": "replace"}
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if no_window:
            extra["creationflags"] = no_window
        status_proc = subprocess.run(
            ["git", "status", "-sb"],
            cwd=str(target),
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
            **extra,
        )
        if status_proc.returncode != 0:
            return {"path": str(target), "is_git_repo": False, "error": status_proc.stderr.strip()}
        log_proc = subprocess.run(
            ["git", "log", "-n", "5", "--oneline"],
            cwd=str(target),
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
            **extra,
        )
        return {
            "path": str(target),
            "is_git_repo": True,
            "status": status_proc.stdout.strip()[:4000],
            "recent_commits": log_proc.stdout.strip()[:2000],
        }

    def build_tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="project_list_files",
                description="列出已开放的本地项目目录或查看指定项目目录下的文件（只读）。不传 path 时返回允许访问的项目根目录列表。",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "项目目录绝对路径（留空列出所有已开放项目）"},
                        "max_entries": {"type": "integer", "default": 80},
                    },
                },
                handler=self.list_files,
            ),
            ToolSpec(
                name="project_read_file",
                description="按行读取白名单本地项目中的源代码或文档文件（只读）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "文件绝对路径"},
                        "start_line": {"type": "integer", "default": 1},
                        "end_line": {"type": "integer", "default": 200},
                    },
                    "required": ["path"],
                },
                handler=self.read_file,
            ),
            ToolSpec(
                name="project_git_status",
                description="查看白名单本地项目的 Git 分支、未提交改动与最近 5 条提交（只读）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "项目目录绝对路径"},
                    },
                },
                handler=self.git_status,
            ),
        ]
