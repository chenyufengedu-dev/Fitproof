import os
import unittest
from unittest.mock import MagicMock, patch


class MediaFetcherTests(unittest.TestCase):
    def test_one_dropped_connection_does_not_fail_the_analysis(self):
        from backend import main

        reply = MagicMock()
        reply.json.return_value = {"data": {"aweme_detail": {"desc": "标题", "duration": 60000}}}
        with patch.object(main.requests, "get", side_effect=[main.requests.exceptions.SSLError("断开"), reply]) as get, \
                patch.object(main.time, "sleep"), patch("builtins.print"):
            self.assertEqual(main.fetch_video_detail("123")["title"], "标题")
        self.assertEqual(get.call_count, 2)

    def test_slow_reply_is_not_requested_again(self):
        """已经连上、只是等超时的请求可能计过费，不能重发。"""
        from backend import main

        with patch.object(main.requests, "get", side_effect=main.requests.exceptions.ReadTimeout()) as get, \
                patch("builtins.print"), self.assertRaises(main.requests.exceptions.ReadTimeout):
            main.fetch_video_detail("123")
        self.assertEqual(get.call_count, 1)

    def test_fetch_video_detail_preserves_duration_and_publish_date(self):
        from backend import main

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"data": {"aweme_detail": {
                    "item_title": "测试标题",
                    "desc": "这是一段用于快速内容路由的完整视频描述",
                    "author": {"nickname": "测试作者", "avatar_thumb": {"url_list": ["https://example.test/avatar.jpg"]}},
                    "music": {"play_url": {"uri": "https://example.test/audio.mp3"}},
                    "video": {"play_addr": {"url_list": ["https://example.test/video.mp4"]}},
                    "duration": 76000,
                    "create_time": 1689638400,
                }}}

        with patch.object(main.requests, "get", return_value=Response()):
            detail = main.fetch_video_detail("123")

        self.assertEqual(detail["duration"], 76.0)
        self.assertEqual(detail["published_at"], "2023-07-18")
        self.assertEqual(detail["author_avatar_url"], "https://example.test/avatar.jpg")
        self.assertEqual(detail["description"], "这是一段用于快速内容路由的完整视频描述")

    def test_resolve_url_extracts_link_from_share_text_before_redirect(self):
        from backend import main

        class Response:
            url = "https://www.douyin.com/video/123456"

        share_text = "复制此链接，打开抖音搜索，看看这条健康科普 https://v.douyin.com/abcDeFg/ 乱码字符"
        with patch.object(main.requests, "get", return_value=Response()) as get:
            resolved = main.resolve_url(share_text)

        get.assert_called_once_with("https://v.douyin.com/abcDeFg/", allow_redirects=True, timeout=30)
        self.assertEqual(resolved, "https://www.douyin.com/video/123456")

    def test_fetch_media_uses_tikhub_first(self):
        from backend import main

        expected = {
            "source": "tikhub",
            "title": "标题",
            "author": "作者",
            "audio_url": "https://example.test/audio.mp3",
            "video_url": "https://example.test/video.mp4",
            "duration": 12.0,
            "cleanup_paths": [],
        }

        with patch.object(main, "fetch_media_tikhub", return_value=expected) as tikhub:
            media = main.fetch_media("https://www.douyin.com/video/123456")

        tikhub.assert_called_once_with("https://www.douyin.com/video/123456")
        self.assertEqual(media, expected)

    def test_fetch_media_falls_back_to_upload_when_tikhub_fails(self):
        from backend import main

        fallback = {
            "source": "upload",
            "title": "上传视频",
            "author": "本地文件",
            "audio_path": "uploaded-audio.mp3",
            "video_path": "uploaded-video.mp4",
            "duration": 20.0,
            "cleanup_paths": ["uploaded-audio.mp3", "uploaded-video.mp4"],
        }

        with patch.object(main, "fetch_media_tikhub", side_effect=RuntimeError("TikHub失败")), \
                patch.object(main, "fetch_media_upload_placeholder", return_value=fallback) as upload:
            media = main.fetch_media("https://www.douyin.com/video/123456")

        upload.assert_called_once_with("https://www.douyin.com/video/123456")
        self.assertEqual(media["source"], "upload")
        self.assertEqual(media["audio_path"], "uploaded-audio.mp3")

    def test_extract_one_video_prefers_local_media_paths_and_cleans_them(self):
        from backend import main

        media = {
            "source": "upload",
            "title": "测试视频",
            "author": "作者",
            "audio_path": "local-audio.mp3",
            "video_path": "local-video.mp4",
            "duration": 20.0,
            "cleanup_paths": ["local-audio.mp3", "local-video.mp4"],
        }

        with patch.dict(os.environ, {"ASR_PROVIDER": "dashscope"}, clear=False), \
                patch.object(main, "resolve_url", return_value="https://www.douyin.com/video/123456"), \
                patch.object(main, "fetch_media", return_value=media), \
                patch.object(main, "route_video_metadata", return_value=None), \
                patch.object(main, "transcribe", return_value=("这是一段足够长的原始文本，用来模拟正常的口播内容", [
                    {"start": 1.0, "text": "这是一段足够长的原始文本，用来模拟正常的口播内容"}
                ])) as transcribe, \
                patch.object(main, "sample_keyframes", return_value=[{"time": 5, "path": "frame.jpg"}]) as keyframes, \
                patch.object(main, "route_video_content", side_effect=[
                    {"scope": "pending_visual", "decision": "inspect_visual", "need_visual": True, "reason": "表格线索", "quotes": ["这是一段足够长的原始文本，用来模拟正常的口播内容"]},
                    {"scope": "explicit_claim", "decision": "continue", "need_visual": False, "reason": "画面已确认", "quotes": ["这是一段足够长的原始文本，用来模拟正常的口播内容"]},
                ]), \
                patch.object(main, "_describe_frames_parallel", return_value=[{"time": 5, "screen_text": "表格"}]), \
                patch.object(main, "remove_file_quietly") as remove_file:
            video = main.extract_one_video(1, "https://v.douyin.com/test/")

        transcribe.assert_called_once_with("local-audio.mp3")
        keyframes.assert_called_once_with("local-video.mp4", [{"start": 20.0}])
        self.assertEqual([call.args[0] for call in remove_file.call_args_list], [
            "frame.jpg",
            "local-audio.mp3",
            "local-video.mp4",
        ])
        self.assertEqual(video["clean_text"], "这是一段足够长的原始文本，用来模拟正常的口播内容")
        self.assertEqual(video["keyframes"], [{"time": 5, "screen_text": "表格"}])

    def test_ytdlp_fetcher_has_been_removed(self):
        from backend import main

        self.assertFalse(hasattr(main, "fetch_media_ytdlp"))
        self.assertFalse(hasattr(main, "_download_with_ytdlp"))


if __name__ == "__main__":
    unittest.main()
