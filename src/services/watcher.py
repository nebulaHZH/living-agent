"""轻量沙箱目录轮询监听（检测外部新增/修改文件并抑制 Agent 自激）。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from pathlib import Path
from typing import Any

from src.domain.event import EventPriority, IncomingEvent

logger = logging.getLogger(__name__)


class SandboxWatcher:
    """定期扫描沙箱目录，发现外部文件变化时投递事件到 MindLoop。"""

    def __init__(
        self,
        root_dir: Path,
        on_event: Callable[[IncomingEvent], Awaitable[Any]],
        *,
        interval_seconds: float = 3.0,
        target_resolver: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.on_event = on_event
        self.interval_seconds = interval_seconds
        self.target_resolver = target_resolver
        self._snapshot: dict[str, tuple[int, int]] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop = False

    def _scan(self) -> dict[str, tuple[int, int]]:
        if not self.root_dir.exists():
            return {}
        root = self.root_dir.resolve()
        found: dict[str, tuple[int, int]] = {}
        for entry in root.rglob("*"):
            if not entry.is_file():
                continue
            rel = entry.relative_to(root)
            if any(part.startswith(".") for part in rel.parts) or (rel.parts and rel.parts[0] == "attachments"):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            found[str(rel)] = (st.st_mtime_ns, st.st_size)
        return found

    def init_baseline(self) -> None:
        """记录启动时的文件基线，避免对已有旧文件误报。"""
        self._snapshot = self._scan()

    def mark_self_written(self, path: Path) -> None:
        """将 Agent 自己写入的文件同步进基线，防止自激唤醒。"""
        try:
            root = self.root_dir.resolve()
            resolved = path.resolve()
            rel = str(resolved.relative_to(root))
            st = resolved.stat()
        except (OSError, ValueError):
            return
        self._snapshot[rel] = (st.st_mtime_ns, st.st_size)

    async def scan_once(self) -> list[IncomingEvent]:
        """执行一次快照对比，并为每个新增/变更文件投递事件。"""
        current = self._scan()
        events: list[IncomingEvent] = []
        for rel_path, meta in sorted(current.items()):
            prev = self._snapshot.get(rel_path)
            if prev == meta:
                continue
            change = "created" if prev is None else "modified"
            verb = "多了" if change == "created" else "更新了"
            target_channel, target_session_id = (
                self.target_resolver() if self.target_resolver is not None else ("sandbox", "watcher")
            )
            ev = IncomingEvent(
                channel=target_channel or "web",
                session_id=target_session_id or "default",
                sender="",
                content=f"工作台桌面上刚{verb}一份文件：{rel_path}（{meta[1]} 字节）",
                kind="event",
                source="external",
                priority=EventPriority.NORMAL,
                tags=["sandbox", "file"],
                metadata={"path": rel_path, "change": change, "size": meta[1]},
            )
            await self.on_event(ev)
            events.append(ev)
        self._snapshot = current
        return events

    async def _loop(self) -> None:
        while not self._stop:
            try:
                await asyncio.sleep(self.interval_seconds)
                await self.scan_once()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("SandboxWatcher scan failed")

    async def start(self) -> None:
        self._stop = False
        self.init_baseline()
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
