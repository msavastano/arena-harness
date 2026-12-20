"""Offline tests against tests/mock_arena.py. Run: python -m unittest tests.test_harness -v"""

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import harness  # noqa: E402
from arena import ArenaClient, ArenaError  # noqa: E402
from mock_arena import H  # noqa: E402


class HarnessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = ArenaClient(api_key="test", base_url=cls.url, max_retries=2)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_models(self):
        self.assertIn("arena-auto", [m["id"] for m in self.client.models()])

    def test_chat(self):
        r = self.client.chat("arena-auto", "What is 17 * 23?")
        self.assertEqual(r.text, "391")
        self.assertEqual(r.routed_model, "arena-router")
        self.assertEqual(r.trace_id, "trace-mock")
        self.assertEqual((r.input_tokens, r.output_tokens), (5, 3))

    def test_chat_stream(self):
        r = self.client.chat("mock-model", "hi", stream=True)
        self.assertEqual(r.text.strip(), "echo from mock-model")
        self.assertIsNotNone(r.ttft_s)
        self.assertEqual(r.output_tokens, 3)

    def test_messages_and_stream(self):
        self.assertEqual(self.client.messages("mock-model", "hi", system="be brief").text, "echo from mock-model")
        r = self.client.messages("mock-model", "hi", stream=True)
        self.assertEqual(r.text.strip(), "echo from mock-model")
        self.assertEqual((r.input_tokens, r.output_tokens), (5, 3))

    def test_responses(self):
        self.assertEqual(self.client.responses("mock-model", "hi").text, "echo from mock-model")

    def test_retry_on_429(self):
        with contextlib.redirect_stdout(io.StringIO()):
            r = self.client.chat("mock-model", "RATE_LIMIT_ONCE please")
        self.assertEqual(r.text, "echo from mock-model")

    def test_no_retry_on_400(self):
        with self.assertRaises(ArenaError) as cm:
            self.client.chat("mock-model", "BAD_REQUEST")
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "invalid_request"))

    def test_bad_key(self):
        c = ArenaClient(api_key="x", base_url=self.url)
        c._headers = lambda anthropic=False: {"Content-Type": "application/json"}
        with self.assertRaises(ArenaError) as cm:
            c.models()
        self.assertEqual(cm.exception.status, 401)

    def test_run_suite(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ["ARENA_API_KEY"] = "test"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = harness.main(["--base-url", self.url, "run", str(ROOT / "prompts" / "example.jsonl"),
                                   "--models", "arena-auto,mock-model", "--out", d])
            self.assertEqual(rc, 0)
            files = list(Path(d).glob("run-*.jsonl"))
            rows = [json.loads(line) for line in files[0].read_text().splitlines()]
            self.assertEqual(len(rows), 8)
            self.assertTrue(all(r["ok"] for r in rows))
            arith = [r for r in rows if r["prompt_id"] == "arith"]
            self.assertTrue(all(r["passed"] for r in arith))


if __name__ == "__main__":
    unittest.main()
