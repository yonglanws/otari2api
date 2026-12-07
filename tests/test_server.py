import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from otari_gateway.config import DEFAULTS
from otari_gateway.pool import Pool
from otari_gateway.server import GatewayServer
from otari_gateway.upstream import ProxyRotator


def http(method, url, payload=None, token=None, raw=None):
    if raw is not None:
        data = raw
    elif payload is not None:
        data = json.dumps(payload).encode()
    else:
        data = None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = dict(DEFAULTS)
        self.cfg.update({
            "api_key": "test-api-key",
            "admin_password": "test-admin-pass",
            "accounts_path": os.path.join(self.tmp.name, "accounts.jsonl"),
            "state_path": os.path.join(self.tmp.name, "state.json"),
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

    def test_healthz_without_auth(self):
        status, body = http("GET", self.base + "/healthz")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["total"], 2)

    def test_index_served(self):
        status, body = http("GET", self.base + "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Otari", body)

    def test_stats_requires_auth(self):
        status, _ = http("GET", self.base + "/admin/stats")
        self.assertEqual(status, 401)

    def test_stats_accepts_api_key(self):
        status, body = http("GET", self.base + "/admin/stats", token="test-api-key")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)["rows"]), 2)

    def test_stats_accepts_admin_password(self):
        # Regression: the WebUI logs in with admin_password and then reuses it
        # as the Bearer token; that must work even when it differs from api_key.
        status, body = http("GET", self.base + "/admin/stats", token="test-admin-pass")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)["rows"]), 2)

    def test_login(self):
        status, _ = http("POST", self.base + "/admin/login", {"password": "wrong"})
        self.assertEqual(status, 401)
        status, _ = http("POST", self.base + "/admin/login",
                         {"password": "test-admin-pass"})
        self.assertEqual(status, 200)

    def test_strategy_update_and_validation(self):
        status, body = http("POST", self.base + "/admin/strategy",
                            {"strategy": "round_robin"}, token="test-admin-pass")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["strategy"], "round_robin")
        self.assertEqual(self.cfg["selection_strategy"], "round_robin")
        status, _ = http("POST", self.base + "/admin/strategy",
                         {"strategy": "nope"}, token="test-admin-pass")
        self.assertEqual(status, 400)

    def test_add_account_requires_auth(self):
        status, _ = http("POST", self.base + "/admin/accounts",
                         {"api_key": "otk_new"})
        self.assertEqual(status, 401)

    def test_add_account_appends_and_reloads(self):
        status, body = http("POST", self.base + "/admin/accounts", {
            "api_key": "otk_new",
            "email": "new@example.com",
            "password": "pw",
            "balance": 2.5,
        }, token="test-admin-pass")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["added"], 1)
        self.assertEqual(data["total"], 3)
        self.assertIn("otk_new", self.pool.by_key)
        self.assertEqual(self.pool.state["otk_new"]["balance"], 2.5)
        with open(self.cfg["accounts_path"], encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[-1]["api_key"], "otk_new")
        status, body = http("GET", self.base + "/admin/stats", token="test-api-key")
        self.assertEqual(len(json.loads(body)["rows"]), 3)

    def test_add_account_duplicate_skipped(self):
        status, body = http("POST", self.base + "/admin/accounts",
                            {"api_key": "otk_0"}, token="test-api-key")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["added"], 0)
        self.assertEqual(data["skipped"], 1)
        self.assertEqual(data["total"], 2)

    def test_add_account_validation_errors(self):
        status, body = http("POST", self.base + "/admin/accounts",
                            {"email": "no-key@example.com"}, token="test-api-key")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["added"], 0)
        self.assertEqual(len(data["errors"]), 1)
        self.assertEqual(data["total"], 2)

        status, body = http("POST", self.base + "/admin/accounts",
                            {"api_key": "otk_bad", "balance": "abc"},
                            token="test-api-key")
        data = json.loads(body)
        self.assertEqual(data["added"], 0)
        self.assertEqual(len(data["errors"]), 1)

    def test_add_accounts_bulk_mixed(self):
        status, body = http("POST", self.base + "/admin/accounts", {
            "accounts": [
                {"api_key": "otk_new1"},
                {"api_key": "otk_0"},
                {"email": "missing-key"},
                {"api_key": "otk_new2", "balance": 1},
            ],
        }, token="test-admin-pass")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["added"], 2)
        self.assertEqual(data["skipped"], 1)
        self.assertEqual(len(data["errors"]), 1)
        self.assertEqual(data["total"], 4)

    def test_add_accounts_empty_list(self):
        status, _ = http("POST", self.base + "/admin/accounts",
                         {"accounts": []}, token="test-api-key")
        self.assertEqual(status, 400)

    def test_add_accounts_invalid_json(self):
        status, _ = http("POST", self.base + "/admin/accounts",
                         raw=b"{bad", token="test-api-key")
        self.assertEqual(status, 400)

    def test_chat_requires_auth(self):
        status, _ = http("POST", self.base + "/v1/chat/completions", {"model": "m"})
        self.assertEqual(status, 401)

    def test_chat_rejects_bad_json(self):
        status, _ = http("POST", self.base + "/v1/chat/completions",
                         raw=b"{bad", token="test-api-key")
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
