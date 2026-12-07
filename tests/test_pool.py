import json
import os
import tempfile
import time
import unittest

from otari_gateway.config import DEFAULTS
from otari_gateway.pool import Pool


def account(email, key, balance=1.0):
    return {"email": email, "password": "pw", "api_key": key, "balance": balance}


class PoolTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def make_pool(self, rows, **overrides):
        cfg = dict(DEFAULTS)
        cfg.update({
            "accounts_path": os.path.join(self.tmp.name, "accounts.jsonl"),
            "state_path": os.path.join(self.tmp.name, "state.json"),
        })
        cfg.update(overrides)
        with open(cfg["accounts_path"], "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
        pool = Pool(cfg)
        pool.reload()
        return pool


class PoolTest(PoolTestBase):
    def test_reload_and_state_defaults(self):
        pool = self.make_pool([account("a@x", "otk_a"), account("b@x", "otk_b")])
        self.assertEqual(len(pool.accounts), 2)
        self.assertEqual(pool.state["otk_a"]["in_flight"], 0)
        self.assertEqual(pool.state["otk_a"]["balance"], 1.0)
        self.assertEqual(pool.state["otk_a"]["email"], "a@x")

    def test_malformed_lines_skipped(self):
        pool = self.make_pool([account("a@x", "otk_a")])
        with open(pool.cfg["accounts_path"], "a", encoding="utf-8") as fh:
            fh.write("{broken\n")
        pool.mtime = 0  # force a reload
        pool.reload()
        self.assertEqual(len(pool.accounts), 1)

    def test_pick_reserves_and_release_frees(self):
        pool = self.make_pool([account("a@x", "otk_a")])
        picked = pool.pick()
        self.assertIsNotNone(picked)
        key = picked["api_key"]
        self.assertEqual(pool.state[key]["in_flight"], 1)
        self.assertEqual(pool.global_in_flight, 1)
        pool.release(key)
        self.assertEqual(pool.state[key]["in_flight"], 0)
        self.assertEqual(pool.global_in_flight, 0)

    def test_in_flight_cap(self):
        pool = self.make_pool([account("a@x", "otk_a")], max_in_flight_per_key=1)
        picked = pool.pick()
        self.assertIsNotNone(picked)
        self.assertIsNone(pool.pick())
        pool.release(picked["api_key"])
        self.assertIsNotNone(pool.pick())

    def test_breaker_blocks_key(self):
        pool = self.make_pool([account("a@x", "otk_a")])
        for _ in range(3):
            pool.report("otk_a", 401)
        self.assertGreater(pool.state["otk_a"]["breaker_until"], time.time())
        self.assertIsNone(pool.pick())

    def test_429_does_not_shorten_existing_cooldown(self):
        pool = self.make_pool([account("a@x", "otk_a")])
        with pool.lock:
            pool.state["otk_a"]["cool_until"] = time.time() + 1000
        pool.report("otk_a", 429)
        self.assertGreaterEqual(pool.state["otk_a"]["cool_until"], time.time() + 990)

    def test_credit_floor_prefers_richer_keys(self):
        pool = self.make_pool([
            account("poor@x", "otk_poor", 0.1),
            account("rich@x", "otk_rich", 1.0),
        ])
        picked = set()
        for _ in range(20):
            item = pool.pick()
            picked.add(item["api_key"])
            pool.release(item["api_key"])
        self.assertEqual(picked, {"otk_rich"})

    def test_credit_floor_relaxes_for_last_key(self):
        pool = self.make_pool([account("poor@x", "otk_poor", 0.1)])
        self.assertEqual(pool.pick()["api_key"], "otk_poor")

    def test_round_robin_cycles(self):
        pool = self.make_pool(
            [account(f"u{i}@x", f"otk_{i}") for i in range(3)],
            selection_strategy="round_robin")
        keys = []
        for _ in range(4):
            item = pool.pick()
            keys.append(item["api_key"])
            pool.release(item["api_key"])
        self.assertEqual(keys, ["otk_0", "otk_1", "otk_2", "otk_0"])

    def test_sticky_key_extraction(self):
        self.assertEqual(Pool.sticky_key({}, {"X-Conversation-Id": "abc"}), "h:abc")
        self.assertEqual(Pool.sticky_key({"metadata": {"conversation_id": "m1"}}, {}), "c:m1")
        self.assertEqual(Pool.sticky_key({"conversation_id": "top"}, {}), "c:top")
        self.assertEqual(Pool.sticky_key({"metadata": {"user_id": "u1"}}, {}), "u:u1")
        body = {"messages": [{"role": "user", "content": "hi"}]}
        first = Pool.sticky_key(body, {})
        self.assertTrue(first.startswith("d:"))
        self.assertEqual(first, Pool.sticky_key(body, {}))
        other = Pool.sticky_key({"messages": [{"role": "user", "content": "bye"}]}, {})
        self.assertNotEqual(first, other)
        self.assertIsNone(Pool.sticky_key({}, {}))

    def test_sticky_pick_reuses_key(self):
        pool = self.make_pool([account(f"u{i}@x", f"otk_{i}") for i in range(3)])
        first = pool.pick("c:abc")["api_key"]
        pool.release(first)
        for _ in range(5):
            item = pool.pick("c:abc")
            self.assertEqual(item["api_key"], first)
            pool.release(first)

    def test_sticky_ttl_expiry(self):
        pool = self.make_pool([account("a@x", "otk_a")], sticky_ttl=-1)
        picked = pool.pick("c:x")
        pool.release(picked["api_key"])
        self.assertIsNone(pool.bind_get("c:x"))

    def test_rate_limit_per_key(self):
        pool = self.make_pool([account("a@x", "otk_a")], max_rpm_per_key=1)
        picked = pool.pick()
        pool.release(picked["api_key"])
        self.assertIsNone(pool.pick())

    def test_stats_shape(self):
        pool = self.make_pool([account("a@x", "otk_a"), account("b@x", "otk_b")])
        stats = pool.stats()
        self.assertEqual(stats["pool"]["total"], 2)
        self.assertEqual(len(stats["rows"]), 2)
        self.assertEqual(len(stats["series"]), 60)
        self.assertIn("strategy", stats["pool"])

    def test_add_accounts_creates_missing_file(self):
        cfg = dict(DEFAULTS)
        cfg.update({
            "accounts_path": os.path.join(self.tmp.name, "nested", "accounts.jsonl"),
            "state_path": os.path.join(self.tmp.name, "state.json"),
        })
        pool = Pool(cfg)
        result = pool.add_accounts([{"api_key": "otk_x", "email": "x@example.com"}])
        self.assertEqual(result["added"], 1)
        self.assertEqual(result["total"], 1)
        self.assertTrue(os.path.exists(cfg["accounts_path"]))
        self.assertEqual(pool.by_key["otk_x"]["email"], "x@example.com")

    def test_add_accounts_handles_missing_trailing_newline(self):
        pool = self.make_pool([])
        with open(pool.cfg["accounts_path"], "w", encoding="utf-8") as fh:
            fh.write(json.dumps(account("a@x", "otk_a")))  # no trailing newline
        result = pool.add_accounts([{"api_key": "otk_b"}])
        self.assertEqual(result["added"], 1)
        with open(pool.cfg["accounts_path"], encoding="utf-8") as fh:
            lines = [line for line in fh.read().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0])["api_key"], "otk_a")
        self.assertEqual(json.loads(lines[1])["api_key"], "otk_b")

    def test_add_accounts_skips_duplicates_in_batch(self):
        pool = self.make_pool([account("a@x", "otk_a")])
        result = pool.add_accounts([
            {"api_key": "otk_a"},
            {"api_key": "otk_b"},
            {"api_key": "otk_b"},
        ])
        self.assertEqual(result["added"], 1)
        self.assertEqual(result["skipped"], 2)
        self.assertEqual(result["total"], 2)

    def test_state_roundtrip_and_strategy_override(self):
        pool = self.make_pool([account("a@x", "otk_a")])
        pool.report("otk_a", 200)
        pool.set_strategy("round_robin")
        pool.save_state()

        cfg2 = dict(pool.cfg)
        restored = Pool(cfg2)
        restored.load_state()
        self.assertEqual(restored.state["otk_a"]["reqs"], 1)
        self.assertEqual(cfg2["selection_strategy"], "round_robin")
        self.assertEqual(restored.strategy_override, "round_robin")


if __name__ == "__main__":
    unittest.main()
