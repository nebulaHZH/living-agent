"""氢仔 (Living Agent) Windows 桌面端常驻 App：内置服务 + 原生窗口 + 系统托盘 + 主动消息通知。"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from PIL import Image, ImageDraw
import pystray
import uvicorn
import webview
import websockets

from src.interfaces.autostart import get_autostart_status, set_autostart

HOST = os.getenv("LIVING_AGENT_HOST", "127.0.0.1")
PORT = int(os.getenv("LIVING_AGENT_PORT", "8000"))
BASE_URL = f"http://{HOST}:{PORT}"
WS_URL = f"ws://{HOST}:{PORT}/ws"
APP_TITLE = "氢仔 · Living Agent"
ICON_PATH = Path(__file__).resolve().parents[2] / "assets" / "qingzai.ico"
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _apply_window_icon(title: str = APP_TITLE, ico_path: Path = ICON_PATH) -> None:
    """通过 Win32 WM_SETICON 为 WinForms/WebView2 窗口设置标题栏与任务栏图标。"""
    if sys.platform != "win32" or not ico_path.is_file():
        return
    try:
        user32 = ctypes.windll.user32
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1

        hicon_small = user32.LoadImageW(0, str(ico_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        hicon_big = user32.LoadImageW(0, str(ico_path), IMAGE_ICON, 48, 48, LR_LOADFROMFILE)
        for _ in range(20):
            hwnd = user32.FindWindowW(None, title)
            if hwnd:
                if hicon_small:
                    user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon_small)
                if hicon_big:
                    user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon_big)
                break
            time.sleep(0.15)
    except Exception:
        pass


def _create_tray_icon_image() -> Image.Image:
    """绘制极简暖黑底色 + 翡翠呼吸点的托盘图标。"""
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 4, 60, 60), radius=16, fill=(31, 31, 29, 255))
    draw.ellipse((18, 18, 46, 46), outline=(250, 249, 246, 230), width=3)
    draw.ellipse((28, 28, 36, 36), fill=(250, 249, 246, 255))
    # 右下角常驻绿点
    draw.ellipse((44, 44, 60, 60), fill=(47, 143, 107, 255), outline=(250, 249, 246, 255), width=2)
    return img


def _server_healthy() -> bool:
    try:
        with _LOCAL_OPENER.open(f"{BASE_URL}/status", timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def _start_embedded_server() -> uvicorn.Server | None:
    if _server_healthy():
        return None
    os.environ.setdefault("SANDBOX_IMAGE", "living-agent-sandbox:data")
    config = uvicorn.Config("src.interfaces.api:app", host=HOST, port=PORT, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="living-agent-uvicorn", daemon=True)
    thread.start()
    for _ in range(50):
        if _server_healthy():
            break
        time.sleep(0.2)
    return server


class DesktopCompanionApp:
    """管理原生 WebView2 窗口、系统托盘与后台 WebSocket 通知监听。"""

    def __init__(self) -> None:
        self.server: uvicorn.Server | None = None
        self.window: webview.Window | None = None
        self.tray: pystray.Icon | None = None
        self._quitting = threading.Event()
        self._window_visible = True

    def show_window(self) -> None:
        if self.window is None:
            return
        self._window_visible = True
        try:
            self.window.show()
            self.window.restore()
        except Exception:
            pass

    def hide_to_tray(self) -> None:
        if self.window is None:
            return
        self._window_visible = False
        try:
            self.window.hide()
        except Exception:
            pass

    def _send_notification(self, title: str, message: str) -> None:
        """发送系统级主动消息通知（macOS 走原生 osascript，Windows 走系统托盘）。"""
        if sys.platform == "darwin":
            try:
                subprocess.run(
                    [
                        "osascript",
                        "-e",
                        "on run argv",
                        "-e",
                        'display notification (item 1 of argv) with title (item 2 of argv) sound name "default"',
                        "-e",
                        "end run",
                        "--",
                        message,
                        title,
                    ],
                    check=False,
                    capture_output=True,
                    timeout=5,
                )
            except Exception:
                pass
            return
        if self.tray is not None:
            try:
                self.tray.notify(message, title)
            except Exception:
                pass

    def _on_window_closing(self) -> bool:
        """Windows 有托盘时最小化到托盘常驻；macOS 无托盘时正常关闭退出。"""
        if self._quitting.is_set() or self.tray is None:
            return True
        self.hide_to_tray()
        self._send_notification("氢仔 · 后台常驻", "氢仔已收起至系统托盘，继续在后台运行。")
        return False

    def trigger_think(self) -> None:
        def _post() -> None:
            try:
                req = urllib.request.Request(f"{BASE_URL}/think", method="POST", data=b"")
                _LOCAL_OPENER.open(req, timeout=60).read()
            except Exception:
                pass

        threading.Thread(target=_post, daemon=True).start()

    def toggle_autostart(self) -> None:
        cur = get_autostart_status().get("enabled", False)
        try:
            set_autostart(not cur)
        except Exception:
            pass

    def quit_app(self) -> None:
        self._quitting.set()
        if self.server is not None:
            self.server.should_exit = True
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
        if self.window is not None:
            try:
                self.window.destroy()
            except Exception:
                pass

    def _run_ws_notifier(self) -> None:
        """后台订阅 /ws，当主窗口隐藏且氢仔发来主动消息时弹出 Windows 系统通知。"""

        async def _listen() -> None:
            while not self._quitting.is_set():
                try:
                    async with websockets.connect(WS_URL, proxy=None) as ws:
                        while not self._quitting.is_set():
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                            item: dict[str, Any] = json.loads(raw)
                            content = str(item.get("content") or "").strip()
                            if not content:
                                continue
                            if not self._window_visible or item.get("is_proactive"):
                                title = "氢仔 · 主动发声" if item.get("is_proactive") else "氢仔发来新消息"
                                preview = content if len(content) <= 120 else content[:117] + "..."
                                self._send_notification(title, preview)
                except asyncio.TimeoutError:
                    continue
                except Exception:
                    if self._quitting.is_set():
                        break
                    await asyncio.sleep(3.0)

        asyncio.run(_listen())

    def _start_tray(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem("打开氢仔主窗口", lambda icon, item: self.show_window(), default=True),
            pystray.MenuItem("触发一次内省", lambda icon, item: self.trigger_think()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "开机后台自启",
                lambda icon, item: self.toggle_autostart(),
                checked=lambda item: bool(get_autostart_status().get("enabled", False)),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("完全退出", lambda icon, item: self.quit_app()),
        )
        self.tray = pystray.Icon("living-agent", _create_tray_icon_image(), "氢仔 · 后台常驻", menu)
        threading.Thread(target=self.tray.run, name="living-agent-tray", daemon=True).start()

    def run(self) -> None:
        self.server = _start_embedded_server()
        # macOS 下 AppKit 不允许在非主线程运行 pystray 事件循环，改为原生通知中心推送
        if sys.platform != "darwin":
            self._start_tray()
        threading.Thread(target=self._run_ws_notifier, name="living-agent-notifier", daemon=True).start()

        window = webview.create_window(
            title=APP_TITLE,
            url=f"{BASE_URL}/?v={int(time.time())}",
            width=1320,
            height=840,
            min_size=(980, 660),
            text_select=True,
        )
        assert window is not None
        self.window = window
        window.events.closing += self._on_window_closing
        window.events.shown += lambda: threading.Thread(target=_apply_window_icon, daemon=True).start()
        if sys.platform == "win32":
            webview.start(gui="edgechromium")
        else:
            webview.start()
        self.quit_app()


def _set_app_user_model_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("living.agent.qingzai")
    except Exception:
        pass


def _hide_console_window() -> None:
    """在 Windows 下彻底隐藏/释放意外继承的控制台黑窗（uv pythonw launcher 可能转发到 python.exe）。"""
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        hwnd = kernel32.GetConsoleWindow()
        if hwnd:
            user32.ShowWindow(hwnd, 0)  # SW_HIDE
        kernel32.FreeConsole()
    except Exception:
        pass


def main() -> None:
    _hide_console_window()
    _set_app_user_model_id()
    DesktopCompanionApp().run()


if __name__ == "__main__":
    main()
