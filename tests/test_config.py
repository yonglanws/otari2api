import json
import os
import tempfile
import unittest

from otari_gateway.config import DEFAULTS, load_config, validate_config


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def path(self, name="gateway.json"):
        return os.path.join(self.tmp.name, name)

    def write(self, data, name="gateway.json"):
        path = self.path(name)
        with open(path, "w", encoding="utf-8") as fh:
            if isinstance(data, str):
                fh.write(data)
            else:
                json.dump(data, fh)
        return path

    def test_defaults_when_no_file(self):
        cfg = load_config(self.path("missing.json"), env={})
        self.assertEqual(cfg["port"], DEFAULTS["port"])
        self.assertEqual(cfg["selection_strategy"], "weighted")
        self.assertEqual(cfg["proxies"], [])

    def test_file_overrides_defaults(self):
        path = self.write({"port": 9999, "selection_strategy": "sequential"})
        cfg = load_config(path, env={})
        self.assertEqual(cfg["port"], 9999)
        self.assertEqual(cfg["selection_strategy"], "sequential")

    def test_env_overrides_file(self):
        path = self.write({"port": 9999, "api_key": "from-file"})
        cfg = load_config(path, env={"GW_PORT": "1234", "GW_KEY": "from-env"})
        self.assertEqual(cfg["port"], 1234)
        self.assertEqual(cfg["api_key"], "from-env")

    def test_invalid_json_falls_back_to_defaults(self):
        path = self.write("{not json")
        cfg = load_config(path, env={})
        self.assertEqual(cfg["port"], DEFAULTS["port"])

    def test_unknown_keys_ignored(self):
        path = self.write({"nonsense": True, "proxy_rotate_on_fail": True})
        cfg = load_config(path, env={})
        self.assertNotIn("nonsense", cfg)

    def test_type_coercion(self):
        path = self.write({"port": "8080", "prompt_cache_key": "false",
                           "credit_floor": "0.5",
                           "proxies": "http://a:1, http://b:2"})
        cfg = load_config(path, env={})
        self.assertEqual(cfg["port"], 8080)
        self.assertIs(cfg["prompt_cache_key"], False)
        self.assertEqual(cfg["credit_floor"], 0.5)
        self.assertEqual(cfg["proxies"], ["http://a:1", "http://b:2"])

    def test_validate_flags_bad_strategy(self):
        cfg = load_config(self.path("missing.json"), env={})
        cfg["selection_strategy"] = "bogus"
        report = validate_config(cfg)
        self.assertTrue(any("selection_strategy" in item for item in report["errors"]))

    def test_validate_requires_secrets(self):
        cfg = load_config(self.path("missing.json"), env={})
        report = validate_config(cfg)
        self.assertTrue(any("api_key" in item for item in report["errors"]))
        self.assertTrue(any("admin_password" in item for item in report["errors"]))

    def test_validate_warns_about_placeholder_secrets(self):
        cfg = load_config(self.path("missing.json"), env={})
        cfg["api_key"] = "q"
        cfg["admin_password"] = "change-me"
        report = validate_config(cfg)
        self.assertTrue(any("api_key" in item for item in report["warnings"]))
        self.assertTrue(any("admin_password" in item for item in report["warnings"]))


if __name__ == "__main__":
    unittest.main()
