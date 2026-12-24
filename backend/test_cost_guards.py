"""不该花的钱不花：取消后停手、同一句话不重复核验、无效链接不占次数。不调用真实模型。"""
import http.client
import json
import socket
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import main, rate_limit

VIDEO_LINK = "https://www.douyin.com/video/7300000000000000000"


class CancelTests(unittest.TestCase):
    def test_no_paid_call_after_user_disconnects(self):
        """起一个真服务，请求发出后直接断开，看后面的付费调用还会不会发生。"""
        first_step, finished = threading.Event(), threading.Event()
        calls = []

        def slow_analysis(index, link, media=None):
            try:
                main.stop_if_cancelled()
                calls.append("第一次付费调用")
                first_step.set()
                time.sleep(2.5)
                main.stop_if_cancelled()
                calls.append("取消之后的付费调用")
            finally:
                finished.set()

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, lifespan="off", log_level="critical"))
        thread = threading.Thread(target=server.run, daemon=True)
        with patch.object(main, "extract_one_video", slow_analysis), patch("builtins.print"):
            thread.start()
            while not server.started:
                time.sleep(0.02)
            conn = http.client.HTTPConnection("127.0.0.1", port)
            conn.request("POST", "/api/analyze_single", json.dumps({"link": VIDEO_LINK}), {"Content-Type": "application/json"})
            self.assertTrue(first_step.wait(5))
            conn.close()
            self.assertTrue(finished.wait(6))
            server.should_exit = True
            thread.join(5)
        self.assertEqual(calls, ["第一次付费调用"])

    def test_cancel_reaches_model_calls_in_worker_threads(self):
        flag = threading.Event()
        flag.set()
        token = main._cancel_flag.set(flag)
        try:
            with patch.object(main, "get_dashscope_vl_client") as vision, patch.object(main, "get_llm_client") as llm:
                with self.assertRaises(main.RequestCancelled):
                    main._describe_frames_parallel([{"time": 1, "path": "a.jpg"}, {"time": 2, "path": "b.jpg"}])
                with self.assertRaises(main.RequestCancelled):
                    main.llm_chat("x")
            vision.assert_not_called()
            llm.return_value.chat.completions.create.assert_not_called()
        finally:
            main._cancel_flag.reset(token)


class RepeatAnalysisTests(unittest.TestCase):
    """同一条视频重复分析不重复付费；不完整的结果不能被记住。"""

    def setUp(self):
        main.ANALYSIS_CACHE.clear()
        self.addCleanup(main.ANALYSIS_CACHE.clear)
        app = FastAPI()  # 只要接口，不要限流
        app.include_router(main.app.router)
        self.client = TestClient(app)

    def post(self, links, video=None, result=None):
        video = video or {"visual_missing": False}
        result = result or {"status": "accepted", "claims": [{"claim": "喝绿茶能减肥"}]}
        short = {"https://v.douyin.com/abc123/": VIDEO_LINK + "/?from=share"}
        with patch.object(main, "resolve_url", side_effect=lambda link: short.get(link, link)), \
                patch.object(main, "extract_one_video", side_effect=lambda *a: time.sleep(0.05) or dict(video)) as extract, \
                patch.object(main, "finish_single_analysis", side_effect=lambda *a: dict(result)), patch("builtins.print"):
            with ThreadPoolExecutor(len(links)) as pool:
                replies = list(pool.map(lambda link: self.client.post("/api/analyze_single", json={"link": link}), links))
        return replies, extract.call_count

    def test_same_video_is_analyzed_once_whatever_the_link_looks_like(self):
        replies, count = self.post([VIDEO_LINK, "看看这个 https://v.douyin.com/abc123/ 复制打开抖音", VIDEO_LINK])
        self.assertEqual([r.status_code for r in replies], [200] * 3)
        self.assertEqual(count, 1)
        self.assertEqual(replies[0].json(), replies[1].json())

    def test_different_videos_do_not_share_results(self):
        _, count = self.post([VIDEO_LINK, VIDEO_LINK[:-1] + "1"])
        self.assertEqual(count, 2)

    def test_rejected_or_incomplete_results_can_be_retried(self):
        for video, result in (({"visual_missing": True}, None), (None, {"status": "rejected"})):
            with self.subTest(video=video, result=result):
                self.assertEqual(self.post([VIDEO_LINK] * 2, video, result)[1], 2)


class SameClaimTests(unittest.TestCase):
    def setUp(self):
        main.VERIFY_CACHE.clear()
        main.CLAIM_ORIGIN_CACHE.clear()

    def test_simultaneous_requests_share_one_verification(self):
        def slow(*args):
            time.sleep(0.2)
            return {"verdict": "可信", "risk_level": "低", "trace": []}

        with patch.object(main, "_verify_single_claim_uncached", side_effect=slow) as uncached:
            with ThreadPoolExecutor(4) as pool:
                results = list(pool.map(lambda _: main.verify_single_claim("同一句说法"), range(4)))
        self.assertEqual(uncached.call_count, 1)
        self.assertEqual({r["verdict"] for r in results}, {"可信"})
        self.assertEqual(main._running, {})

    def test_waiting_request_takes_over_when_the_first_fails(self):
        def flaky(*args):
            time.sleep(0.1)
            if uncached.call_count == 1:
                raise RuntimeError("boom")
            return {"verdict": "可信", "risk_level": "低", "trace": []}

        with patch.object(main, "_verify_single_claim_uncached", side_effect=flaky) as uncached:
            with ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(main.verify_single_claim, "同一句说法") for _ in range(2)]
                outcomes = [f.exception() or f.result()["verdict"] for f in futures]
        self.assertEqual(uncached.call_count, 2)
        self.assertIn("可信", outcomes)

    def test_origin_failure_is_not_remembered_as_unsure(self):
        good = '{"type":"overgeneralized","explanation":"把个别人的经验当成了普遍规律"}'
        with patch.object(main, "llm_chat", side_effect=[RuntimeError("断网"), good]), patch("builtins.print"):
            self.assertIsNone(main.generate_claim_origin("说法", "不可信", "更正"))
            self.assertIsNotNone(main.generate_claim_origin("说法", "不可信", "更正"))


class RateLimitRefundTests(unittest.TestCase):
    def test_invalid_link_does_not_use_up_attempts(self):
        with patch.dict("os.environ", {"RATE_LIMIT_ENABLED": "1"}):
            app = FastAPI()
            app.add_middleware(rate_limit.RateLimitMiddleware)
            app.include_router(main.app.router)
            client = TestClient(app)
            for _ in range(10):
                self.assertEqual(client.post("/api/analyze_single", json={"link": "你好"}).status_code, 400)
            with patch.object(main, "extract_one_video", side_effect=RuntimeError("x")), patch("builtins.print"), \
                    patch.object(main.traceback, "print_exc"):
                codes = [client.post("/api/analyze_single", json={"link": VIDEO_LINK}).status_code for _ in range(7)]
        self.assertEqual(codes, [502] * 6 + [429])


if __name__ == "__main__":
    unittest.main()
