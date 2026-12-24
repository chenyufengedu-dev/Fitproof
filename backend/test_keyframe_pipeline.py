import os
import time
import unittest
from unittest.mock import patch


class KeyframePipelineTests(unittest.TestCase):
    def test_keyframe_budget_grows_with_duration_and_has_hard_cap(self):
        from backend import main

        self.assertEqual(main.keyframe_budget(30), 8)
        self.assertEqual(main.keyframe_budget(90), 10)
        self.assertEqual(main.keyframe_budget(180), 14)
        self.assertEqual(main.keyframe_budget(300), 15)

    def test_build_media_timeline_interleaves_speech_and_screen_by_time(self):
        from backend import main

        timeline = main.build_media_timeline(
            [{"start": 3, "text": "第一句"}, {"start": 10, "text": "第二句"}],
            [{"time": 5, "screen_text": "画面文字"}],
        )

        self.assertEqual(
            timeline.splitlines(),
            ["[0:03] 口播：第一句", "[0:05] 画面：画面文字", "[0:10] 口播：第二句"],
        )

    def test_build_media_timeline_handles_empty_input(self):
        from backend import main

        self.assertEqual(main.build_media_timeline([], [{"time": 5, "screen_text": "画面"}]), "[0:05] 画面：画面")
        self.assertEqual(main.build_media_timeline([{ "start": 3, "text": "口播"}], []), "[0:03] 口播：口播")

    def test_video_to_claim_prompt_uses_interleaved_media_timeline(self):
        from backend import main

        prompt = main.video_to_claim_prompt("话题", {
            "clean_text": "整体转写",
            "segments": [{"start": 3, "text": "第一句"}, {"start": 10, "text": "第二句"}],
            "keyframes": [{"time": 5, "screen_text": "画面文字"}],
        })

        self.assertLess(prompt.index("[0:03] 口播：第一句"), prompt.index("[0:05] 画面：画面文字"))
        self.assertLess(prompt.index("[0:05] 画面：画面文字"), prompt.index("[0:10] 口播：第二句"))
        self.assertIn("画面是音频未必读出的补充", prompt)

    def test_pick_keyframe_times_uniformly_covers_full_duration_without_llm(self):
        from backend import main

        segments = [
            {"start": 0.3, "text": "开场"},
            {"start": 11.8, "text": "展示图表"},
            {"start": 14.2, "text": "结尾"},
        ]

        with patch.object(main, "llm_chat") as llm:
            picks = main.pick_keyframe_times(segments, duration=300)

        llm.assert_not_called()
        times = [p["time"] for p in picks]
        self.assertEqual(len(times), 15)
        self.assertGreater(times[-1], 280)
        self.assertTrue(all(0 < t < 300 for t in times))

    def test_extract_keyframes_dedupes_caps_and_discards_none_descriptions(self):
        from backend import main

        grabbed = {
            0: "frame-a.jpg",
            5: "frame-b-same.jpg",
            10: "frame-c.jpg",
            15: "frame-d.jpg",
        }
        hashes = {
            "frame-a.jpg": 0b00000000,
            "frame-b-same.jpg": 0b00000001,
            "frame-c.jpg": 0b11110000,
            "frame-d.jpg": 0b00110011,
        }
        descriptions = {
            "frame-a.jpg": "无",
            "frame-c.jpg": "画面展示一张血糖趋势图，餐后曲线升高。",
            "frame-d.jpg": "表格列出孕期运动频率和注意事项。",
        }

        with patch.object(main, "pick_keyframe_times", return_value=[
                {"time": 0}, {"time": 5}, {"time": 10}, {"time": 15},
            ]), \
                patch.object(main, "grab_frame", side_effect=lambda _url, t: grabbed[t]), \
                patch.object(main, "image_phash", side_effect=lambda path: hashes[path]), \
                patch.object(main, "describe_frame", side_effect=lambda path: descriptions.get(path, "无")), \
                patch.object(main, "remove_file_quietly"):
            frames = main.extract_keyframes("https://example.test/video.mp4", [], max_frames=3, phash_threshold=2)

        self.assertEqual(frames, [
            {"time": 10, "screen_text": "画面展示一张血糖趋势图，餐后曲线升高。"},
            {"time": 15, "screen_text": "表格列出孕期运动频率和注意事项。"},
        ])

    def test_extract_one_video_routes_keyframes_after_asr(self):
        from backend import main

        events = []
        detail = {
            "source": "tikhub",
            "title": "测试视频",
            "author": "作者",
            "audio_url": "https://example.test/audio.mp3",
            "video_path": "local-video.mp4",
            "cleanup_paths": [],
        }

        def transcribe_with_trace(_path, audio_url=None):
            events.append("asr")
            return "这是一段足够长的原始文本，用来模拟正常的口播内容", [{"start": 10.0, "text": "这是一段足够长的原始文本，用来模拟正常的口播内容"}]

        def route_with_trace(_media, clean_text, keyframes=None):
            events.append(("route", clean_text, bool(keyframes)))
            if keyframes:
                return {
                    "scope": "explicit_claim", "decision": "continue",
                    "need_visual": False, "reason": "画面已确认", "quotes": ["这是一段足够长的原始文本，用来模拟正常的口播内容"],
                }
            return {
                "scope": "pending_visual", "decision": "inspect_visual",
                "need_visual": True, "reason": "需查看图表", "quotes": ["这是一段足够长的原始文本，用来模拟正常的口播内容"],
            }

        def sampling_with_trace(_video_url, _segments):
            events.append("sample_keyframes")
            return [{"time": 10, "path": "frame.jpg"}]

        with patch.dict(os.environ, {"ASR_PROVIDER": "dashscope"}, clear=False), \
                patch.object(main, "resolve_url", return_value="https://www.douyin.com/video/123456"), \
                patch.object(main, "fetch_media", return_value=detail), \
                patch.object(main, "route_video_metadata", return_value=None), \
                patch.object(main, "transcribe", side_effect=transcribe_with_trace), \
                patch.object(main, "sample_keyframes", side_effect=sampling_with_trace), \
                patch.object(main, "route_video_content", side_effect=route_with_trace), \
                patch.object(main, "_describe_frames_parallel", return_value=[{"time": 10, "screen_text": "图表"}]):
            video = main.extract_one_video(1, "https://v.douyin.com/test/")

        self.assertEqual(events, [
            "asr",
            ("route", "这是一段足够长的原始文本，用来模拟正常的口播内容", False),
            "sample_keyframes",
            ("route", "这是一段足够长的原始文本，用来模拟正常的口播内容", True),
        ])
        self.assertEqual(video["clean_text"], "这是一段足够长的原始文本，用来模拟正常的口播内容")
        self.assertEqual(video["keyframes"], [{"time": 10, "screen_text": "图表"}])
        self.assertEqual(video["content_route"]["scope"], "explicit_claim")

    def test_extract_one_video_stops_from_metadata_before_asr(self):
        from backend import main

        media = {
            "source": "tikhub",
            "title": "Vibe Coding 个人网站",
            "author": "作者",
            "audio_url": "https://example.test/audio.mp3",
            "cleanup_paths": [],
        }
        stopped = {
            "scope": "unrelated",
            "decision": "stop",
            "need_visual": False,
            "reason": "网站开发教程",
            "quotes": ["Vibe Coding 个人网站"],
        }

        with patch.object(main, "route_video_metadata", return_value=stopped), \
                patch.object(main, "transcribe") as transcribe, \
                patch.object(main, "route_video_content") as deep_route, \
                patch.object(main, "sample_keyframes") as sample:
            result = main.extract_one_video(1, "", media)

        transcribe.assert_not_called()
        deep_route.assert_not_called()
        sample.assert_not_called()
        self.assertEqual(result["content_route"], stopped)

    def test_extract_one_video_downloads_video_url_before_keyframes(self):
        from backend import main

        detail = {
            "source": "tikhub",
            "title": "测试视频",
            "author": "作者",
            "audio_url": "https://example.test/audio.mp3",
            "video_url": "https://example.test/video.mp4",
            "duration": 20.0,
            "cleanup_paths": [],
        }

        with patch.dict(os.environ, {"ASR_PROVIDER": "dashscope"}, clear=False), \
                patch.object(main, "resolve_url", return_value="https://www.douyin.com/video/123456"), \
                patch.object(main, "fetch_media", return_value=detail), \
                patch.object(main, "route_video_metadata", return_value=None), \
                patch.object(main, "transcribe", return_value=("这是一段足够长的原始文本，用来模拟正常的口播内容", [
                    {"start": 1.0, "text": "这是一段足够长的原始文本，用来模拟正常的口播内容"}
                ])), \
                patch.object(main, "download_video", return_value="local-video.mp4") as download_video, \
                patch.object(main, "sample_keyframes", return_value=[{"time": 5, "path": "frame.jpg"}]) as keyframes, \
                patch.object(main, "route_video_content", side_effect=[
                    {"scope": "pending_visual", "decision": "inspect_visual", "need_visual": True, "reason": "表格线索", "quotes": ["这是一段足够长的原始文本，用来模拟正常的口播内容"]},
                    {"scope": "explicit_claim", "decision": "continue", "need_visual": False, "reason": "画面已确认", "quotes": ["这是一段足够长的原始文本，用来模拟正常的口播内容"]},
                ]), \
                patch.object(main, "_describe_frames_parallel", return_value=[{"time": 5, "screen_text": "表格"}]), \
                patch.object(main, "remove_file_quietly") as remove_file:
            video = main.extract_one_video(1, "https://v.douyin.com/test/")

        download_video.assert_called_once_with("https://example.test/video.mp4")
        keyframes.assert_called_once_with("local-video.mp4", [{"start": 20.0}])
        self.assertIn("local-video.mp4", [call.args[0] for call in remove_file.call_args_list])
        self.assertEqual(video["keyframes"], [{"time": 5, "screen_text": "表格"}])

    def test_extract_one_video_skips_visual_line_when_video_download_fails(self):
        from backend import main

        detail = {
            "source": "tikhub",
            "title": "测试视频",
            "author": "作者",
            "audio_url": "https://example.test/audio.mp3",
            "video_url": "https://example.test/video.mp4",
            "duration": 20.0,
            "cleanup_paths": [],
        }

        with patch.dict(os.environ, {"ASR_PROVIDER": "dashscope"}, clear=False), \
                patch.object(main, "resolve_url", return_value="https://www.douyin.com/video/123456"), \
                patch.object(main, "fetch_media", return_value=detail), \
                patch.object(main, "route_video_metadata", return_value=None), \
                patch.object(main, "transcribe", return_value=("这是一段足够长的原始文本，用来模拟正常的口播内容", [
                    {"start": 1.0, "text": "这是一段足够长的原始文本，用来模拟正常的口播内容"}
                ])), \
                patch.object(main, "download_video", side_effect=RuntimeError("CDN拒绝")), \
                patch.object(main, "route_video_content", return_value={
                    "scope": "pending_visual", "decision": "inspect_visual", "need_visual": True,
                    "reason": "需查看画面", "quotes": ["这是一段足够长的原始文本，用来模拟正常的口播内容"],
                }), \
                patch.object(main, "sample_keyframes") as keyframes:
            with self.assertRaises(main.ContentRoutingError):
                main.extract_one_video(1, "https://v.douyin.com/test/")

        keyframes.assert_not_called()

    def test_extract_one_video_stops_before_visual_work(self):
        from backend import main

        detail = {
            "source": "tikhub", "title": "普通生活", "author": "作者",
            "audio_url": "https://example.test/audio.mp3", "video_path": "local-video.mp4",
            "cleanup_paths": [],
        }
        with patch.dict(os.environ, {"ASR_PROVIDER": "dashscope"}, clear=False), \
                patch.object(main, "resolve_url", return_value="https://www.douyin.com/video/123456"), \
                patch.object(main, "fetch_media", return_value=detail), \
                patch.object(main, "route_video_metadata", return_value=None), \
                patch.object(main, "transcribe", return_value=("今天出去散步，路上看到很多花，回家之后吃饭休息", [])), \
                patch.object(main, "route_video_content", return_value={
                    "scope": "health_context_only", "decision": "stop", "need_visual": False,
                    "reason": "只有生活记录", "quotes": ["今天出去散步，路上看到很多花，回家之后吃饭休息"],
                }), \
                patch.object(main, "sample_keyframes") as sample, \
                patch.object(main, "_describe_frames_parallel") as describe:
            video = main.extract_one_video(1, "https://v.douyin.com/test/")

        sample.assert_not_called()
        describe.assert_not_called()
        self.assertEqual(video["content_route"]["decision"], "stop")


if __name__ == "__main__":
    unittest.main()
