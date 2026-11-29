"""chat(messages, tools) for any OpenAI-compatible provider (DeepSeek, OpenAI, vLLM, Ollama, ...).

Switching provider is a matter of LLM_BASE_URL / LLM_API_KEY / LLM_MODEL.
"""
import json
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import settings

log = logging.getLogger("llm")


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMReply:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw_message: dict[str, Any] = field(default_factory=dict)


class LLMError(RuntimeError):
    pass


def _client(base_url: str, api_key: str) -> httpx.Client:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=settings.llm_timeout)


def chat(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
         temperature: float = 0.3, max_tokens: int = 800) -> LLMReply:
    body: dict[str, Any] = {"model": settings.llm_model, "messages": messages,
                            "temperature": temperature, "max_tokens": max_tokens}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    with _client(settings.llm_base_url, settings.llm_api_key) as c:
        r = c.post("/chat/completions", json=body)
    if r.status_code >= 400:
        raise LLMError(f"LLM HTTP {r.status_code}: {r.text[:500]}")
    msg = r.json()["choices"][0]["message"]
    calls = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function", {})
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {"_raw": fn.get("arguments")}
        calls.append(ToolCall(id=tc.get("id", ""), name=fn.get("name", ""), arguments=args))
    raw = {"role": "assistant", "content": msg.get("content")}
    if msg.get("tool_calls"):
        raw["tool_calls"] = msg["tool_calls"]
    return LLMReply(content=msg.get("content"), tool_calls=calls, raw_message=raw)


def complete(system: str, user: str, max_tokens: int = 400) -> str:
    """Plain text completion (summaries, handoff notes)."""
    return chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                max_tokens=max_tokens, temperature=0.2).content or ""


def embeddings_enabled() -> bool:
    return bool(settings.embed_model)


def embed(texts: list[str]) -> list[list[float]] | None:
    if not embeddings_enabled() or not texts:
        return None
    base = settings.embed_base_url or settings.llm_base_url
    key = settings.embed_api_key or settings.llm_api_key
    with _client(base, key) as c:
        r = c.post("/embeddings", json={"model": settings.embed_model, "input": texts})
    if r.status_code >= 400:
        raise LLMError(f"Embedding HTTP {r.status_code}: {r.text[:500]}")
    data = sorted(r.json()["data"], key=lambda d: d["index"])
    vecs = [d["embedding"] for d in data]
    if vecs and len(vecs[0]) != settings.embed_dim:
        raise LLMError(f"Embedding size {len(vecs[0])} != EMBED_DIM {settings.embed_dim}")
    return vecs
