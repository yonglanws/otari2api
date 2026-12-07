"""End-to-end proxy tests against a local fake upstream."""

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from otari_gateway.config import DEFAULTS
from otari_gateway.pool import Pool
from otari_gateway.server import GatewayServer
from otari_gateway.upstream import ProxyRotator


class FakeUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    responses = []
    requests = []

    def log_message(self, fmt, *args):
        pass

    def _next(self):
        if FakeUpstreamHandler.responses:
            return FakeUpstreamHandler.responses.pop(0)
        return 200, "application/json", b'{"ok": true}'

    def _respond(self, status, ctype, body):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        FakeUpstreamHandler.requests.append(
            ("GET", self.path, dict(self.headers), b""))
        self._respond(*self._next())

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        FakeUpstreamHandler.requests.append(
            ("POST", self.path, dict(self.headers), raw))
        status, ctype, body = self._next()
        if ctype == "text/event-stream":
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            self.close_connection = True
            return
        self._respond(status, ctype, body)


class ProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstreamHandler)
        cls.upstream.daemon_threads = True
        cls.upstream_thread = threading.Thread(
            target=cls.upstream.serve_forever,
            kwargs={"poll_interval": 0.05}, daemon=True)
        cls.upstream_thread.start()
        cls.upstream_base = f"http://127.0.0.1:{cls.upstream.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.upstream.shutdown()
        cls.upstream.server_close()
        cls.upstream_thread.join(2)

    def setUp(self):
        FakeUpstreamHandler.responses = []
        FakeUpstreamHandler.requests = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = dict(DEFAULTS)
        self.cfg.update({
            "api_key": "test-api-key",
            "admin_password": "test-admin-pass",
            "accounts_path": os.path.join(self.tmp.name, "accounts.jsonl"),
            "state_path": os.path.join(self.tmp.name, "state.json"),
            "upstream_base": self.upstream_base,
            "max_retries": 2,
        })
        with open(self.cfg["accounts_path"], "w", encoding="utf-8") as fh:
            for i in range(2):
                fh.write(json.dumps({
                    "email": f"u{i}@example.com",
                    "api_key": f"otk_{i}",
                    "balance": 1.0,
                }) + "\n")
        self.pool = Pool(self.cfg)
        self.pool.reload()
        self.server = GatewayServer(("127.0.0.1", 0), self.cfg, self.pool,
                                    ProxyRotator([]))
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def post(self, path, payload, token="test-api-key"):
        req = urllib.request.Request(
            self.base + path, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def get(self, path, token="test-api-key"):
        req = urllib.request.Request(
            self.base + path,
            headers={"Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def test_chat_success_injects_prompt_cache_key(self):
        FakeUpstreamHandler.responses = [
            (200, "application/json", b'{"id": "chat-1"}')]
        status, headers, body = self.post("/v1/chat/completions", {
            "model": "m", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(status, 200)
        self.assertEqual(body, b'{"id": "chat-1"}')
        self.assertIn("application/json", headers["Content-Type"])
        self.assertEqual(len(FakeUpstreamHandler.requests), 1)
        method, path, req_headers, raw = FakeUpstreamHandler.requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertTrue(req_headers["Authorization"].startswith("Bearer otk_"))
        sent = json.loads(raw)
        self.assertTrue(sent["prompt_cache_key"].startswith("ot-"))

    def test_retry_on_401_switches_key(self):
        FakeUpstreamHandler.responses = [
            (401, "application/json", b'{"error": "bad key"}'),
            (200, "application/json", b'{"id": "chat-2"}'),
        ]
        status, _, body = self.post("/v1/chat/completions", {
            "model": "m", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(status, 200)
        self.assertEqual(body, b'{"id": "chat-2"}')
        keys = [req[2]["Authorization"] for req in FakeUpstreamHandler.requests]
        self.assertEqual(len(keys), 2)
        self.assertNotEqual(keys[0], keys[1])

    def test_non_retryable_error_is_returned_verbatim(self):
        payload = b'{"error": {"message": "model not found"}}'
        FakeUpstreamHandler.responses = [(400, "application/json", payload)]
        status, headers, body = self.post("/v1/chat/completions", {
            "model": "nope", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(status, 400)
        self.assertEqual(body, payload)
        self.assertIn("application/json", headers["Content-Type"])
        self.assertEqual(len(FakeUpstreamHandler.requests), 1)

    def test_exhausted_retries_return_last_error(self):
        FakeUpstreamHandler.responses = [
            (401, "application/json", b'{"error": "one"}'),
            (401, "application/json", b'{"error": "two"}'),
        ]
        status, _, body = self.post("/v1/chat/completions", {
            "model": "m", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(status, 401)
        self.assertEqual(body, b'{"error": "two"}')

    def test_stream_is_relayed(self):
        payload = b"data: {\"delta\": 1}\n\ndata: [DONE]\n\n"
        FakeUpstreamHandler.responses = [(200, "text/event-stream", payload)]
        status, headers, body = self.post("/v1/chat/completions", {
            "model": "m", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers["Content-Type"])
        self.assertEqual(body, payload)

    def test_models_are_cached(self):
        FakeUpstreamHandler.responses = [
            (200, "application/json", b'{"data": [{"id": "m1"}]}')]
        first = self.get("/v1/models")
        second = self.get("/v1/models")
        self.assertEqual(first[0], 200)
        self.assertEqual(second[0], 200)
        self.assertEqual(first[2], second[2])
        self.assertEqual(len(FakeUpstreamHandler.requests), 1)

    def test_generic_endpoint_passthrough(self):
        FakeUpstreamHandler.responses = [
            (200, "application/json", b'{"data": [{"embedding": []}]}')]
        status, _, body = self.post("/v1/embeddings", {
            "model": "m", "input": "hi"})
        self.assertEqual(status, 200)
        self.assertEqual(body, b'{"data": [{"embedding": []}]}')
        method, path, _, raw = FakeUpstreamHandler.requests[0]
        self.assertEqual(path, "/v1/embeddings")
        self.assertNotIn("prompt_cache_key", json.loads(raw))

    def test_sticky_session_uses_same_key(self):
        FakeUpstreamHandler.responses = [
            (200, "application/json", b'{"id": "a"}'),
            (200, "application/json", b'{"id": "b"}'),
        ]
        headers = {"Content-Type": "application/json",
                   "Authorization": "Bearer test-api-key",
                   "X-Conversation-Id": "conv-1"}
        for _ in range(2):
            req = urllib.request.Request(
                self.base + "/v1/chat/completions",
                data=json.dumps({"model": "m",
                                 "messages": [{"role": "user", "content": "hi"}]}).encode(),
                method="POST", headers=headers)
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
        keys = [req[2]["Authorization"] for req in FakeUpstreamHandler.requests]
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])


if __name__ == "__main__":
    unittest.main()
