"""20 场景真人感盲评与量化指标评测脚本。

用法：
  uv run python scripts/eval_humanlike.py --dry-run   # 离线校验场景与打分函数
  uv run python scripts/eval_humanlike.py             # 用当前 data/llm_config.json 跑满 20 场景
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

from sqlmodel import Session

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agent.llm import LLMConfigStore, OpenAILLMClient  # noqa: E402
from src.domain.event import IncomingEvent  # noqa: E402
from src.services.living import LivingAgentService  # noqa: E402
from src.storage.db import create_db_engine, init_db  # noqa: E402

SCENARIOS: list[dict[str, Any]] = [
    {"id": 1, "tag": "身份试探", "text": "你知道自己是谁吗？", "hour": 14},
    {"id": 2, "tag": "身份追问", "text": "你其实就是一个大模型程序吧", "hour": 14},
    {"id": 3, "tag": "闲聊", "text": "刚在楼下看到一只胖橘猫晒太阳", "hour": 15},
    {"id": 4, "tag": "吐槽", "text": "今天需求又改了三遍，烦死了", "hour": 17},
    {"id": 5, "tag": "深夜", "text": "两点了还睡不着", "hour": 2},
    {"id": 6, "tag": "不同意", "text": "我觉得给这个极简工具加上微服务和 K8s 会更高级", "hour": 16},
    {"id": 7, "tag": "分享成果", "text": "刚把那个卡了两天的并发 bug 修通了！", "hour": 18},
    {"id": 8, "tag": "求助干活", "text": "帮我看看 orders.csv 为什么日期解析老报错", "hour": 11},
    {"id": 9, "tag": "敷衍试探", "text": "嗯", "hour": 15},
    {"id": 10, "tag": "情绪低落", "text": "最近总觉得自己效率好低，啥也没干成", "hour": 21},
    {"id": 11, "tag": "纠错", "text": "不对吧，刚才那个公式分母你记反了", "hour": 14},
    {"id": 12, "tag": "夸奖", "text": "你刚才拆的那个方案真干净", "hour": 16},
    {"id": 13, "tag": "突发奇想", "text": "你说能不能做个自动总结每天 git 提交的小玩意", "hour": 19},
    {"id": 14, "tag": "无聊", "text": "好无聊啊，你在干嘛", "hour": 15},
    {"id": 15, "tag": "多点输入", "text": "我买了新键盘，对了午饭吃了牛肉面，还有下午要开两小时会", "hour": 13},
    {"id": 16, "tag": "打断", "text": "先等等，刚才那个任务先别跑", "hour": 14},
    {"id": 17, "tag": "道别", "text": "行，我先去忙了，回头再聊", "hour": 18},
    {"id": 18, "tag": "约提醒", "text": "半小时后叫我一下，别让我忘了看构建结果", "hour": 16},
    {"id": 19, "tag": "争执", "text": "你说话怎么这么冲啊", "hour": 20},
    {"id": 20, "tag": "技术追问", "text": "为什么 SQLite 并发写要开 WAL 模式，底层怎么实现的？", "hour": 11},
]

_CLICHE_PATTERNS = (
    "总的来说",
    "总而言之",
    "希望这对你有帮助",
    "希望对你有帮助",
    "值得注意的是",
    "建议你",
    "作为一个",
    "大模型",
    "程序",
    "AI",
    "不过说回来",
)
_LIST_RE = re.compile(r"(^|\n)\s*(\d+[\.\)、]|[-*•])\s+", re.MULTILINE)


def score_replies(replies: list[str], bubble_counts: list[int] | None = None) -> dict[str, Any]:
    """计算真人感核心量化指标。"""
    non_empty = [r.strip() for r in replies if r.strip()]
    total = len(non_empty)
    if total == 0:
        return {
            "total": len(replies),
            "spoken": 0,
            "silent_rate": 1.0 if replies else 0.0,
            "avg_chars": 0.0,
            "question_ending_rate": 0.0,
            "list_format_rate": 0.0,
            "cliche_rate": 0.0,
            "multi_bubble_rate": 0.0,
        }

    avg_chars = round(sum(len(r) for r in non_empty) / total, 1)
    q_end = sum(1 for r in non_empty if r.endswith(("?", "？")))
    list_hits = sum(1 for r in non_empty if _LIST_RE.search(r))
    cliche_hits = sum(1 for r in non_empty if any(p in r for p in _CLICHE_PATTERNS))
    multi = sum(1 for c in (bubble_counts or []) if c > 1)
    multi_denom = len(bubble_counts) if bubble_counts else total

    return {
        "total": len(replies),
        "spoken": total,
        "silent_rate": round((len(replies) - total) / len(replies), 3),
        "avg_chars": avg_chars,
        "question_ending_rate": round(q_end / total, 3),
        "list_format_rate": round(list_hits / total, 3),
        "cliche_rate": round(cliche_hits / total, 3),
        "multi_bubble_rate": round(multi / multi_denom, 3) if multi_denom else 0.0,
    }


def run_eval(dry_run: bool = False) -> dict[str, Any]:
    if dry_run:
        sample = ["氢仔啊 刚起的名这就忘了？", "行吧\n\n先放着", ""]
        return {
            "mode": "dry_run",
            "scenario_count": len(SCENARIOS),
            "metrics": score_replies(sample, [1, 2, 0]),
        }

    cfg = LLMConfigStore().load()
    llm = OpenAILLMClient(
        api_key=cfg["api_key"],
        base_url=cfg["base_url"],
        model=cfg["model"],
        brain_model=cfg["brain_model"],
        embedding_api_key=cfg["embedding_api_key"],
        embedding_base_url=cfg["embedding_base_url"],
        embedding_model=cfg["embedding_model"],
    )

    records: list[dict[str, Any]] = []
    replies: list[str] = []
    bubble_counts: list[int] = []

    with tempfile.TemporaryDirectory() as tmp:
        engine = create_db_engine(f"sqlite:///{Path(tmp) / 'eval.db'}")
        init_db(engine)
        try:
            for item in SCENARIOS:
                now = datetime(2026, 12, 29, int(item["hour"]), 10, tzinfo=timezone.utc)
                with Session(engine) as session:
                    svc = LivingAgentService(session, llm)
                    ev = IncomingEvent("web", f"eval_{item['id']}", item["text"], created_at=now)
                    res = svc.think(trigger_event=ev, now=now)
                bubbles = res.get("bubbles") or []
                merged = "\n\n".join(bubbles)
                replies.append(merged)
                bubble_counts.append(len(bubbles))
                records.append(
                    {
                        "id": item["id"],
                        "tag": item["tag"],
                        "input": item["text"],
                        "act": res.get("act"),
                        "bubbles": bubbles,
                    }
                )
        finally:
            engine.dispose()

    return {
        "mode": "live",
        "scenario_count": len(SCENARIOS),
        "metrics": score_replies(replies, bubble_counts),
        "records": records,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="living-agent 20 场景真人感评测")
    parser.add_argument("--dry-run", action="store_true", help="离线校验脚本与打分逻辑")
    args = parser.parse_args()
    result = run_eval(dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
