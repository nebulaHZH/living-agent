"""Windows 当前用户开机自启管理（HKCU Run 注册表，无需管理员权限）。"""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

APP_REG_NAME = "LivingAgentDesktop"
RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def build_autostart_command(project_root: Path | None = None) -> str:
    """构造无黑框静默启动桌面 App 的命令行（优先通过 wscript + start_desktop.vbs）。"""
    root = (project_root or _project_root()).resolve()
    vbs = root / "start_desktop.vbs"
    if vbs.is_file():
        return f'wscript.exe "{vbs}"'
    venv_pythonw = root / ".venv" / "Scripts" / "pythonw.exe"
    venv_python = root / ".venv" / "Scripts" / "python.exe"
    if venv_pythonw.is_file():
        exe = venv_pythonw
    elif venv_python.is_file():
        exe = venv_python
    else:
        exe = Path(sys.executable)
    return f'"{exe}" -m src.interfaces.desktop'


def get_autostart_status() -> dict[str, Any]:
    if sys.platform != "win32":
        return {"supported": False, "enabled": False, "command": ""}
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_REG_NAME)
            return {"supported": True, "enabled": bool(val), "command": str(val)}
    except FileNotFoundError:
        return {"supported": True, "enabled": False, "command": ""}
    except OSError:
        return {"supported": True, "enabled": False, "command": ""}


def set_autostart(enabled: bool, *, project_root: Path | None = None) -> dict[str, Any]:
    if sys.platform != "win32":
        return {"supported": False, "enabled": False, "command": ""}
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            cmd = build_autostart_command(project_root)
            winreg.SetValueEx(key, APP_REG_NAME, 0, winreg.REG_SZ, cmd)
            return {"supported": True, "enabled": True, "command": cmd}
        try:
            winreg.DeleteValue(key, APP_REG_NAME)
        except FileNotFoundError:
            pass
        return {"supported": True, "enabled": False, "command": ""}
