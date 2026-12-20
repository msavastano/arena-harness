#!/usr/bin/env python3
"""Local web UI for the Arena harness.

  python ui.py              # opens http://127.0.0.1:8787 in your browser
  python ui.py --port 9000 --no-browser

Listens on 127.0.0.1 only. Every API call from the page carries a random
per-launch token, and the Host header must be localhost, so other websites
you visit can't drive it or read your key. The key is never sent back to
the browser; the page only sees whether one is set and its last 4 characters.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import harness  # noqa: E402
from arena import DEFAULT_BASE_URL, ArenaClient, ArenaError, windows_user_env  # noqa: E402

TOKEN = secrets.token_urlsafe(24)
PROMPTS_DIR = ROOT / "prompts"
RUNS_DIR = ROOT / "runs"


class State:
    lock = threading.Lock()
    key: str | None = None
    key_source: str = "none"
    base_url: str = os.environ.get("ARENA_BASE_URL") or DEFAULT_BASE_URL
    cancel = threading.Event()

    @classmethod
    def load_key(cls) -> None:
        if os.environ.get("ARENA_API_KEY"):
            cls.key, cls.key_source = os.environ["ARENA_API_KEY"], "environment"
        elif windows_user_env("ARENA_API_KEY"):
            cls.key, cls.key_source = windows_user_env("ARENA_API_KEY"), "Windows user environment"

    @classmethod
    def client(cls, timeout: float = 180.0) -> ArenaClient:
        if not cls.key:
            raise MissingKey()
        return ArenaClient(api_key=cls.key, base_url=cls.base_url, timeout=timeout)


class MissingKey(Exception):
    pass


def save_windows_user_env(name: str, value: str | None) -> None:
    """Persist (or delete) a user-level environment variable on Windows, the same
    place [Environment]::SetEnvironmentVariable(..., 'User') writes to."""
    import ctypes
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as k:
        if value:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
        else:
            try:
                winreg.DeleteValue(k, name)
            except FileNotFoundError:
                pass
    # Tell Explorer so newly opened terminals see the change.
    HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG = 0xFFFF, 0x1A, 0x2
    ctypes.windll.user32.SendMessageTimeoutW(HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment",
                                             SMTO_ABORTIFHUNG, 2000, None)


def safe_prompt_file(name: str) -> Path | None:
    p = (PROMPTS_DIR / name).resolve()
    if p.parent != PROMPTS_DIR.resolve() or p.suffix != ".jsonl":
        return None
    return p


class Handler(BaseHTTPRequestHandler):
    server_version = "arena-harness-ui"

    def log_message(self, fmt, *args):
        pass

    # ---------------------------------------------------------------- guards
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _token_ok(self) -> bool:
        return secrets.compare_digest(self.headers.get("X-Harness-Token", ""), TOKEN)

    # --------------------------------------------------------------- helpers
    def _json(self, code: int, obj) -> None:
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _start_stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

    def _emit(self, obj) -> None:
        self.wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
        self.wfile.flush()

    def _status(self) -> dict:
        k = State.key
        return {
            "key_set": bool(k),
            "key_hint": f"…{k[-4:]}" if k and len(k) > 8 else ("set" if k else None),
            "key_source": State.key_source,
            "base_url": State.base_url,
            "windows": os.name == "nt",
        }

    # ------------------------------------------------------------------ GET
    def do_GET(self):
        if not self._host_ok():
            return self._json(403, {"error": "bad host"})
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", TOKEN)
            data = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
            self.end_headers()
            return self.wfile.write(data)
        if not self._token_ok():
            return self._json(403, {"error": "missing token"})
        if path == "/api/status":
            return self._json(200, self._status())
        if path == "/api/models":
            try:
                return self._json(200, {"models": State.client().models()})
            except MissingKey:
                return self._json(400, {"error": "Set your API key first."})
            except ArenaError as e:
                return self._json(e.status, {"error": str(e)})
            except Exception as e:
                return self._json(502, {"error": f"{type(e).__name__}: {e}"})
        if path == "/api/prompts":
            files = sorted(p.name for p in PROMPTS_DIR.glob("*.jsonl"))
            return self._json(200, {"files": files})
        if path.startswith("/api/prompts/"):
            f = safe_prompt_file(path.rsplit("/", 1)[1])
            if not f or not f.exists():
                return self._json(404, {"error": "not found"})
            return self._json(200, {"name": f.name, "text": f.read_text(encoding="utf-8")})
        if path == "/api/runs":
            files = sorted(RUNS_DIR.glob("run-*.jsonl"), reverse=True)[:30] if RUNS_DIR.exists() else []
            return self._json(200, {"files": [p.name for p in files], "dir": str(RUNS_DIR)})
        if path.startswith("/api/runs/"):
            name = path.rsplit("/", 1)[1]
            f = (RUNS_DIR / name).resolve()
            if f.parent != RUNS_DIR.resolve() or not f.exists():
                return self._json(404, {"error": "not found"})
            rows = [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
            models = list(dict.fromkeys(r["model"] for r in rows))
            return self._json(200, {"name": name, "rows": rows, "summary": harness.summary_rows(rows, models)})
        self._json(404, {"error": "not found"})

    # ----------------------------------------------------------------- POST
    def do_POST(self):
        if not self._host_ok() or not self._token_ok():
            return self._json(403, {"error": "forbidden"})
        path = urlparse(self.path).path
        try:
            body = self._body()
        except json.JSONDecodeError:
            return self._json(400, {"error": "bad JSON"})

        if path == "/api/settings":
            with State.lock:
                if "base_url" in body:
                    State.base_url = (body["base_url"] or DEFAULT_BASE_URL).strip().rstrip("/")
                if body.get("clear_key"):
                    State.key, State.key_source = None, "none"
                    if body.get("persist") and os.name == "nt":
                        save_windows_user_env("ARENA_API_KEY", None)
                elif body.get("key"):
                    State.key, State.key_source = body["key"].strip(), "entered in UI (this session only)"
                    if body.get("persist"):
                        if os.name != "nt":
                            return self._json(400, {"error": "Saving is only supported on Windows. "
                                                             "Set ARENA_API_KEY in your shell profile instead."})
                        save_windows_user_env("ARENA_API_KEY", State.key)
                        State.key_source = "Windows user environment"
            return self._json(200, self._status())

        if path == "/api/test-key":
            try:
                n = len(State.client(timeout=30).models())
                return self._json(200, {"ok": True, "models": n})
            except MissingKey:
                return self._json(400, {"ok": False, "error": "No API key set."})
            except ArenaError as e:
                return self._json(200, {"ok": False, "error": str(e)})
            except Exception as e:
                return self._json(200, {"ok": False, "error": f"{type(e).__name__}: {e}"})

        if path == "/api/ask":
            return self._ask(body)
        if path == "/api/run":
            return self._run(body)
        if path == "/api/cancel":
            State.cancel.set()
            return self._json(200, {"ok": True})
        self._json(404, {"error": "not found"})

    def _ask(self, b: dict) -> None:
        try:
            client = State.client()
        except MissingKey:
            return self._json(400, {"error": "Set your API key first (Settings tab)."})
        api = b.get("api", "chat")
        stream = bool(b.get("stream")) and api != "responses"
        self._start_stream()
        try:
            r = harness.call(client, api, b.get("model") or "arena-auto", b.get("prompt", ""),
                             int(b.get("max_tokens") or 1024), system=b.get("system") or None, stream=stream,
                             on_chunk=(lambda c: self._emit({"type": "chunk", "text": c})) if stream else None)
            self._emit({"type": "done", "result": r.as_dict()})
        except ArenaError as e:
            self._emit({"type": "error", "status": e.status, "code": e.code, "message": e.message,
                        "trace_id": e.trace_id, "billing_url": (e.body.get("error", {}) if isinstance(e.body, dict)
                                                                 else {}).get("billing_url")})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._emit({"type": "error", "status": 0, "code": type(e).__name__, "message": str(e)})

    def _run(self, b: dict) -> None:
        try:
            client = State.client()
        except MissingKey:
            return self._json(400, {"error": "Set your API key first (Settings tab)."})
        if b.get("prompts_text"):
            prompts = harness.parse_prompts(b["prompts_text"])
        else:
            f = safe_prompt_file(b.get("prompts_file") or "")
            if not f or not f.exists():
                return self._json(400, {"error": "Pick a prompt file or paste prompts."})
            prompts = harness.load_prompts(f)
        models = [m for m in (b.get("models") or []) if m]
        if not prompts or not models:
            return self._json(400, {"error": "Need at least one prompt and one model."})
        out = b.get("out") or str(RUNS_DIR)
        State.cancel.clear()
        self._start_stream()
        rows = []
        try:
            for kind, data in harness.run_suite(
                client, prompts, models, api=b.get("api", "chat"), max_tokens=int(b.get("max_tokens") or 1024),
                repeat=max(1, int(b.get("repeat") or 1)), concurrency=max(1, int(b.get("concurrency") or 2)),
                stream=bool(b.get("stream")), out_dir=out, cancel=State.cancel,
            ):
                if kind == "row":
                    rows.append(data)
                self._emit({"type": kind, "data": data})
            self._emit({"type": "summary", "data": harness.summary_rows(rows, models)})
        except (BrokenPipeError, ConnectionResetError):
            State.cancel.set()  # page closed: skip remaining calls


def main() -> None:
    ap = argparse.ArgumentParser(description="Arena harness web UI")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    State.load_key()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Arena harness UI on {url}  (key: {State.key_source}). Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
