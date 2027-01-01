"""FastAPI 薄层入口：Web 对话台、会话历史、沙箱文件收发、/inbox、/think、/consolidate、/outbox、/ws 与 /status。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
import os
from pathlib import Path
import sys
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.engine import Engine
from sqlmodel import Session

from src.agent.llm import LLMClient, LLMConfigStore, OpenAILLMClient, ToolSpec
from src.agent.persona import MindStreamStore, PersonaStore
from src.agent.project_reader import ProjectReader
from src.agent.sandbox import DockerSandbox
from src.agent.vision import MAX_IMAGE_BYTES, attachments_dir, save_attachment, stored_content
from src.agent.web_tools import WebTools
from src.domain.event import EventPriority, IncomingEvent
from src.interfaces.autostart import get_autostart_status, set_autostart
from src.interfaces.wecom_bridge import start_wecom_bridge, stop_wecom_bridge
from src.services.living import LivingAgentService, _default_mind_stream_store, _outbox_dict
from src.services.mind import MindLoop, should_wake_for_event
from src.services.watcher import SandboxWatcher
from src.services.worker import WorkerManager
from src.storage.db import get_engine, init_db
from src.storage.repositories import MessageRepository, OutboxRepository

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATIC_INDEX = _STATIC_DIR / "index.html"
# 附件回显允许的扩展名 → Content-Type
_ATTACHMENT_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


_NO_CACHE_HEADERS = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"}


class _NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Any) -> Any:
        response = await super().get_response(path, scope)
        response.headers.update(_NO_CACHE_HEADERS)
        return response


class ConsolidateRequest(BaseModel):
    retention_threshold: float = 0.4
    min_chars: int = 20


class RejectJobRequest(BaseModel):
    reason: str = ""


class ContinueJobRequest(BaseModel):
    feedback: str = Field(min_length=1)


class PersonaRequest(BaseModel):
    content: str = Field(min_length=1)


class NoteCreateRequest(BaseModel):
    text: str = Field(min_length=1)
    kind: str = "todo"


class NotePatchRequest(BaseModel):
    done: bool | None = None


class FeedRequest(BaseModel):
    tokens: int = Field(default=200_000, ge=10_000, le=10_000_000)


class AutostartRequest(BaseModel):
    enabled: bool


class SettingsRequest(BaseModel):
    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None
    brain_model: str | None = None
    embedding_api_key: str | None = None
    embedding_base_url: str | None = None
    embedding_model: str | None = None
    wecom_bot_id: str | None = None
    wecom_bot_secret: str | None = None
    allowed_project_dirs: list[str] | None = None
    clear_api_key: bool = False
    clear_embedding_api_key: bool = False
    clear_wecom_bot_secret: bool = False
    daily_token_budget: int | None = None
    hungry_threshold_pct: int | None = None


class InboxRequest(BaseModel):
    channel: str = "web"
    session_id: str = "default"
    content: str = Field(min_length=1)
    sender: str = ""
    kind: str = "message"
    source: str = "external"
    priority: int = int(EventPriority.NORMAL)
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    attachments: list[str] = Field(default_factory=list)  # 图片附件本地路径，缺省兼容旧调用方
    wait: bool = False


def create_app(
    engine: Engine | None = None,
    llm: LLMClient | None = None,
    *,
    enable_background: bool = False,
    external_tools: list[ToolSpec] | None = None,
    sandbox: DockerSandbox | None = None,
    worker_manager: WorkerManager | None = None,
    settings_path: Path | None = None,
    persona_path: Path | None = None,
    mind_stream_path: Path | None = None,
    restart_fn: Callable[[], None] | None = None,
) -> FastAPI:
    """构建 FastAPI 应用；LLM 惰性初始化以便 /、/status、/settings、/jobs 和 /outbox 无需 API Key。"""
    target_engine = engine or get_engine()
    init_db(target_engine)
    cached_llm = llm
    config_store = LLMConfigStore(settings_path) if settings_path is not None else LLMConfigStore()

    def _get_llm() -> LLMClient:
        nonlocal cached_llm
        if cached_llm is None:
            cfg = config_store.load()
            if not cfg["api_key"]:
                raise ValueError("missing_api_key")
            cached_llm = OpenAILLMClient(
                api_key=cfg["api_key"],
                base_url=cfg["base_url"],
                model=cfg["model"],
                brain_model=cfg["brain_model"],
                embedding_api_key=cfg["embedding_api_key"],
                embedding_base_url=cfg["embedding_base_url"],
                embedding_model=cfg["embedding_model"],
            )
        return cached_llm

    sandbox_enabled = os.getenv("ENABLE_SANDBOX", "1").strip().lower() not in {"0", "false", "no"}
    active_sandbox: DockerSandbox | None = sandbox
    if active_sandbox is None and external_tools is None and sandbox_enabled:
        active_sandbox = DockerSandbox.from_env()

    mind_holder: list[MindLoop] = []

    async def _on_worker_event(ev: IncomingEvent) -> Any:
        if mind_holder:
            return await mind_holder[0].submit(ev)
        return None

    def _on_worker_trace(payload: dict[str, Any]) -> None:
        if mind_holder:
            mind_holder[0].broadcast_status(payload)

    workers = worker_manager or WorkerManager.from_env(
        target_engine,
        _on_worker_event,
        allowed_dirs_provider=config_store.load_allowed_dirs,
        on_trace=_on_worker_trace,
    )
    if worker_manager is not None and worker_manager.on_trace is None:
        worker_manager.on_trace = _on_worker_trace
    project_reader = ProjectReader(config_store.load_allowed_dirs)
    web_tools = WebTools()

    if external_tools is not None:
        tools = list(external_tools)
    else:
        tools = (
            (active_sandbox.build_tools() if active_sandbox is not None else [])
            + project_reader.build_tools()
            + web_tools.build_tools()
            + workers.build_tools()
        )

    persona_store = PersonaStore(persona_path) if persona_path is not None else PersonaStore()
    mind_stream_store = MindStreamStore(mind_stream_path) if mind_stream_path is not None else None
    mind = MindLoop(
        target_engine,
        _get_llm,
        quiet_hours=(0, 0),
        external_tools=tools,
        persona_store=persona_store,
        mind_stream_store=mind_stream_store,
    )
    mind_holder.append(mind)

    def _remember_target(channel: str | None, session_id: str | None) -> None:
        mind.set_active_target(channel, session_id)

    watcher: SandboxWatcher | None = None
    if active_sandbox is not None:
        watcher = SandboxWatcher(
            active_sandbox.root_dir,
            mind.submit,
            target_resolver=lambda: mind.last_active_target,
        )
        active_sandbox.on_agent_write = watcher.mark_self_written

    wecom_task: list[asyncio.Task[None] | None] = [None]
    wecom_managed = False  # 仅 lifespan 以 enable_background 启动后，保存设置才会热重启桥
    wecom_lock = asyncio.Lock()

    def _wecom_env() -> dict[str, str]:
        # 配置文件优先、环境变量兜底已在 config_store.load() 内处理；其余变量仍读进程环境
        cfg = config_store.load()
        return {**os.environ, "WECOM_BOT_ID": cfg["wecom_bot_id"], "WECOM_BOT_SECRET": cfg["wecom_bot_secret"]}

    async def _restart_wecom() -> None:
        async with wecom_lock:
            await stop_wecom_bridge(wecom_task[0])
            wecom_task[0] = start_wecom_bridge(_wecom_env())

    def _settings_view() -> dict[str, Any]:
        task = wecom_task[0]
        meta = _get_stream_store().get_metabolism()
        return {
            **config_store.public_view(),
            "wecom_running": task is not None and not task.done(),
            "daily_token_budget": meta["daily_budget"],
            "hungry_threshold_pct": meta["hungry_threshold_pct"],
        }

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal wecom_managed
        workers.bind_loop(asyncio.get_running_loop())
        if enable_background:
            await mind.start()
            if watcher is not None:
                await watcher.start()
            wecom_task[0] = start_wecom_bridge(_wecom_env())
            wecom_managed = True
        try:
            yield
        finally:
            await workers.stop()
            if enable_background:
                wecom_managed = False
                await stop_wecom_bridge(wecom_task[0])  # 先停桥，避免它继续向关闭中的 /inbox 投递
                wecom_task[0] = None
                if watcher is not None:
                    await watcher.stop()
                await mind.stop()

    app = FastAPI(title="living-agent", version="0.1.0", lifespan=lifespan)
    app.state.mind = mind
    app.state.watcher = watcher
    app.state.workers = workers
    app.mount("/static", _NoCacheStaticFiles(directory=str(_STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(
            _STATIC_INDEX.read_text(encoding="utf-8"),
            headers=_NO_CACHE_HEADERS,
        )

    @app.get("/sessions")
    def list_sessions() -> list[dict[str, Any]]:
        with Session(target_engine) as session:
            sessions = MessageRepository(session).list_sessions()
        if not sessions:
            sessions.insert(
                0,
                {
                    "scoped_session_id": "web:default",
                    "channel": "web",
                    "session_id": "default",
                    "title": "新对话",
                    "last_role": "",
                    "last_content": "",
                    "last_at": "",
                },
            )
        return sessions

    @app.delete("/sessions")
    def delete_session(channel: str = "web", session_id: str = "default") -> dict[str, Any]:
        scoped = f"{channel.strip() or 'web'}:{session_id.strip() or 'default'}"
        with Session(target_engine) as session:
            deleted = MessageRepository(session).delete_session(scoped)
        return {"deleted": deleted, "scoped_session_id": scoped}

    @app.get("/messages")
    def list_messages(
        channel: str = "web",
        session_id: str = "default",
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[dict[str, Any]]:
        scoped = f"{channel}:{session_id}"
        with Session(target_engine) as session:
            rows = MessageRepository(session).list_recent(scoped, limit=limit)
            return [
                {"id": r.id, "role": r.role, "content": r.content, "created_at": r.created_at}
                for r in rows
            ]

    @app.get("/sandbox/files")
    def list_sandbox_files() -> list[dict[str, Any]]:
        if active_sandbox is None:
            return []
        return active_sandbox.list_all_files()

    @app.post("/sandbox/upload")
    async def upload_sandbox_file(
        path: str,
        request: Request,
        channel: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if active_sandbox is None:
            raise HTTPException(status_code=503, detail="sandbox_disabled")
        _remember_target(channel, session_id)
        data = await request.body()
        try:
            return active_sandbox.write_bytes(path, data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/attachments")
    async def upload_attachment(file: UploadFile) -> dict[str, Any]:
        """Web 对话台上传图片：落盘到附件目录，返回绝对路径供 /inbox 的 attachments 引用。"""
        data = await file.read(MAX_IMAGE_BYTES + 1)  # 多读 1 字节即可判定超限，不把超大上传全读进内存
        try:
            path = save_attachment(data, uuid4().hex, attachments_dir())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"path": str(path), "name": path.name, "size": len(data)}

    @app.get("/attachments/{name}")
    def get_attachment(name: str) -> FileResponse:
        """按文件名读取已上传的图片附件，供网页对话台回显。"""
        if name in ("", ".", "..") or "/" in name or "\\" in name:
            raise HTTPException(status_code=400, detail="invalid_name")
        media_type = _ATTACHMENT_MEDIA_TYPES.get(Path(name).suffix.lower())
        if media_type is None:
            raise HTTPException(status_code=400, detail="unsupported_type")
        root = attachments_dir().resolve()
        target = (root / name).resolve()
        if not target.is_relative_to(root):
            raise HTTPException(status_code=400, detail="invalid_name")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="file_not_found")
        return FileResponse(
            path=str(target),
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    @app.get("/sandbox/download")
    def download_sandbox_file(path: str) -> FileResponse:
        if active_sandbox is None:
            raise HTTPException(status_code=503, detail="sandbox_disabled")
        try:
            target = active_sandbox._resolve(path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail="file_not_found")
        return FileResponse(path=str(target), filename=target.name)

    @app.get("/sandbox/preview")
    def preview_sandbox_file(path: str) -> dict[str, Any]:
        if active_sandbox is None:
            raise HTTPException(status_code=503, detail="sandbox_disabled")
        try:
            return active_sandbox.read_file(path, max_chars=20000)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/sandbox/file")
    def delete_sandbox_file(path: str) -> dict[str, Any]:
        if active_sandbox is None:
            raise HTTPException(status_code=503, detail="sandbox_disabled")
        try:
            return active_sandbox.delete_file(path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/settings")
    def get_settings() -> dict[str, Any]:
        return _settings_view()

    @app.post("/settings")
    async def save_settings(body: SettingsRequest) -> dict[str, Any]:
        nonlocal cached_llm
        before = config_store.load()
        config_store.save(
            api_key=body.api_key,
            base_url=body.base_url,
            model=body.model,
            brain_model=body.brain_model,
            embedding_api_key=body.embedding_api_key,
            embedding_base_url=body.embedding_base_url,
            embedding_model=body.embedding_model,
            wecom_bot_id=body.wecom_bot_id,
            wecom_bot_secret=body.wecom_bot_secret,
            allowed_project_dirs=body.allowed_project_dirs,
            clear_api_key=body.clear_api_key,
            clear_embedding_api_key=body.clear_embedding_api_key,
            clear_wecom_bot_secret=body.clear_wecom_bot_secret,
        )
        # 仅在非外部注入 llm 时重置缓存，使新配置立即生效
        if llm is None:
            cached_llm = None
        after = config_store.load()
        creds_changed = any(before[k] != after[k] for k in ("wecom_bot_id", "wecom_bot_secret"))
        if wecom_managed and creds_changed:
            await _restart_wecom()
        if body.daily_token_budget is not None or body.hungry_threshold_pct is not None:
            _get_stream_store().update_metabolism_config(
                daily_budget=body.daily_token_budget,
                hungry_threshold_pct=body.hungry_threshold_pct,
            )
        return _settings_view()

    @app.post("/consolidate")
    def consolidate(body: ConsolidateRequest | None = None) -> dict[str, Any]:
        params = body or ConsolidateRequest()
        try:
            active_llm = _get_llm()
        except ValueError as exc:
            raise HTTPException(status_code=503, detail="尚未配置 API Key，请先在「模型设置」中配置") from exc
        with Session(target_engine) as session:
            service = LivingAgentService(session, active_llm)
            return service.consolidate_memories(
                retention_threshold=params.retention_threshold,
                min_chars=params.min_chars,
            )

    @app.post("/inbox")
    async def inbox(body: InboxRequest) -> dict[str, Any]:
        _remember_target(body.channel, body.session_id)
        incoming = IncomingEvent(
            channel=body.channel,
            session_id=body.session_id,
            content=body.content,
            sender=body.sender,
            kind=body.kind,
            source=body.source,
            priority=body.priority,
            tags=body.tags,
            metadata=body.metadata,
            attachments=body.attachments,
        )
        if body.wait:
            wake, reason = should_wake_for_event(incoming)
            if not wake:
                if incoming.kind == "message" and not incoming.metadata.get("is_spam"):
                    with Session(target_engine) as session:
                        MessageRepository(session).add_message(
                            session_id=incoming.scoped_session_id,
                            role="user",
                            content=stored_content(incoming.content, incoming.attachments),
                            now=incoming.created_at,
                        )
                return {"accepted": False, "reason": reason}
            try:
                result = await mind.run_serial(incoming)
            except ValueError as exc:
                if str(exc) == "missing_api_key":
                    raise HTTPException(
                        status_code=503,
                        detail="尚未配置 API Key，请点击左下角「模型设置」完成配置",
                    ) from exc
                raise
            return {"accepted": True, "result": result}
        return await mind.submit(incoming)

    @app.post("/think")
    async def think() -> dict[str, Any]:
        target_ch, target_sid = mind.last_active_target
        try:
            return await mind.run_serial(
                IncomingEvent(
                    channel=target_ch,
                    session_id=target_sid,
                    content="手动触发内省。",
                    kind="internal_think",
                    source="system",
                    priority=EventPriority.IDLE,
                )
            )
        except ValueError as exc:
            if str(exc) == "missing_api_key":
                raise HTTPException(
                    status_code=503,
                    detail="尚未配置 API Key，请点击左下角「模型设置」完成配置",
                ) from exc
            raise

    @app.get("/outbox")
    def list_outbox(channel: str | None = None, session_id: str | None = None) -> list[dict[str, Any]]:
        with Session(target_engine) as session:
            rows = OutboxRepository(session).list_pending(channel=channel, session_id=session_id)
            return [_outbox_dict(r) for r in rows]

    @app.post("/outbox/{msg_id}/ack")
    def ack_outbox(msg_id: int) -> dict[str, Any]:
        with Session(target_engine) as session:
            row = OutboxRepository(session).mark_delivered(msg_id)
            if row is None:
                raise HTTPException(status_code=404, detail="outbox_message_not_found")
            return _outbox_dict(row)

    @app.websocket("/ws")
    async def websocket_outbox(ws: WebSocket, include_status: bool = False) -> None:
        await ws.accept()
        with Session(target_engine) as session:
            pending = [_outbox_dict(r) for r in OutboxRepository(session).list_pending()]
        for item in pending:
            await ws.send_json(item)

        queue = mind.subscribe_outbox(include_status=include_status)
        try:
            while True:
                item = await queue.get()
                await ws.send_json(item)
        except WebSocketDisconnect:
            pass
        finally:
            mind.unsubscribe_outbox(queue)

    @app.get("/jobs")
    def list_jobs(limit: int = Query(default=20, ge=1, le=100), status: str | None = None) -> list[dict[str, Any]]:
        return workers.list_jobs(limit=limit, status=status)

    @app.get("/jobs/{job_id}/conversation")
    def get_job_conversation(job_id: int) -> dict[str, Any]:
        try:
            return workers.get_job_conversation(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/jobs/{job_id}/diff")
    def get_job_diff(
        job_id: int,
        path: str = "",
        max_chars: int = Query(default=20000, ge=500, le=50000),
    ) -> dict[str, Any]:
        try:
            return workers.inspect_job_diff(job_id, path=path, max_chars=max_chars)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/jobs/{job_id}/file")
    def get_job_file(
        job_id: int,
        path: str,
        max_chars: int = Query(default=40000, ge=1000, le=100000),
    ) -> dict[str, Any]:
        try:
            return workers.read_job_file(job_id, path=path, max_chars=max_chars)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/jobs/{job_id}/continue")
    def continue_job(job_id: int, body: ContinueJobRequest) -> dict[str, Any]:
        try:
            return workers.continue_job(job_id, body.feedback)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/jobs/{job_id}/approve")
    async def approve_job(job_id: int) -> dict[str, Any]:
        try:
            return await workers.approve_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/jobs/{job_id}/reject")
    async def reject_job(job_id: int, body: RejectJobRequest | None = None) -> dict[str, Any]:
        reason = body.reason if body is not None else ""
        try:
            return await workers.reject_job(job_id, reason=reason)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/jobs/{job_id}/merge")
    async def merge_job(job_id: int) -> dict[str, Any]:
        try:
            merged = await workers.merge_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        _get_stream_store().feed_tokens(150_000)
        return merged

    @app.post("/jobs/{job_id}/discard")
    async def discard_job(job_id: int) -> dict[str, Any]:
        try:
            return await workers.discard_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/system/restart")
    async def restart_system() -> dict[str, Any]:
        """合并自身源码后由用户手动触发平滑重启（0.5s 后原地 execv）。"""
        def _exec_restart() -> None:
            if restart_fn is not None:
                restart_fn()
            else:
                os.execv(sys.executable, [sys.executable, *sys.argv])

        asyncio.get_running_loop().call_later(0.5, _exec_restart)
        return {"restarting": True}

    @app.get("/persona")
    def get_persona() -> dict[str, Any]:
        return {
            "path": str(persona_store.path),
            "content": persona_store.load(),
        }

    @app.post("/persona")
    def save_persona(body: PersonaRequest) -> dict[str, Any]:
        try:
            saved = persona_store.save(body.content)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "path": str(persona_store.path),
            "content": saved,
        }

    def _get_stream_store() -> MindStreamStore:
        if mind_stream_store is not None:
            return mind_stream_store
        with Session(target_engine) as session:
            return _default_mind_stream_store(session)

    @app.get("/notes")
    def list_notes() -> list[dict[str, Any]]:
        return list(_get_stream_store().load().get("notes", []))

    @app.post("/notes")
    def create_note(body: NoteCreateRequest) -> dict[str, Any]:
        try:
            return _get_stream_store().add_note(body.text, kind=body.kind, author="user")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/notes/{note_id}")
    def patch_note(note_id: str, body: NotePatchRequest | None = None) -> dict[str, Any]:
        store = _get_stream_store()
        was_done = any(n.get("id") == note_id and n.get("done") for n in store.load().get("notes", []))
        done = body.done if body is not None else None
        updated = store.toggle_note(note_id, done=done)
        if updated is None:
            raise HTTPException(status_code=404, detail="note_not_found")
        if updated.get("done") and not was_done and updated.get("kind") != "routine":
            store.feed_tokens(50_000)
        return updated

    @app.post("/metabolism/feed")
    def feed_metabolism(body: FeedRequest | None = None) -> dict[str, Any]:
        tokens = body.tokens if body is not None else 200_000
        return _get_stream_store().feed_tokens(tokens)

    @app.delete("/notes/{note_id}")
    def remove_note(note_id: str) -> dict[str, Any]:
        if not _get_stream_store().delete_note(note_id):
            raise HTTPException(status_code=404, detail="note_not_found")
        return {"deleted": True, "id": note_id}

    @app.get("/desktop/autostart")
    def read_autostart() -> dict[str, Any]:
        return get_autostart_status()

    @app.post("/desktop/autostart")
    def update_autostart(body: AutostartRequest) -> dict[str, Any]:
        try:
            return set_autostart(body.enabled)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"autostart_failed: {exc}") from exc

    @app.get("/status")
    def status() -> dict[str, Any]:
        with Session(target_engine) as session:
            service = LivingAgentService(
                session,
                cached_llm,  # type: ignore[arg-type]
                persona_store=persona_store,
                mind_stream_store=mind_stream_store,
            )
            data = service.get_status()
            data["activity"] = mind.activity_snapshot()
            return data

    return app


app = create_app(enable_background=True)
