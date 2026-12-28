"""OpenAI 兼容协议的 LLM 与 Embedding 客户端封装。"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from openai import OpenAI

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

    def _read_file(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {k: str(v).strip() for k, v in data.items() if isinstance(v, str)}

    def load(self) -> dict[str, str]:
        saved = self._read_file()
        return {
            "api_key": saved.get("api_key") or os.getenv("OPENAI_API_KEY", "").strip(),
            "base_url": saved.get("base_url") or os.getenv("OPENAI_BASE_URL", "").strip(),
            "model": saved.get("model") or os.getenv("OPENAI_MODEL", "").strip() or "gpt-4o-mini",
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
        }

    def public_view(self) -> dict[str, Any]:
        cfg = self.load()
        key = cfg["api_key"]
        emb_key = cfg["embedding_api_key"]
        return {
            "has_api_key": bool(key),
            "api_key_masked": _mask_key(key),
            "base_url": cfg["base_url"],
            "model": cfg["model"],
            "has_embedding_api_key": bool(emb_key),
            "embedding_api_key_masked": _mask_key(emb_key),
            "embedding_base_url": cfg["embedding_base_url"],
            "embedding_model": cfg["embedding_model"],
        }

    def save(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        embedding_api_key: str | None = None,
        embedding_base_url: str | None = None,
        embedding_model: str | None = None,
        clear_api_key: bool = False,
        clear_embedding_api_key: bool = False,
    ) -> dict[str, Any]:
        current = self._read_file()
        if clear_api_key:
            current.pop("api_key", None)
        elif api_key is not None and api_key.strip():
            current["api_key"] = api_key.strip()
        if base_url is not None:
            current["base_url"] = base_url.strip()
        if model is not None:
            current["model"] = model.strip()
        if clear_embedding_api_key:
            current.pop("embedding_api_key", None)
        elif embedding_api_key is not None and embedding_api_key.strip():
            current["embedding_api_key"] = embedding_api_key.strip()
        if embedding_base_url is not None:
            current["embedding_base_url"] = embedding_base_url.strip()
        if embedding_model is not None:
            current["embedding_model"] = embedding_model.strip()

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
        embedding_api_key: str | None = None,
        embedding_base_url: str | None = None,
        embedding_model: str | None = None,
    ) -> None:
        key = (api_key if api_key is not None else os.getenv("OPENAI_API_KEY", "")).strip()
        if not key:
            raise ValueError("missing_api_key")
        url = (base_url if base_url is not None else os.getenv("OPENAI_BASE_URL", "")).strip() or None
        self.model = (model or os.getenv("OPENAI_MODEL", "")).strip() or "gpt-4o-mini"
        self.embedding_model = (
            (embedding_model or os.getenv("OPENAI_EMBEDDING_MODEL", "")).strip() or "text-embedding-3-small"
        )
        self._client = OpenAI(api_key=key, base_url=url)
        emb_key = (
            embedding_api_key if embedding_api_key is not None else os.getenv("OPENAI_EMBEDDING_API_KEY", "")
        ).strip() or key
        emb_url = (
            embedding_base_url if embedding_base_url is not None else os.getenv("OPENAI_EMBEDDING_BASE_URL", "")
        ).strip() or url
        self._embedding_client = (
            self._client if (emb_key, emb_url) == (key, url) else OpenAI(api_key=emb_key, base_url=emb_url)
        )

    def embed(self, text: str) -> list[float]:
        resp = self._embedding_client.embeddings.create(model=self.embedding_model, input=text)
        return list(resp.data[0].embedding)

    def think(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
        tool_dispatcher: ToolDispatcher | None = None,
        *,
        max_steps: int = 5,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        convo = list(messages)
        tool_schemas = [t.to_openai_schema() for t in tools] if tools else None

        for _ in range(max(1, max_steps)):
            kwargs: dict[str, Any] = {"model": self.model, "messages": convo}
            if tool_schemas:
                kwargs["tools"] = tool_schemas
            if temperature is not None:
                kwargs["temperature"] = temperature
            resp = self._client.chat.completions.create(**kwargs)
            msg = resp.choices[0].message
            tool_calls = getattr(msg, "tool_calls", None) or []
            if not tool_calls or tool_dispatcher is None:
                return _parse_json_object(msg.content or "")

            convo.append(msg.model_dump(exclude_none=True))
            for tc in tool_calls:
                args = _parse_json_object(tc.function.arguments or "{}")
                result = tool_dispatcher(tc.function.name, args)
                convo.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

        final_kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": convo,
            "response_format": {"type": "json_object"},
        }
        if temperature is not None:
            final_kwargs["temperature"] = temperature
        final_resp = self._client.chat.completions.create(**final_kwargs)
        return _parse_json_object(final_resp.choices[0].message.content or "")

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
        return (resp.choices[0].message.content or "").strip()
