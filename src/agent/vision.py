"""图片附件：落盘、字节嗅探、压缩，以及拼装 OpenAI 多模态 user 消息。"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
from pathlib import Path
import re
from typing import Any

from PIL import Image, ImageOps

from src.agent.sandbox import DEFAULT_SANDBOX_DIR

logger = logging.getLogger("vision")

MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 单张原图上限，超限降级为纯文本
MAX_EDGE = 1024  # 送入 LLM 前压缩：长边上限
JPEG_QUALITY = 80
IMAGE_FAILED_NOTICE = "[用户发来一张图片，但获取失败]"


def attachments_dir() -> Path:
    """附件目录：<工作台>/attachments（工作台即沙箱目录，可由 SANDBOX_DIR 覆盖）。"""
    root = os.getenv("SANDBOX_DIR", "").strip() or DEFAULT_SANDBOX_DIR
    return Path(root) / "attachments"


def sniff_image_ext(data: bytes) -> str | None:
    """按文件头嗅探图片格式，返回扩展名；不是支持的格式返回 None。"""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def save_attachment(data: bytes, req_id: str, directory: Path) -> Path:
    """校验大小与格式后落盘，文件名 = req_id + 内容短 hash；失败抛 ValueError。"""
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"图片超过 {MAX_IMAGE_BYTES // (1024 * 1024)}MB 上限（{len(data)} 字节）")
    ext = sniff_image_ext(data)
    if ext is None:
        raise ValueError("不支持的图片格式，支持 jpg/png/gif/webp")
    safe_req = re.sub(r"[^A-Za-z0-9_-]", "_", req_id)[:80] or "img"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{safe_req}_{hashlib.sha256(data).hexdigest()[:8]}.{ext}"
    path.write_bytes(data)
    return path


def attachment_placeholders(paths: list[str]) -> str:
    """历史消息里的附件占位：每张一行 `[图片: 文件名]`。"""
    return "\n".join(f"[图片: {Path(p).name}]" for p in paths)


def stored_content(content: str, paths: list[str]) -> str:
    """入库用文本：正文 + 附件占位（历史回放时不再展开 base64）。"""
    return f"{content}\n{attachment_placeholders(paths)}" if paths else content


def image_to_data_url(path: Path, root: Path | None = None) -> str:
    """读取附件并压缩成 JPEG data URL；路径必须位于附件目录内，防止 /inbox 被用来读任意文件。"""
    base = (root or attachments_dir()).resolve()
    real = path.resolve()
    if not real.is_relative_to(base):
        # 容器内路径（如 /workspace/attachments/x.png）与宿主机挂载目录不同：只按纯文件名回退到 base 下
        name = path.name
        if name in ("", ".", "..") or "/" in name or "\\" in name:
            raise ValueError(f"附件路径不在附件目录内（尝试 {real}）")
        candidate = (base / name).resolve()
        if not (candidate.is_relative_to(base) and candidate.is_file()):
            raise ValueError(f"附件路径不在附件目录内，回退路径也不可用（尝试 {real}、{candidate}）")
        real = candidate
    if real.stat().st_size > MAX_IMAGE_BYTES:
        raise ValueError("图片超过大小上限")
    with Image.open(real) as src:
        rgba = ImageOps.exif_transpose(src).convert("RGBA")  # 按 EXIF 转正；GIF 只取首帧
    flat = Image.new("RGB", rgba.size, (255, 255, 255))  # 透明底铺白，避免 JPEG 变黑
    flat.paste(rgba, mask=rgba.getchannel("A"))
    flat.thumbnail((MAX_EDGE, MAX_EDGE))
    buf = io.BytesIO()
    flat.save(buf, format="JPEG", quality=JPEG_QUALITY)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def build_user_content(text: str, paths: list[str], root: Path | None = None) -> str | list[dict[str, Any]]:
    """把最近一条用户消息展开成多模态内容块；任何一张失败则在文本里附失败说明，其余照常。"""
    if not paths:
        return text
    blocks: list[dict[str, Any]] = []
    failed = 0
    for p in paths:
        try:
            url = image_to_data_url(Path(p), root)
        except Exception as exc:
            failed += 1
            logger.warning("附件 %s 读取失败（原始路径 %s）：%s", Path(p).name, p, exc)
            continue
        blocks.append({"type": "image_url", "image_url": {"url": url}})
    if failed:
        text = "\n".join([text, *[IMAGE_FAILED_NOTICE] * failed])
    if not blocks:
        return text
    return [{"type": "text", "text": text}, *blocks]
