"""Minimal client for the Arena API (https://platform.arena.ai/docs/api).

Standard library only. Covers:
  GET  /v1/models
  POST /v1/chat/completions   (OpenAI format, optional streaming)
  POST /v1/messages           (Anthropic format, optional streaming)
  POST /v1/responses          (OpenAI Responses format)

Retries follow the Errors & status codes page: 429 waits for Retry-After with
exponential backoff, 500/502/503/504 retry after a short delay, and every other
error (400/401/402/403/422...) is raised at once.
"""

from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

DEFAULT_BASE_URL = "https://api.arena.ai"
RETRYABLE = {429, 500, 502, 503, 504}


class ArenaError(Exception):
    def __init__(self, status: int, body: Any, headers: dict[str, str]):
        self.status = status
        self.body = body
        self.headers = headers
        err = body.get("error", {}) if isinstance(body, dict) else {}
        self.code = err.get("code") or err.get("type")
        self.message = err.get("message") or str(body)
        self.trace_id = headers.get("x-arena-trace-id") or err.get("trace_id")
        super().__init__(f"HTTP {status} {self.code}: {self.message} (trace {self.trace_id})")


@dataclass
class Result:
    """One completed call, normalised across the three API formats."""

    model: str
    text: str
    latency_s: float
    status: int = 200
    input_tokens: int | None = None
    output_tokens: int | None = None
    trace_id: str | None = None
    routed_model: str | None = None  # "model" field the API returned
    ttft_s: float | None = None  # time to first token, streaming only
    raw: Any = field(default=None, repr=False)

    def as_dict(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        d.pop("raw", None)
        return d


class ArenaClient:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 120.0,
        max_retries: int = 4,
    ):
        self.api_key = api_key or os.environ.get("ARENA_API_KEY") or windows_user_env("ARENA_API_KEY")
        if not self.api_key:
            raise SystemExit("Set ARENA_API_KEY (or pass api_key). Create one at https://platform.arena.ai/dashboard/keys")
        self.base_url = (base_url or os.environ.get("ARENA_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries

    # ------------------------------------------------------------------ HTTP
    def _headers(self, anthropic: bool = False) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "arena-harness/0.1",
        }
        if anthropic:
            h["anthropic-version"] = "2023-06-01"
        return h

    def _open(self, method: str, path: str, body: dict | None, anthropic: bool = False):
        """Open a request with retries. Returns the open response object."""
        url = f"{self.base_url}{path}"
        data = json.dumps(body).encode() if body is not None else None
        attempt = 0
        while True:
            req = urllib.request.Request(url, data=data, method=method, headers=self._headers(anthropic))
            try:
                return urllib.request.urlopen(req, timeout=self.timeout)
            except urllib.error.HTTPError as e:
                headers = {k.lower(): v for k, v in e.headers.items()}
                raw = e.read().decode(errors="replace")
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    parsed = raw
                err = ArenaError(e.code, parsed, headers)
                if e.code not in RETRYABLE or attempt >= self.max_retries:
                    raise err from None
                wait = _backoff(attempt, headers.get("retry-after"))
                print(f"  ! {err.status} {err.code}, retrying in {wait:.1f}s (attempt {attempt + 1}/{self.max_retries})")
                time.sleep(wait)
                attempt += 1

    def _json(self, method: str, path: str, body: dict | None = None, anthropic: bool = False):
        with self._open(method, path, body, anthropic) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return json.loads(resp.read().decode()), headers

    # ------------------------------------------------------------ Endpoints
    def models(self) -> list[dict]:
        data, _ = self._json("GET", "/v1/models")
        return data.get("data", data if isinstance(data, list) else [])

    def chat(
        self,
        model: str,
        messages: list[dict] | str,
        max_tokens: int = 1024,
        stream: bool = False,
        on_chunk: Callable[[str], None] | None = None,
        **extra: Any,
    ) -> Result:
        """OpenAI Chat Completions. `max_tokens` is always sent: Arena returns
        422 billing_unbounded_request without an output cap."""
        messages = _as_messages(messages)
        body = {"model": model, "messages": messages, "max_tokens": max_tokens, **extra}
        if stream:
            body["stream"] = True
            body.setdefault("stream_options", {"include_usage": True})
            return self._stream(model, "/v1/chat/completions", body, anthropic=False, on_chunk=on_chunk)
        t0 = time.perf_counter()
        data, headers = self._json("POST", "/v1/chat/completions", body)
        dt = time.perf_counter() - t0
        usage = data.get("usage") or {}
        choice = (data.get("choices") or [{}])[0]
        return Result(
            model=model,
            text=(choice.get("message") or {}).get("content") or "",
            latency_s=dt,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            trace_id=headers.get("x-arena-trace-id"),
            routed_model=data.get("model"),
            raw=data,
        )

    def messages(
        self,
        model: str,
        messages: list[dict] | str,
        max_tokens: int = 1024,
        system: str | None = None,
        stream: bool = False,
        on_chunk: Callable[[str], None] | None = None,
        **extra: Any,
    ) -> Result:
        """Anthropic Messages format."""
        body: dict[str, Any] = {"model": model, "messages": _as_messages(messages), "max_tokens": max_tokens, **extra}
        if system:
            body["system"] = system
        if stream:
            body["stream"] = True
            return self._stream(model, "/v1/messages", body, anthropic=True, on_chunk=on_chunk)
        t0 = time.perf_counter()
        data, headers = self._json("POST", "/v1/messages", body, anthropic=True)
        dt = time.perf_counter() - t0
        usage = data.get("usage") or {}
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        return Result(
            model=model,
            text=text,
            latency_s=dt,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            trace_id=headers.get("x-arena-trace-id"),
            routed_model=data.get("model"),
            raw=data,
        )

    def responses(self, model: str, input: str | list, max_output_tokens: int = 1024, **extra: Any) -> Result:
        """OpenAI Responses format (non-streaming)."""
        body = {"model": model, "input": input, "max_output_tokens": max_output_tokens, **extra}
        t0 = time.perf_counter()
        data, headers = self._json("POST", "/v1/responses", body)
        dt = time.perf_counter() - t0
        text = data.get("output_text") or ""
        if not text:
            for item in data.get("output", []):
                for c in item.get("content", []) or []:
                    if c.get("type") in ("output_text", "text"):
                        text += c.get("text", "")
        usage = data.get("usage") or {}
        return Result(
            model=model,
            text=text,
            latency_s=dt,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            trace_id=headers.get("x-arena-trace-id"),
            routed_model=data.get("model"),
            raw=data,
        )

    # ------------------------------------------------------------ Streaming
    def stream_text(self, model: str, messages: list[dict] | str, max_tokens: int = 1024,
                    api: str = "chat") -> Iterator[str]:
        """Yield text chunks as they arrive (for printing live)."""
        anthropic = api == "messages"
        path = "/v1/messages" if anthropic else "/v1/chat/completions"
        body = {"model": model, "messages": _as_messages(messages), "max_tokens": max_tokens, "stream": True}
        with self._open("POST", path, body, anthropic) as resp:
            for event in _sse_events(resp):
                chunk = _delta_text(event, anthropic)
                if chunk:
                    yield chunk

    def _stream(self, model: str, path: str, body: dict, anthropic: bool,
                on_chunk: Callable[[str], None] | None = None) -> Result:
        t0 = time.perf_counter()
        ttft = None
        parts: list[str] = []
        usage_in = usage_out = None
        routed = None
        with self._open("POST", path, body, anthropic) as resp:
            trace = resp.headers.get("X-Arena-Trace-ID")
            for event in _sse_events(resp):
                chunk = _delta_text(event, anthropic)
                if chunk:
                    if ttft is None:
                        ttft = time.perf_counter() - t0
                    parts.append(chunk)
                    if on_chunk:
                        on_chunk(chunk)
                routed = routed or event.get("model") or (event.get("message") or {}).get("model")
                u = event.get("usage") or (event.get("message") or {}).get("usage")
                if u:
                    usage_in = u.get("prompt_tokens", u.get("input_tokens", usage_in))
                    usage_out = u.get("completion_tokens", u.get("output_tokens", usage_out))
        return Result(
            model=model,
            text="".join(parts),
            latency_s=time.perf_counter() - t0,
            input_tokens=usage_in,
            output_tokens=usage_out,
            trace_id=trace,
            routed_model=routed,
            ttft_s=ttft,
        )


# ---------------------------------------------------------------- helpers
def windows_user_env(name: str) -> str | None:
    """Read a user-level variable straight from the Windows registry, so a key
    saved with SetEnvironmentVariable(..., 'User') works even in a terminal
    opened before it was saved. Returns None elsewhere."""
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            return winreg.QueryValueEx(k, name)[0] or None
    except OSError:
        return None


def _as_messages(messages: list[dict] | str) -> list[dict]:
    return [{"role": "user", "content": messages}] if isinstance(messages, str) else messages


def _backoff(attempt: int, retry_after: str | None) -> float:
    base = min(2 ** attempt, 30) + random.random()
    if retry_after:
        try:
            return max(float(retry_after), base)
        except ValueError:
            pass
    return base


def _sse_events(resp) -> Iterator[dict]:
    """Parse a text/event-stream response into JSON payloads."""
    for raw in resp:
        line = raw.decode(errors="replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            return
        try:
            yield json.loads(payload)
        except json.JSONDecodeError:
            continue


def _delta_text(event: dict, anthropic: bool) -> str:
    if anthropic:
        if event.get("type") == "content_block_delta":
            return (event.get("delta") or {}).get("text", "")
        return ""
    choices = event.get("choices") or []
    if not choices:
        return ""
    return (choices[0].get("delta") or {}).get("content") or ""
