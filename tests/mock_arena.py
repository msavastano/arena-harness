"""Tiny local stand-in for the Arena API, for offline testing of the harness.

  python tests/mock_arena.py 8765
  ARENA_API_KEY=x ARENA_BASE_URL=http://127.0.0.1:8765 python harness.py ask hi

Not the real API: responses are canned echoes in each format. A prompt that
contains "RATE_LIMIT_ONCE" gets one 429 first; "BAD_REQUEST" gets a 400.
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

seen_rate_limit = set()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, headers=None):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Arena-Trace-ID", "trace-mock")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth(self):
        if not self.headers.get("Authorization", "").startswith("Bearer "):
            self._send(401, {"error": {"code": "missing_or_invalid_bearer_token", "message": "no key",
                                       "type": "invalid_request_error", "trace_id": "trace-mock"}})
            return False
        return True

    def do_GET(self):
        if not self._auth():
            return
        if self.path == "/v1/models":
            return self._send(200, {"object": "list", "data": [
                {"id": "arena-auto", "owned_by": "arena"}, {"id": "mock-model", "owned_by": "mock"}]})
        self._send(404, {"error": {"code": "api_path_not_found", "message": self.path, "type": "invalid_request_error"}})

    def do_POST(self):
        if not self._auth():
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "max_tokens" not in body and "max_output_tokens" not in body:
            return self._send(422, {"error": {"code": "billing_unbounded_request", "message": "set max tokens",
                                              "type": "invalid_request_error"}})
        text_in = json.dumps(body.get("messages") or body.get("input"))
        if "BAD_REQUEST" in text_in:
            return self._send(400, {"error": {"code": "invalid_request", "message": "bad", "type": "invalid_request_error"}})
        if "RATE_LIMIT_ONCE" in text_in and text_in not in seen_rate_limit:
            seen_rate_limit.add(text_in)
            return self._send(429, {"error": {"code": "rate_limit_exceeded", "message": "slow down",
                                              "type": "invalid_request_error"}},
                              {"Retry-After": "1", "X-Arena-Rate-Limit-Dimension": "rps"})
        model = body["model"]
        reply = "391" if "17 * 23" in text_in else f"echo from {model}"
        served = "arena-router" if model == "arena-auto" else model

        if self.path == "/v1/chat/completions":
            if body.get("stream"):
                return self._sse([
                    {"model": served, "choices": [{"delta": {"content": w + " "}}]} for w in reply.split()
                ] + [{"model": served, "choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}}],
                    done=True)
            return self._send(200, {"model": served, "choices": [{"message": {"role": "assistant", "content": reply}}],
                                    "usage": {"prompt_tokens": 5, "completion_tokens": 3}})
        if self.path == "/v1/messages":
            if body.get("stream"):
                return self._sse(
                    [{"type": "message_start", "message": {"model": served, "usage": {"input_tokens": 5}}}]
                    + [{"type": "content_block_delta", "delta": {"type": "text_delta", "text": w + " "}}
                       for w in reply.split()]
                    + [{"type": "message_delta", "usage": {"output_tokens": 3}}, {"type": "message_stop"}])
            return self._send(200, {"model": served, "content": [{"type": "text", "text": reply}],
                                    "usage": {"input_tokens": 5, "output_tokens": 3}})
        if self.path == "/v1/responses":
            return self._send(200, {"model": served, "output": [
                {"type": "message", "content": [{"type": "output_text", "text": reply}]}],
                "usage": {"input_tokens": 5, "output_tokens": 3}})
        self._send(404, {"error": {"code": "api_path_not_found", "message": self.path, "type": "invalid_request_error"}})

    def _sse(self, events, done=False):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("X-Arena-Trace-ID", "trace-mock")
        self.end_headers()
        for e in events:
            self.wfile.write(f"data: {json.dumps(e)}\n\n".encode())
            self.wfile.flush()
        if done:
            self.wfile.write(b"data: [DONE]\n\n")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"mock Arena API on http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
