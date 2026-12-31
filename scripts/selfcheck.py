#!/usr/bin/env python3
"""自我体检：一条命令跑完「我还健康吗」，输出一页人话。

用法：
    uv run python scripts/selfcheck.py

三步：
1. 单测：`python -m unittest discover -s tests`，统计跑了多少个，失败时打印尾部几行。
2. 类型检查：`uv run mypy`（配置见 pyproject 的 [tool.mypy]，只查 src/）。
   与 scripts/typecheck.sh 等价，但直接调 uv，不依赖 bash，Windows 也能跑。
   基线为 0 报错，有任何报错即 FAIL；只有 uv 不存在（退出码 127）才 SKIP。
3. 状态汇总：工作台里的 `待办_*.md` 数量，以及任务小本本里最近几条 `job #N` 状态行。

工作台目录默认 /workspace，可用环境变量 LIVING_AGENT_WORKSPACE 覆盖；
目录或小本本不存在时只是少打印几行，不会报错。

退出码：0 = 健康（没有红灯，SKIP 不算红灯）；1 = 有红灯（单测或类型检查 FAIL）。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TypedDict

REPO = Path(__file__).resolve().parent.parent
WORKSPACE = Path(os.environ.get("LIVING_AGENT_WORKSPACE", "/workspace"))
NOTEBOOK = WORKSPACE / "claude_任务小本本.md"


class CheckResult(TypedDict, total=False):
    ok: bool | None  # None 表示 SKIP
    skipped: bool
    note: str
    ran: int
    errors: int
    code: int
    tail: list[str]


def run(cmd: list[str], cwd: Path, timeout: int = 600) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError as e:
        return 127, f"命令不存在: {e}"
    except subprocess.TimeoutExpired:
        return 124, f"超时（{timeout}s）"


def check_unittest() -> CheckResult:
    if not (REPO / "tests").is_dir():
        return {"ok": None, "skipped": True, "note": f"没有 tests 目录（{REPO} 不是项目根？）"}
    code, out = run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], REPO)
    m = re.search(r"Ran (\d+) tests?", out)
    ran = int(m.group(1)) if m else 0
    return {"ok": code == 0, "ran": ran, "code": code, "tail": out.strip().splitlines()[-3:]}


def check_mypy() -> CheckResult:
    code, out = run(["uv", "run", "mypy"], REPO)
    if code == 127:
        return {"ok": None, "skipped": True, "note": "uv 不存在，没法跑 mypy"}
    m = re.search(r"Found (\d+) errors?", out)
    # 成功时输出 "Success: no issues found in N source files"，没有 Found 行
    errors = int(m.group(1)) if m else (0 if code == 0 else -1)
    return {"ok": code == 0, "errors": errors, "code": code, "tail": out.strip().splitlines()[-3:]}


def check_workspace() -> dict[str, object]:
    todos = sorted(p.name for p in WORKSPACE.glob("待办_*.md")) if WORKSPACE.is_dir() else []
    return {"todos": len(todos), "names": todos}


JOB_LINE = re.compile(r"^-\s*job\s*#(\d+)\s*(.*)$")


def parse_job_line(line: str) -> str | None:
    """认两种写法，优先固定格式 `- job #N | status | 标题`。

    返回统一成 `job #N  status  标题` 的一行；不是 job 行就返回 None。
    """
    if line[:1].isspace():
        return None  # 缩进的是子项，不算 job 行
    m = JOB_LINE.match(line.strip())
    if not m:
        return None
    num, rest = m.group(1), m.group(2).strip()
    if "|" in rest:
        # 去掉空段：`- job #8 | status | 标题` 里数字后面那个 | 会切出一个空串
        parts = [x.strip() for x in rest.split("|") if x.strip()]
        status = parts[0] if parts else ""
        title = " ".join(parts[1:])
        out = f"job #{num}  {status}  {title}".strip()
    else:
        out = f"job #{num}  {rest}".strip()
    return out if len(out) <= 70 else out[:70] + "…"


def check_jobs(limit: int = 5) -> list[str]:
    """从小本本里抠出 job #N 的状态行（只取每条的第一行，去掉缩进子项）。"""
    if not NOTEBOOK.is_file():
        return []
    jobs: list[str] = []
    for line in NOTEBOOK.read_text(encoding="utf-8", errors="replace").splitlines():
        parsed = parse_job_line(line)
        if parsed:
            jobs.append(parsed)
    return jobs[-limit:]


def main() -> int:
    print("=" * 48)
    print(f"自我体检  ·  Python {sys.version.split()[0]}  ·  {REPO}")
    print("=" * 48)

    ut = check_unittest()
    if ut.get("skipped"):
        print(f"[单测] SKIP  {ut['note']}")
    else:
        print(f"[单测] {'OK' if ut['ok'] else 'FAIL'}  跑了 {ut['ran']} 个")
        if not ut["ok"]:
            for line in ut["tail"]:
                print("       " + line)

    my = check_mypy()
    if my.get("skipped"):
        print(f"[类型] SKIP  {my['note']}")
    else:
        print(f"[类型] {'OK' if my['ok'] else 'FAIL'}  报错 {my['errors']} 条")
        if not my["ok"]:
            for line in my["tail"]:
                print("       " + line)

    ws = check_workspace()
    names = ", ".join(map(str, ws["names"])) if isinstance(ws["names"], list) else ""
    print(f"[工作台] 待办 {ws['todos']} 个: {names or '（空）'}")

    jobs = check_jobs()
    if jobs:
        print("[任务] 最近几条:")
        for j in jobs:
            print("       " + j)

    healthy = (ut.get("ok") is not False) and (my.get("ok") is not False)
    print("-" * 48)
    print("结论：" + ("健康，可以干活" if healthy else "有红灯，先修"))
    return 0 if healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
