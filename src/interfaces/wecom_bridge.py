"""企业微信智能机器人「长连接」桥接：入站 → POST /inbox，出站 ← 轮询 GET /outbox?channel=wecom。

由 api.py 的 FastAPI lifespan 启停（设置 WECOM_BOT_ID / WECOM_BOT_SECRET 即生效），无独立进程入口；
环境变量与限制见 docs/wecom-bridge.md。
协议字段取自 @wecom/aibot-node-sdk@1.0.7 的 README。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import secrets
import time
import urllib.parse
import urllib.request
from typing import Protocol

from src.agent.vision import IMAGE_FAILED_NOTICE, MAX_IMAGE_BYTES, attachments_dir, save_attachment

logger = logging.getLogger("wecom_bridge")

CHANNEL = "wecom"
DEFAULT_WS_URL = "wss://openws.work.weixin.qq.com"
DEFAULT_BASE_URL = "http://127.0.0.1:8000"

CMD_SUBSCRIBE = "aibot_subscribe"
CMD_PING = "ping"
CMD_RESPOND_MSG = "aibot_respond_msg"
CMD_MSG_CALLBACK = "aibot_msg_callback"
CMD_EVENT_CALLBACK = "aibot_event_callback"

# 单条回复内容上限（字节）
MAX_CONTENT_BYTES = 20480

JsonObj = dict[str, object]
HttpGet = Callable[[str], object]
HttpPost = Callable[[str, JsonObj], object]
Download = Callable[[str], bytes]  # 下载 URL 返回原图字节；失败/超限抛异常
Sleep = Callable[[float], Awaitable[None]]


class WsLike(Protocol):
    """桥接层用到的 websocket 最小接口，便于测试注入假连接。"""

    async def send(self, message: str) -> None: ...

    async def close(self) -> None: ...

    def __aiter__(self) -> AsyncIterator[str | bytes]: ...


Connect = Callable[[str], Awaitable[WsLike]]


@dataclass(frozen=True)
class BridgeConfig:
    bot_id: str
    secret: str = field(repr=False)  # 不进入 repr/日志
    base_url: str = DEFAULT_BASE_URL
    ws_url: str = DEFAULT_WS_URL
    attachments_dir: Path = field(default_factory=attachments_dir)
    # 仅有 media_id 时的下载地址模板（含 {media_id}），例如企微媒体下载接口；未配置则降级
    media_url_template: str = ""


@dataclass(frozen=True)
class ConnOptions:
    """连接层参数，默认值对齐 SDK；时间单位为秒。"""

    heartbeat_interval: float = 30.0
    reconnect_base: float = 1.0
    reconnect_max_delay: float = 30.0
    max_reconnect_attempts: int = 10  # -1 表示无限重连
    request_timeout: float = 10.0
    queue_limit: int = 500
    poll_interval: float = 2.0


@dataclass(frozen=True)
class ImageRef:
    """企微 image 回调的图片信息。

    假设（未对照官方文档确认）：body.image 里可能是 url，也可能是 media_id（+ aeskey）。
    若 url 指向的是用 aeskey 加密的内容，下载后嗅探不到图片头，会按「格式不支持」降级。
    """

    url: str = ""
    media_id: str = ""
    aeskey: str = ""


@dataclass(frozen=True)
class InboundMessage:
    req_id: str
    session_id: str
    sender: str
    content: str
    chattype: str
    msgid: str
    aibotid: str
    images: tuple[ImageRef, ...] = ()


# ---------------------------------------------------------------- 纯函数


def generate_req_id(cmd: str, now_ms: int | None = None, rand_hex: str | None = None) -> str:
    """生成 `{cmd}_{毫秒时间戳}_{8位hex}`。"""
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    return f"{cmd}_{ms}_{rand_hex if rand_hex is not None else secrets.token_hex(4)}"


def _obj(value: object) -> JsonObj:
    return value if isinstance(value, dict) else {}


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def frame_req_id(frame: Mapping[str, object]) -> str:
    return _str(_obj(frame.get("headers")).get("req_id"))


def parse_inbound_frame(frame: Mapping[str, object]) -> InboundMessage | None:
    """解析 aibot_msg_callback 的文本消息；其它帧（事件、非文本、响应）返回 None。"""
    if frame.get("cmd") != CMD_MSG_CALLBACK:
        return None
    req_id = frame_req_id(frame)
    body = _obj(frame.get("body"))
    msgtype = body.get("msgtype")
    if not req_id or msgtype not in ("text", "image"):
        return None
    images: tuple[ImageRef, ...] = ()
    if msgtype == "image":
        image = _obj(body.get("image"))
        ref = ImageRef(url=_str(image.get("url")), media_id=_str(image.get("media_id")), aeskey=_str(image.get("aeskey")))
        if not ref.url and not ref.media_id:
            return None  # 缺少可用的图片信息，无从获取
        images = (ref,)
        content = ""
    else:
        content = _str(_obj(body.get("text")).get("content"))
        if not content.strip():
            return None
    sender = _str(_obj(body.get("from")).get("userid"))
    chattype = _str(body.get("chattype")) or "single"
    chatid = _str(body.get("chatid"))
    session_id = chatid if chattype == "group" and chatid else sender
    if not session_id:
        return None
    return InboundMessage(
        req_id=req_id,
        session_id=session_id,
        sender=sender,
        content=content,
        chattype=chattype,
        msgid=_str(body.get("msgid")),
        aibotid=_str(body.get("aibotid")),
        images=images,
    )


def truncate_utf8(text: str, limit: int = MAX_CONTENT_BYTES) -> str:
    # shortcut: 超长直接截断而非分段发送，出现长回复需求时再拆分
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def build_reply_frame(req_id: str, content: str) -> JsonObj:
    """回复组帧：req_id 必须透传收到帧的 req_id。"""
    return {
        "cmd": CMD_RESPOND_MSG,
        "headers": {"req_id": req_id},
        "body": {"msgtype": "text", "text": {"content": truncate_utf8(content)}},
    }


def build_subscribe_frame(config: BridgeConfig, req_id: str) -> JsonObj:
    return {
        "cmd": CMD_SUBSCRIBE,
        "headers": {"req_id": req_id},
        "body": {"botid": config.bot_id, "secret": config.secret},
    }


def remember_req_id(table: OrderedDict[str, str], session_id: str, req_id: str, limit: int) -> None:
    """记录 session_id → 最近 req_id；超过上限丢弃最旧的。"""
    table.pop(session_id, None)
    table[session_id] = req_id
    while len(table) > limit:
        table.popitem(last=False)


def compute_backoff(attempt: int, base: float = 1.0, cap: float = 30.0) -> float:
    """第 attempt 次（从 1 开始）重连前的等待秒数：base * 2^(attempt-1)，不超过 cap。"""
    exponent = min(max(attempt, 1) - 1, 62)
    return min(cap, base * 2**exponent)


def load_config(env: Mapping[str, str]) -> BridgeConfig:
    bot_id = env.get("WECOM_BOT_ID", "").strip()
    secret = env.get("WECOM_BOT_SECRET", "").strip()
    missing = [n for n, v in (("WECOM_BOT_ID", bot_id), ("WECOM_BOT_SECRET", secret)) if not v]
    if missing:
        raise ValueError(f"缺少环境变量：{', '.join(missing)}")
    base_url = env.get("AGENT_BASE_URL", "").strip() or DEFAULT_BASE_URL
    if not base_url.startswith(("http://", "https://")):
        raise ValueError("AGENT_BASE_URL 必须以 http:// 或 https:// 开头")
    ws_url = env.get("WECOM_WS_URL", "").strip() or DEFAULT_WS_URL
    media_url = env.get("WECOM_MEDIA_URL_TEMPLATE", "").strip()
    return BridgeConfig(
        bot_id=bot_id,
        secret=secret,
        base_url=base_url.rstrip("/"),
        ws_url=ws_url,
        media_url_template=media_url,
    )


# ---------------------------------------------------------------- HTTP / WS 默认实现


def _http_get_json(url: str, timeout: float) -> object:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.load(resp)


def _http_post_json(url: str, payload: JsonObj, timeout: float) -> object:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _http_download(url: str, timeout: float) -> bytes:
    """下载图片字节；只允许 http(s)，超过单张上限立即中止。"""
    if not url.startswith(("http://", "https://")):
        raise ValueError("图片地址不是 http(s)")
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        data: bytes = resp.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("图片超过大小上限")
    return data


async def _default_connect(url: str) -> WsLike:
    import websockets  # 惰性导入：单测不依赖该包

    return await websockets.connect(url, proxy=None)


def _decode_frame(raw: str | bytes) -> JsonObj | None:
    try:
        data = json.loads(raw)
    except ValueError:
        logger.warning("收到无法解析的帧，已忽略")
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------- 连接层


class WecomBridge:
    def __init__(
        self,
        config: BridgeConfig,
        options: ConnOptions = ConnOptions(),
        *,
        connect: Connect = _default_connect,
        sleep: Sleep = asyncio.sleep,
        http_get: HttpGet | None = None,
        http_post: HttpPost | None = None,
        download: Download | None = None,
    ) -> None:
        self.config = config
        self.options = options
        self._connect = connect
        self._sleep = sleep
        self._http_get = http_get or (lambda url: _http_get_json(url, options.request_timeout))
        self._http_post = http_post or (lambda url, payload: _http_post_json(url, payload, options.request_timeout))
        self._download = download or (lambda url: _http_download(url, options.request_timeout))
        self._req_ids: OrderedDict[str, str] = OrderedDict()
        self._pending: dict[str, asyncio.Future[JsonObj]] = {}
        self._attempt = 0
        self._warned_outbox: set[int] = set()

    async def run(self) -> None:
        """连接 → 认证 → 收发；断线按指数退避重连，超过最大次数后抛出 RuntimeError。"""
        opts = self.options
        while True:
            try:
                logger.info("正在连接 %s", self.config.ws_url)
                ws = await self._connect(self.config.ws_url)
                try:
                    await self._session(ws)
                finally:
                    await ws.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("连接中断：%s", exc)
            self._attempt += 1
            if opts.max_reconnect_attempts != -1 and self._attempt > opts.max_reconnect_attempts:
                message = f"重连次数已达上限 {opts.max_reconnect_attempts}，企微桥已停止"
                logger.error(message)  # 后台任务无人 await，需主动留痕
                raise RuntimeError(message)
            delay = compute_backoff(self._attempt, opts.reconnect_base, opts.reconnect_max_delay)
            logger.info("第 %d 次重连，%.1f 秒后重试", self._attempt, delay)
            await self._sleep(delay)

    async def _session(self, ws: WsLike) -> None:
        tasks = [asyncio.create_task(self._read_loop(ws))]
        try:
            await self._authenticate(ws)
            tasks.append(asyncio.create_task(self._heartbeat_loop(ws)))
            tasks.append(asyncio.create_task(self._outbox_loop(ws)))
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()  # 有异常则向上抛出
            raise ConnectionError("连接已被对端关闭")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _request(self, ws: WsLike, frame: JsonObj) -> JsonObj:
        """发送帧并按 req_id 等待响应帧，超时抛 TimeoutError。同一 req_id 不可并发。"""
        req_id = frame_req_id(frame)
        fut: asyncio.Future[JsonObj] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await ws.send(json.dumps(frame, ensure_ascii=False))
            return await asyncio.wait_for(fut, self.options.request_timeout)
        finally:
            self._pending.pop(req_id, None)

    @staticmethod
    def _check_ack(frame: JsonObj, what: str) -> None:
        errcode = frame.get("errcode", 0)
        if errcode not in (0, None):
            raise ConnectionError(f"{what}失败：errcode={errcode} errmsg={_str(frame.get('errmsg'))}")

    async def _authenticate(self, ws: WsLike) -> None:
        resp = await self._request(ws, build_subscribe_frame(self.config, generate_req_id(CMD_SUBSCRIBE)))
        self._check_ack(resp, "认证订阅")
        self._attempt = 0
        logger.info("认证成功 bot_id=%s", self.config.bot_id)

    async def _heartbeat_loop(self, ws: WsLike) -> None:
        while True:
            await self._sleep(self.options.heartbeat_interval)
            frame: JsonObj = {"cmd": CMD_PING, "headers": {"req_id": generate_req_id(CMD_PING)}}
            self._check_ack(await self._request(ws, frame), "心跳")

    async def _read_loop(self, ws: WsLike) -> None:
        try:
            async for raw in ws:
                frame = _decode_frame(raw)
                if frame is None:
                    continue
                cmd = frame.get("cmd")
                if cmd == CMD_MSG_CALLBACK:
                    msg = parse_inbound_frame(frame)
                    if msg is not None:
                        await self._on_message(msg)
                elif cmd == CMD_EVENT_CALLBACK:
                    continue  # 事件（进入会话/卡片/反馈）暂不处理
                else:
                    fut = self._pending.get(frame_req_id(frame))
                    if fut is not None and not fut.done():
                        fut.set_result(frame)
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("连接已关闭"))

    def _fetch_image(self, msg: InboundMessage, ref: ImageRef) -> str:
        """下载并落盘一张图片，返回本地路径；任何失败抛异常，由调用方降级。"""
        url = ref.url
        if not url:
            template = self.config.media_url_template
            if not template:
                raise ValueError("仅有 media_id 且未配置 WECOM_MEDIA_URL_TEMPLATE，无法下载")
            url = template.format(media_id=urllib.parse.quote(ref.media_id, safe=""))
        data = self._download(url)
        return str(save_attachment(data, msg.req_id, self.config.attachments_dir))

    async def _on_message(self, msg: InboundMessage) -> None:
        remember_req_id(self._req_ids, msg.session_id, msg.req_id, self.options.queue_limit)
        is_group = msg.chattype == "group"
        content = msg.content
        attachments: list[str] = []
        for ref in msg.images:
            try:
                attachments.append(await asyncio.to_thread(self._fetch_image, msg, ref))
            except Exception as exc:  # 下载失败/超限/格式不支持：文本照常送达并附失败说明
                logger.warning("图片获取失败 req_id=%s：%s", msg.req_id, exc)
                content = f"{content}\n{IMAGE_FAILED_NOTICE}".strip()
        if attachments and not content.strip():
            content = "[用户发来一张图片]"  # /inbox 要求 content 非空
        payload: JsonObj = {
            "channel": CHANNEL,
            "session_id": msg.session_id,
            "content": content,
            "attachments": attachments,
            "sender": msg.sender,
            "metadata": {
                "req_id": msg.req_id,
                "msgid": msg.msgid,
                "aibotid": msg.aibotid,
                "chattype": msg.chattype,
                "is_group": is_group,
                "mentioned": is_group,  # 假设：群聊里机器人只会收到 @ 它的消息
            },
        }
        try:
            await asyncio.to_thread(self._http_post, f"{self.config.base_url}/inbox", payload)
        except Exception as exc:  # 服务端暂不可用不应断开长连接
            logger.error("投递 /inbox 失败 session=%s：%s", msg.session_id, exc)

    async def _outbox_loop(self, ws: WsLike) -> None:
        while True:
            await self._flush_outbox(ws)
            await self._sleep(self.options.poll_interval)

    async def _flush_outbox(self, ws: WsLike) -> None:
        url = f"{self.config.base_url}/outbox?{urllib.parse.urlencode({'channel': CHANNEL})}"
        try:
            rows = await asyncio.to_thread(self._http_get, url)
        except Exception as exc:
            logger.warning("轮询 /outbox 失败：%s", exc)
            return
        if not isinstance(rows, list):
            return
        for row in rows:
            item = _obj(row)
            msg_id = item.get("id")
            session_id = _str(item.get("session_id"))
            content = _str(item.get("content"))
            if not isinstance(msg_id, int):
                continue
            req_id = self._req_ids.get(session_id)
            if content.strip() and req_id is None:
                # 没有可透传的 req_id（主动消息 / 桥重启后）无法回复，保留不 ack
                if msg_id not in self._warned_outbox:
                    self._warned_outbox.add(msg_id)
                    logger.warning("outbox#%d 找不到会话 %s 的 req_id，暂无法投递", msg_id, session_id)
                continue
            if content.strip() and req_id is not None:
                resp = await self._request(ws, build_reply_frame(req_id, content))
                errcode = resp.get("errcode", 0)
                if errcode not in (0, None):
                    # 服务端拒收（如 req_id 已过期）重试无意义，记录后 ack 避免死循环
                    logger.error("outbox#%d 回复被拒：errcode=%s errmsg=%s", msg_id, errcode, _str(resp.get("errmsg")))
            try:
                await asyncio.to_thread(self._http_post, f"{self.config.base_url}/outbox/{msg_id}/ack", {})
            except Exception as exc:
                logger.error("outbox#%d ack 失败：%s", msg_id, exc)


def start_wecom_bridge(env: Mapping[str, str]) -> asyncio.Task[None] | None:
    """在当前事件循环上以后台任务启动桥；未配置或配置无效时跳过并返回 None，不抛异常。"""
    try:
        config = load_config(env)
    except ValueError as exc:
        logger.warning("未配置企微机器人，跳过启动：%s", exc)
        return None
    return asyncio.create_task(WecomBridge(config).run(), name="wecom_bridge")


async def stop_wecom_bridge(task: asyncio.Task[None] | None) -> None:
    """取消桥任务并等待其退出；任务已因异常结束时也不再向外抛。"""
    if task is None:
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
