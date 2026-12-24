import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import main
from backend.rate_limit import RateLimiter, Rule


class ImageProxyHostTests(unittest.TestCase):
    def test_allows_cdn_subdomains(self):
        self.assertTrue(main.is_allowed_image_host("p3-pc-sign.douyinpic.com"))
        self.assertTrue(main.is_allowed_image_host("p26.byteimg.com"))

    def test_rejects_lookalike_hosts(self):
        self.assertFalse(main.is_allowed_image_host("douyin.evil.com"))
        self.assertFalse(main.is_allowed_image_host("evildouyinpic.com"))
        self.assertFalse(main.is_allowed_image_host("127.0.0.1"))


class RateLimiterTests(unittest.TestCase):
    def rule(self, **kw):
        base = dict(name="t", paths=("/x",), per_ip=2, window_seconds=60, daily_total=0, message="slow down")
        base.update(kw)
        return Rule(**base)

    def test_per_ip_window(self):
        limiter = RateLimiter([self.rule()])
        rule = limiter.rules[0]
        self.assertTrue(limiter.check(rule, "a", now=0)[0])
        self.assertTrue(limiter.check(rule, "a", now=1)[0])
        self.assertFalse(limiter.check(rule, "a", now=2)[0])
        self.assertTrue(limiter.check(rule, "b", now=2)[0], "其他 IP 不受影响")
        self.assertTrue(limiter.check(rule, "a", now=61)[0], "窗口过去后恢复")

    def test_daily_total_caps_everyone(self):
        limiter = RateLimiter([self.rule(per_ip=0, daily_total=2)])
        rule = limiter.rules[0]
        self.assertTrue(limiter.check(rule, "a")[0])
        self.assertTrue(limiter.check(rule, "b")[0])
        self.assertFalse(limiter.check(rule, "c")[0])

    def test_only_post_to_listed_paths(self):
        limiter = RateLimiter([self.rule()])
        self.assertIsNone(limiter.rule_for("GET", "/x"))
        self.assertIsNone(limiter.rule_for("POST", "/y"))
        self.assertIsNotNone(limiter.rule_for("POST", "/x"))


class ContribReviewAuthTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def test_review_disabled_without_admin_token(self):
        with patch.dict(os.environ, {"CONTRIB_ADMIN_TOKEN": ""}):
            self.assertEqual(self.client.get("/api/contrib/review-page").status_code, 404)
            r = self.client.post("/api/contrib/abc/review", json={"action": "approve"})
            self.assertEqual(r.status_code, 404)

    def test_review_requires_matching_token(self):
        with patch.dict(os.environ, {"CONTRIB_ADMIN_TOKEN": "s3cret"}):
            self.assertEqual(self.client.get("/api/contrib/review-page?token=nope").status_code, 403)
            r = self.client.post("/api/contrib/abc/review", json={"action": "approve"}, headers={"X-Admin-Token": "nope"})
            self.assertEqual(r.status_code, 403)


if __name__ == "__main__":
    unittest.main()
