"""OpenAI 兼容协议的 LLM 与 Embedding 客户端封装。"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)


def _make_openai_client(api_key: str, base_url: str | None) -> Any:
    """惰性导入 openai，使纯标准库工具在未安装 openai 时仍可导入本模块。"""
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise ImportError("缺少 openai 包，请先安装：uv add openai（或 pip install openai）") from exc
    return OpenAI(api_key=api_key, base_url=base_url)

DEFAULT_LLM_CONFIG_PATH = Path(__file__).resolve().parents[2] / "data" / "llm_config.json"


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"


class LLMConfigStore:
    """本地 JSON 模型配置持久化（合并环境变量，非空文件字段优先）。"""

    def __init__(self, path: str | Path = DEFAULT_LLM_CONFIG_PATH) -> None:
        self.path = Path(path)

    def _read_raw(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _read_file(self) -> dict[str, str]:
        return {k: str(v).strip() for k, v in self._read_raw().items() if isinstance(v, str)}

    def load_allowed_dirs(self) -> list[str]:
        raw = self._read_raw().get("allowed_project_dirs")
        if isinstance(raw, list):
            cleaned = [str(p).strip() for p in raw if isinstance(p, str) and str(p).strip()]
            if cleaned:
                return cleaned
        env_raw = os.getenv("WORKER_ALLOWED_DIRS", "").strip()
        if env_raw:
            return [p.strip() for p in env_raw.split(",") if p.strip()]
        return []

    def load(self) -> dict[str, str]:
        saved = self._read_file()
        return {
            "api_key": saved.get("api_key") or os.getenv("OPENAI_API_KEY", "").strip(),
            "base_url": saved.get("base_url") or os.getenv("OPENAI_BASE_URL", "").strip(),
            "model": saved.get("model") or os.getenv("OPENAI_MODEL", "").strip() or "gpt-4o-mini",
            "brain_model": saved.get("brain_model") or os.getenv("OPENAI_BRAIN_MODEL", "").strip(),
            "embedding_api_key": (
                saved.get("embedding_api_key") or os.getenv("OPENAI_EMBEDDING_API_KEY", "").strip()
            ),
            "embedding_base_url": (
                saved.get("embedding_base_url") or os.getenv("OPENAI_EMBEDDING_BASE_URL", "").strip()
            ),
            "embedding_model": (
                saved.get("embedding_model")
                or os.getenv("OPENAI_EMBEDDING_MODEL", "").strip()
                or "text-embedding-3-small"
            ),
            "wecom_bot_id": saved.get("wecom_bot_id") or os.getenv("WECOM_BOT_ID", "").strip(),
            "wecom_bot_secret": saved.get("wecom_bot_secret") or os.getenv("WECOM_BOT_SECRET", "").strip(),
        }

    def public_view(self) -> dict[str, Any]:
        cfg = self.load()
        key = cfg["api_key"]
        emb_key = cfg["embedding_api_key"]
        wecom_secret = cfg["wecom_bot_secret"]
        return {
            "has_api_key": bool(key),
            "api_key_masked": _mask_key(key),
            "base_url": cfg["base_url"],
            "model": cfg["model"],
            "brain_model": cfg["brain_model"],
            "has_embedding_api_key": bool(emb_key),
            "embedding_api_key_masked": _mask_key(emb_key),
            "embedding_base_url": cfg["embedding_base_url"],
            "embedding_model": cfg["embedding_model"],
            "wecom_bot_id": cfg["wecom_bot_id"],
            "has_wecom_bot_secret": bool(wecom_secret),
            "wecom_bot_secret_masked": _mask_key(wecom_secret),
            "allowed_project_dirs": self.load_allowed_dirs(),
        }

    def save(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        brain_model: str | None = None,
        embedding_api_key: str | None = None,
        embedding_base_url: str | None = None,
        embedding_model: str | None = None,
        wecom_bot_id: str | None = None,
        wecom_bot_secret: str | None = None,
        allowed_project_dirs: list[str] | None = None,
        clear_api_key: bool = False,
        clear_embedding_api_key: bool = False,
        clear_wecom_bot_secret: bool = False,
    ) -> dict[str, Any]:
        current: dict[str, Any] = self._read_raw()
        if clear_api_key:
            current.pop("api_key", None)
        elif api_key is not None and api_key.strip():
            current["api_key"] = api_key.strip()
        if base_url is not None:
            current["base_url"] = base_url.strip()
        if model is not None:
            current["model"] = model.strip()
        if brain_model is not None:
            current["brain_model"] = brain_model.strip()
        if clear_embedding_api_key:
            current.pop("embedding_api_key", None)
        elif embedding_api_key is not None and embedding_api_key.strip():
            current["embedding_api_key"] = embedding_api_key.strip()
        if embedding_base_url is not None:
            current["embedding_base_url"] = embedding_base_url.strip()
        if embedding_model is not None:
            current["embedding_model"] = embedding_model.strip()
        if wecom_bot_id is not None:
            current["wecom_bot_id"] = wecom_bot_id.strip()
        if clear_wecom_bot_secret:
            current.pop("wecom_bot_secret", None)
        elif wecom_bot_secret is not None and wecom_bot_secret.strip():
            current["wecom_bot_secret"] = wecom_bot_secret.strip()
        if allowed_project_dirs is not None:
            deduped: list[str] = []
            for item in allowed_project_dirs:
                s = str(item).strip()
                if s and s not in deduped:
                    deduped.append(s)
            current["allowed_project_dirs"] = deduped

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return self.public_view()

ToolDispatcher = Callable[[str, dict[str, Any]], Any]


@dataclass
class ToolSpec:
    """供 think() 使用的工具声明与执行函数。"""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any]
    high_risk: bool = False

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _parse_json_object(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if 0 <= start < end:
            try:
                data = json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                return {}
        else:
            return {}
    return data if isinstance(data, dict) else {}


def _parse_decision(raw: str) -> dict[str, Any]:
    """解析 think() 的最终输出；若模型返回非 JSON 纯文本，则兜底作为直接回复避免静默丢失。"""
    raw_text = raw.strip()
    if not raw_text:
        return {}
    parsed = _parse_json_object(raw_text)
    if parsed:
        return parsed
    return {"thought": "", "should_send": True, "reply_message": raw_text}


def _estimate_messages_chars(messages: list[dict[str, Any]]) -> int:
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            # 多模态块：图片 base64 不计入字符预算，每张按固定 1000 估算，避免误触发上下文压缩
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    total += len(str(part.get("text") or ""))
                else:
                    total += 1000
        elif content is not None:
            total += len(json.dumps(content, ensure_ascii=False))
        tool_calls = msg.get("tool_calls")
        if tool_calls:
            total += len(json.dumps(tool_calls, ensure_ascii=False))
    return total


def _find_tool_turn_starts(convo: list[dict[str, Any]], start_idx: int) -> list[int]:
    """定位从 start_idx 起每一轮 assistant(tool_calls) 的起始索引，保证切分不拆散 tool 协议对。"""
    starts: list[int] = []
    for idx in range(start_idx, len(convo)):
        msg = convo[idx]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            starts.append(idx)
    return starts


def _fallback_truncate_tool_slice(messages: list[dict[str, Any]], max_chars: int = 500) -> str:
    lines: list[str] = []
    for msg in messages:
        role = msg.get("role", "")
        if role == "assistant" and msg.get("tool_calls"):
            names = [
                str((tc.get("function") or {}).get("name", ""))
                for tc in msg.get("tool_calls", [])
                if isinstance(tc, dict)
            ]
            lines.append(f"- 调用工具：{', '.join(n for n in names if n)}")
        elif role == "tool":
            text = str(msg.get("content") or "")
            if len(text) > max_chars:
                text = text[:max_chars] + "...（已截断）"
            lines.append(f"  结果：{text}")
    return "\n".join(lines)


class LLMClient(Protocol):
    """LLM 与向量能力抽象，便于测试注入 mock 实现。"""

    def embed(self, text: str) -> list[float]: ...

    def think(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
        tool_dispatcher: ToolDispatcher | None = None,
        *,
        max_steps: int = 5,
        temperature: float | None = None,
    ) -> dict[str, Any]: ...

    def compress(self, topic: str, summary: str, target_max_chars: int) -> str: ...


class OpenAILLMClient:
    """基于官方 OpenAI SDK 的兼容客户端（可通过环境变量切换供应商）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        brain_model: str | None = None,
        embedding_api_key: str | None = None,
        embedding_base_url: str | None = None,
        embedding_model: str | None = None,
        max_context_chars: int = 24000,
        keep_recent_tool_turns: int = 2,
    ) -> None:
        key = (api_key if api_key is not None else os.getenv("OPENAI_API_KEY", "")).strip()
        if not key:
            raise ValueError("missing_api_key")
        url = (base_url if base_url is not None else os.getenv("OPENAI_BASE_URL", "")).strip() or None
        self.model = (model or os.getenv("OPENAI_MODEL", "")).strip() or "gpt-4o-mini"
        self.brain_model = (brain_model or os.getenv("OPENAI_BRAIN_MODEL", "")).strip() or self.model
        self.embedding_model = (
            (embedding_model or os.getenv("OPENAI_EMBEDDING_MODEL", "")).strip() or "text-embedding-3-small"
        )
        self.max_context_chars = max(4000, int(max_context_chars))
        self.keep_recent_tool_turns = max(1, int(keep_recent_tool_turns))
        self._pending_usage_tokens = 0
        self._client = _make_openai_client(key, url)
        emb_key = (
            embedding_api_key if embedding_api_key is not None else os.getenv("OPENAI_EMBEDDING_API_KEY", "")
        ).strip() or key
        emb_url = (
            embedding_base_url if embedding_base_url is not None else os.getenv("OPENAI_EMBEDDING_BASE_URL", "")
        ).strip() or url
        self._embedding_client = (
            self._client if (emb_key, emb_url) == (key, url) else _make_openai_client(emb_key, emb_url)
        )

    def _record_usage(self, resp: Any, fallback_chars: int = 0) -> None:
        usage = getattr(resp, "usage", None)
        total = int(getattr(usage, "total_tokens", 0) or 0) if usage is not None else 0
        if total <= 0 and fallback_chars > 0:
            total = max(1, fallback_chars // 3)
        self._pending_usage_tokens = int(getattr(self, "_pending_usage_tokens", 0)) + total

    def pop_token_usage(self) -> int:
        used = int(getattr(self, "_pending_usage_tokens", 0))
        self._pending_usage_tokens = 0
        return used

    def embed(self, text: str) -> list[float]:
        resp = self._embedding_client.embeddings.create(model=self.embedding_model, input=text)
        return list(resp.data[0].embedding)

    def _compact_tool_history(self, convo: list[dict[str, Any]], base_len: int) -> list[dict[str, Any]]:
        """当单轮工具调用上下文超过 max_context_chars 时，压缩较早的工具交互，保留最近 N 步原始结果。"""
        if _estimate_messages_chars(convo) <= self.max_context_chars:
            return convo

        turn_starts = _find_tool_turn_starts(convo, base_len)
        if len(turn_starts) <= self.keep_recent_tool_turns:
            return convo

        cutoff = turn_starts[-self.keep_recent_tool_turns]
        old_slice = convo[base_len:cutoff]
        if not old_slice:
            return convo

        transcript_parts: list[str] = []
        for msg in old_slice:
            role = msg.get("role", "")
            if role == "assistant" and msg.get("tool_calls"):
                calls = json.dumps(msg.get("tool_calls"), ensure_ascii=False)
                transcript_parts.append(f"[assistant tool_calls] {calls[:1500]}")
            elif role == "tool":
                transcript_parts.append(f"[tool result] {str(msg.get('content') or '')[:4000]}")
            elif msg.get("content"):
                transcript_parts.append(f"[{role}] {str(msg.get('content'))[:2000]}")
        transcript = "\n".join(transcript_parts)

        try:
            resp = self._client.chat.completions.create(
                model=self.model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "请将下面多步工具调用与返回结果压缩为一段精炼的中文要点摘要（不超过 800 字），"
                            "保留关键文件路径、核心数字/结论、已读取内容与尚未解决的问题，只输出摘要正文。"
                        ),
                    },
                    {"role": "user", "content": transcript},
                ],
                temperature=0.2,
            )
            summary = (resp.choices[0].message.content or "").strip()
            self._record_usage(resp, fallback_chars=len(transcript) + len(summary))
        except Exception:
            logger.warning("In-turn tool context compression failed; falling back to truncation", exc_info=True)
            summary = ""

        if not summary:
            summary = _fallback_truncate_tool_slice(old_slice)

        summary_msg = {
            "role": "user",
            "content": f"【前序工具调用压缩摘要】\n{summary}",
        }
        return [*convo[:base_len], summary_msg, *convo[cutoff:]]

    def summarize_context(self, session_id: str, messages: list[dict[str, str]]) -> dict[str, Any]:
        """将滑出短期窗口的旧对话提炼为海马体记忆条目，并评估重要度（high / normal / low）。"""
        transcript = "\n".join(f"{m.get('role', 'user')}: {m.get('content', '')}" for m in messages)
        resp = self._client.chat.completions.create(
            model=self.model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "请将以下即将滑出短期工作记忆的对话历史提炼为一条海马体记忆总结，只输出严格 JSON：\n"
                        "{\n"
                        '  "topic": "一句话主题（不超过24字）",\n'
                        '  "summary": "提炼后的中文摘要，保留重要事实、用户偏好、文件/论文结论或约定",\n'
                        '  "tags": ["关键标签1", "关键标签2"],\n'
                        '  "importance": "high" | "normal" | "low",\n'
                        '  "emotion_deltas": {"valence": -0.2~0.2, "arousal": -0.2~0.2}\n'
                        "}\n"
                        "评估标准：仅寒暄/过程性对话/无长期价值细节标为 low；"
                        "含用户身份、偏好、项目/论文关键结论或明确约定的标为 normal 或 high。"
                    ),
                },
                {"role": "user", "content": f"会话：{session_id}\n\n{transcript}"},
            ],
            response_format={"type": "json_object"},
            temperature=0.2,
        )
        raw = (resp.choices[0].message.content or "").strip()
        self._record_usage(resp, fallback_chars=len(transcript) + len(raw))
        parsed = _parse_json_object(raw)
        if parsed and str(parsed.get("summary") or "").strip():
            return parsed
        return {
            "topic": f"会话上下文归档（{session_id}）",
            "summary": raw or transcript[:300],
            "tags": ["context_archive"],
            "importance": "low",
            "emotion_deltas": {},
        }

    def think(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
        tool_dispatcher: ToolDispatcher | None = None,
        *,
        max_steps: int = 5,
        temperature: float | None = None,
        on_step: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        convo = list(messages)
        base_len = len(convo)
        tool_schemas = [t.to_openai_schema() for t in tools] if tools else None

        for step_idx in range(max(1, max_steps)):
            kwargs: dict[str, Any] = {"model": self.brain_model, "messages": convo}
            if tool_schemas:
                kwargs["tools"] = tool_schemas
            if temperature is not None:
                kwargs["temperature"] = temperature
            resp = self._client.chat.completions.create(**kwargs)
            msg = resp.choices[0].message
            self._record_usage(resp, fallback_chars=_estimate_messages_chars(convo) + len(msg.content or ""))
            reasoning = str(getattr(msg, "reasoning_content", None) or "").strip()
            tool_calls = getattr(msg, "tool_calls", None) or []
            if on_step is not None:
                if reasoning:
                    on_step({"kind": "thought", "step": step_idx + 1, "text": reasoning[:300]})
                elif tool_calls and (msg.content or "").strip():
                    on_step({"kind": "thought", "step": step_idx + 1, "text": str(msg.content).strip()[:300]})
            if not tool_calls or tool_dispatcher is None:
                parsed = _parse_decision(msg.content or "")
                if on_step is not None and str(parsed.get("thought") or "").strip():
                    on_step({"kind": "thought", "step": step_idx + 1, "text": str(parsed["thought"]).strip()[:300]})
                return parsed

            convo.append(msg.model_dump(exclude_none=True))
            for tc in tool_calls:
                args = _parse_json_object(tc.function.arguments or "{}")
                if on_step is not None:
                    on_step({"kind": "tool", "step": step_idx + 1, "name": tc.function.name, "args": args})
                result = tool_dispatcher(tc.function.name, args)
                convo.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )
            convo = self._compact_tool_history(convo, base_len)

        convo.append(
            {
                "role": "user",
                "content": "工具调用已达本轮步数上限，请立即基于以上已获得的信息输出严格 JSON 意图决策。",
            }
        )
        final_kwargs: dict[str, Any] = {
            "model": self.brain_model,
            "messages": convo,
            "response_format": {"type": "json_object"},
        }
        if temperature is not None:
            final_kwargs["temperature"] = temperature
        final_resp = self._client.chat.completions.create(**final_kwargs)
        final_text = final_resp.choices[0].message.content or ""
        self._record_usage(final_resp, fallback_chars=_estimate_messages_chars(convo) + len(final_text))
        return _parse_decision(final_text)

    def speak(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float | None = None,
        presence_penalty: float = 0.35,
        frequency_penalty: float = 0.25,
    ) -> str:
        """纯文本生成口语回复（嘴阶段）：无 JSON、无工具，使用主 model。"""
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "presence_penalty": presence_penalty,
            "frequency_penalty": frequency_penalty,
        }
        if temperature is not None:
            kwargs["temperature"] = temperature
        try:
            resp = self._client.chat.completions.create(**kwargs)
        except Exception:
            # 部分兼容接口不支持 penalty 参数，自动降级重发
            kwargs.pop("presence_penalty", None)
            kwargs.pop("frequency_penalty", None)
            resp = self._client.chat.completions.create(**kwargs)
        out_text = (resp.choices[0].message.content or "").strip()
        self._record_usage(resp, fallback_chars=_estimate_messages_chars(list(messages)) + len(out_text))
        return out_text

    def compress(self, topic: str, summary: str, target_max_chars: int) -> str:
        resp = self._client.chat.completions.create(
            model=self.model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        f"请将下面记忆总结压缩成不超过 {target_max_chars} 字的更短中文句子，"
                        "保留核心事实与关键人物/日期，只输出压缩后的文本。"
                    ),
                },
                {"role": "user", "content": f"主题：{topic}\n原文：{summary}"},
            ],
        )
        out_text = (resp.choices[0].message.content or "").strip()
        self._record_usage(resp, fallback_chars=len(topic) + len(summary) + len(out_text))
        return out_text
