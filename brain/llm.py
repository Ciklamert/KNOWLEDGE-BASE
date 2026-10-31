"""Minimal client for the corporate OpenAI-compatible API: /chat/completions (with optional tool calling)
and /embeddings. It is the only code in this server that talks to the AI service."""
from __future__ import annotations

import threading

import httpx
import numpy as np

from . import settings as cfg


class LLMError(RuntimeError):
    def __init__(self, msg: str, status: int = 0):
        super().__init__(msg)
        self.status = status


def _client() -> httpx.Client:
    return httpx.Client(verify=cfg.tls_verify(), trust_env=True)


def _post(url: str, key: str, body: dict, timeout: float) -> dict:
    if not url.startswith("http"):
        raise LLMError("BRAIN_LLM_BASE_URL is not set")
    try:
        with _client() as c:
            r = c.post(url, json=body, timeout=timeout, headers={"Authorization": f"Bearer {key}"})
    except httpx.TimeoutException:
        raise LLMError(f"timeout after {timeout:.0f}s calling {url}") from None
    except httpx.HTTPError as exc:
        raise LLMError(f"cannot reach {url}: {exc}") from None
    if r.status_code >= 400:
        raise LLMError(f"{url} -> HTTP {r.status_code}: {r.text[:400]}", r.status_code)
    try:
        return r.json()
    except ValueError:
        raise LLMError(f"{url} returned non-JSON: {r.text[:200]}") from None


_meter = threading.local()


def start_meter() -> None:
    """Count the chat calls and tokens of the current thread (one ask / enhance / guide / requirements run)."""
    _meter.usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}


def read_meter() -> dict:
    return dict(getattr(_meter, "usage", None) or {})


def chat(messages: list[dict], model: str, timeout: float | None = None, max_tokens: int = 1000,
         temperature: float = 0.1, tools: list[dict] | None = None) -> dict:
    """Return the assistant message dict ({"content": ..., "tool_calls": [...]})."""
    body = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
    if tools:
        body.update(tools=tools, tool_choice="auto")
    base = cfg.get("BRAIN_LLM_BASE_URL").rstrip("/")
    data = _post(f"{base}/chat/completions", cfg.get("BRAIN_LLM_API_KEY"), body, timeout or cfg.get("BRAIN_LLM_TIMEOUT"))
    try:
        msg = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        raise LLMError(f"unexpected chat response: {str(data)[:300]}") from None
    msg["content"] = (msg.get("content") or "").strip()
    usage = getattr(_meter, "usage", None)
    if usage is not None:
        u = data.get("usage") or {}
        usage["calls"] += 1
        usage["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
        usage["completion_tokens"] += int(u.get("completion_tokens") or 0)
    return msg


def embed(texts: list[str], timeout: float | None = None, cache: bool = True) -> list[list[float]]:
    """Vectors of these texts. Texts embedded before with the same model come from the vector store; only the
    others are sent to the API (and stored)."""
    if not cache:
        return _embed_api(texts, timeout)
    from . import vectorstore
    model, store = cfg.get("BRAIN_EMBEDDING_MODEL"), vectorstore.store()
    ids = [vectorstore.key(model, t) for t in texts]
    found = store.get(ids)
    todo = [i for i, k in enumerate(ids) if k not in found]
    if todo:
        rows = _embed_api([texts[i] for i in todo], timeout)
        store.put({ids[i]: v for i, v in zip(todo, rows)})
        found.update({ids[i]: np.asarray(v, dtype=np.float32) for i, v in zip(todo, rows)})
    return [list(map(float, found[k])) for k in ids]


def embed_ids(texts: list[str], timeout: float | None = None) -> list[bytes]:
    """The vector-store ids of these texts, embedding (and storing) only those not stored yet: what indexes keep."""
    from . import vectorstore
    model, store = cfg.get("BRAIN_EMBEDDING_MODEL"), vectorstore.store()
    ids = [vectorstore.key(model, t) for t in texts]
    have = store.has(ids)
    todo = list({k: i for i, k in enumerate(ids) if k not in have}.values())
    if todo:
        rows = _embed_api([texts[i] for i in todo], timeout)
        store.put({ids[i]: v for i, v in zip(todo, rows)})
    return ids


def _embed_api(texts: list[str], timeout: float | None) -> list[list[float]]:
    base = (cfg.get("BRAIN_EMBEDDING_BASE_URL") or cfg.get("BRAIN_LLM_BASE_URL")).rstrip("/")
    key = cfg.get("BRAIN_EMBEDDING_API_KEY") or cfg.get("BRAIN_LLM_API_KEY")
    data = _post(f"{base}/embeddings", key, {"model": cfg.get("BRAIN_EMBEDDING_MODEL"), "input": texts},
                 timeout or cfg.get("BRAIN_LLM_TIMEOUT"))
    rows = [r["embedding"] for r in sorted(data.get("data", []), key=lambda d: d.get("index", 0))]
    if len(rows) != len(texts):
        raise LLMError(f"embeddings: asked for {len(texts)} vectors, got {len(rows)}")
    return rows


_models: dict = {"t": 0.0, "list": []}


def models() -> list[str]:
    """Model ids the corporate API lists (GET /models), cached for a minute."""
    import time
    if time.time() - _models["t"] < 60 and _models["list"]:
        return _models["list"]
    base = cfg.get("BRAIN_LLM_BASE_URL").rstrip("/")
    if not base.startswith("http"):
        raise LLMError("BRAIN_LLM_BASE_URL is not set")
    try:
        with _client() as c:
            r = c.get(f"{base}/models", timeout=15, headers={"Authorization": f"Bearer {cfg.get('BRAIN_LLM_API_KEY')}"})
    except httpx.HTTPError as exc:
        raise LLMError(f"cannot list models: {exc}") from None
    if r.status_code >= 400:
        raise LLMError(f"{base}/models -> HTTP {r.status_code}", r.status_code)
    ids = sorted({str(m.get("id")) for m in (r.json().get("data") or []) if isinstance(m, dict) and m.get("id")})
    _models.update(t=time.time(), list=ids)
    return ids


def check() -> dict:
    """Start-up / doctor probe: one tiny chat call and one embedding call."""
    out = {"chat": None, "embedding": None, "dim": None, "errors": []}
    try:
        out["chat"] = bool(chat([{"role": "user", "content": "Reply with: OK"}], cfg.get("BRAIN_LLM_MODEL"),
                                timeout=min(60.0, cfg.get("BRAIN_LLM_TIMEOUT")), max_tokens=5) is not None)
    except LLMError as exc:
        out["chat"] = False
        out["errors"].append(f"chat: {exc}")
    try:
        v = embed(["health check"], timeout=min(60.0, cfg.get("BRAIN_LLM_TIMEOUT")), cache=False)
        out["dim"] = len(v[0]) if v else None
        out["embedding"] = out["dim"] == cfg.get("BRAIN_EMBEDDING_DIM")
        if not out["embedding"]:
            out["errors"].append(f"embedding: model returns {out['dim']} dimensions but BRAIN_EMBEDDING_DIM="
                                 f"{cfg.get('BRAIN_EMBEDDING_DIM')}")
    except LLMError as exc:
        out["embedding"] = False
        out["errors"].append(f"embedding: {exc}")
    return out
