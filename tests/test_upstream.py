import unittest

from otari_gateway.upstream import ProxyRotator


class ProxyRotatorTest(unittest.TestCase):
    def test_empty_list_returns_direct(self):
        rotator = ProxyRotator([])
        self.assertIsNone(rotator.pick())
        self.assertEqual(rotator.total, 0)

    def test_round_robin(self):
        rotator = ProxyRotator(["http://a:1", "http://b:2"])
        self.assertEqual(rotator.pick(), "http://a:1")
        self.assertEqual(rotator.pick(), "http://b:2")
        self.assertEqual(rotator.pick(), "http://a:1")

    def test_cooldown_after_failures(self):
        rotator = ProxyRotator(["http://a:1"], fail_threshold=2, cooldown=300)
        rotator.report("http://a:1", False)
        self.assertEqual(rotator.cooling(), 0)
        rotator.report("http://a:1", False)
        self.assertEqual(rotator.cooling(), 1)
        self.assertIsNone(rotator.pick())
        # Simulate the cooldown expiring.
        rotator.state["http://a:1"]["cool_until"] = 0
        self.assertEqual(rotator.pick(), "http://a:1")

    def test_success_resets_failure_streak(self):
        rotator = ProxyRotator(["http://a:1"], fail_threshold=2)
        rotator.report("http://a:1", False)
        rotator.report("http://a:1", True)
        rotator.report("http://a:1", False)
        self.assertEqual(rotator.cooling(), 0)


if __name__ == "__main__":
    unittest.main()
