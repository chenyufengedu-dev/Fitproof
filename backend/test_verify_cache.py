import time
import unittest
from unittest.mock import patch

try:
    from backend import main
    from backend.ttl_cache import TTLCache
except ImportError:  # 从 backend/ 目录直接跑
    import main
    from ttl_cache import TTLCache


class TTLCacheTests(unittest.TestCase):
    def test_returns_copies_so_callers_cannot_mutate_cache(self):
        cache = TTLCache(max_items=2, ttl_seconds=60)
        cache.set("k", {"a": [1]})
        first = cache.get("k")
        first["a"].append(2)
        self.assertEqual(cache.get("k"), {"a": [1]})

    def test_evicts_least_recently_used(self):
        cache = TTLCache(max_items=2, ttl_seconds=60)
        cache.set("a", 1)
        cache.set("b", 2)
        cache.get("a")
        cache.set("c", 3)
        self.assertIsNone(cache.get("b"))
        self.assertEqual(cache.get("a"), 1)

    def test_expires(self):
        cache = TTLCache(max_items=2, ttl_seconds=0.01)
        cache.set("a", 1)
        time.sleep(0.03)
        self.assertIsNone(cache.get("a"))

    def test_disabled_when_ttl_zero(self):
        cache = TTLCache(max_items=2, ttl_seconds=0)
        cache.set("a", 1)
        self.assertIsNone(cache.get("a"))


class VerifyCacheTests(unittest.TestCase):
    def setUp(self):
        main.VERIFY_CACHE.clear()
        main.CLAIM_ORIGIN_CACHE.clear()

    def test_same_claim_is_verified_by_model_only_once(self):
        fake = {"verdict": "较公认", "risk_level": "低", "strength": "中", "correction": "x", "trace": [
            {"step": "evidence_summary", "label": "检索到 1 篇相关文献", "sources": ["WHO《指南》"]},
        ]}
        with patch.object(main, "_verify_single_claim_uncached", return_value=fake) as uncached:
            events = []
            first = main.verify_single_claim("每天喝水 8 杯", topic="饮水", video_refs=[{"id": 1, "time": "0:05"}])
            second = main.verify_single_claim("每天喝水8杯。", topic="饮水", video_refs=[{"id": 1, "time": "0:09"}], on_event=events.append)
        self.assertEqual(uncached.call_count, 1)
        self.assertEqual(first["verdict"], second["verdict"])
        # 视频定位跟随本次请求，不沿用第一次的
        self.assertEqual(second["video_refs"], [{"id": 1, "time": "0:09"}])
        self.assertEqual(events[0]["step"], "verify_cache_hit")
        self.assertEqual(events[1]["step"], "evidence_summary")

    def test_different_topic_is_not_shared(self):
        fake = {"verdict": "较公认", "risk_level": "低", "trace": []}
        with patch.object(main, "_verify_single_claim_uncached", return_value=fake) as uncached:
            main.verify_single_claim("同一句", topic="A")
            main.verify_single_claim("同一句", topic="B")
        self.assertEqual(uncached.call_count, 2)

    def test_failed_verification_is_not_cached(self):
        with patch.object(main, "_verify_single_claim_uncached", side_effect=RuntimeError("boom")) as uncached:
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    main.verify_single_claim("会失败的说法")
        self.assertEqual(uncached.call_count, 2)

    def test_claim_origin_unsure_answer_is_cached_too(self):
        with patch.object(main, "_generate_claim_origin_uncached", return_value=None) as uncached:
            self.assertIsNone(main.generate_claim_origin("说法", "不可信", "更正"))
            self.assertIsNone(main.generate_claim_origin("说法", "不可信", "更正"))
        self.assertEqual(uncached.call_count, 1)


if __name__ == "__main__":
    unittest.main()
