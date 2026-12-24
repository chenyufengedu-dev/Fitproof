"""核验可信度与稳定性：每条都对应一个真实出现过的问题。所有模型调用都是假的。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import evidence_store, main  # noqa: E402
from backend.content_router import ContentRoutingError, normalize_content_route  # noqa: E402


def verify_json(**changes):
    data = {"verdict": "可信", "risk_level": "低", "confidence": "高", "strength": "高", "correction": "说明", "cited_evidence_ids": []}
    return json.dumps({**data, **changes}, ensure_ascii=False)


class FakeEmbedder:
    def encode(self, texts):
        return np.ones((len(texts), 2), dtype=np.float32)


class RelevanceTests(unittest.TestCase):
    def test_only_relevant_candidates_survive(self):
        hits = [{"id": "A", "claim": "减盐可降血压"}, {"id": "B", "claim": "泡脚对血压的影响"}]
        with patch.object(main, "llm_chat", return_value='{"relevant":[2]}'):
            self.assertEqual([h["id"] for h in main.filter_relevant_evidence("泡脚降血压", hits)], ["B"])
        with patch.object(main, "llm_chat", return_value='{"relevant":[]}'):
            self.assertEqual(main.filter_relevant_evidence("锦鲤", hits), [])

    def test_judge_failure_keeps_candidates(self):
        hits = [{"id": "A", "claim": "x"}]
        for bad in ("不是 JSON", '{"other":1}', '{"relevant":null}'):
            with patch.object(main, "llm_chat", return_value=bad):
                self.assertEqual(main.filter_relevant_evidence("x", hits), hits)
        with patch.object(main, "llm_chat", side_effect=RuntimeError("down")):
            self.assertEqual(main.filter_relevant_evidence("x", hits), hits)

    def test_topic_never_narrows_the_search(self):
        with patch.object(main.evidence_store, "search", return_value=[]) as search, \
                patch.object(main.evidence_store, "search_fulltext", return_value=[]) as fulltext:
            main.search_evidence_for_claim("维生素C能预防感冒", topic="健康说法核验")
        self.assertEqual(search.call_args.kwargs["topic"], "")
        self.assertEqual(fulltext.call_args.kwargs["topic"], "")


class VerifyDowngradeTests(unittest.TestCase):
    def verify(self, evidence, **changes):
        main.VERIFY_CACHE.clear()
        store = MagicMock()
        store._ensure_index.return_value = ([{}], None)
        with patch.object(main.evidence_store, "search", return_value=evidence), \
                patch.object(main.evidence_store, "get_store", return_value=store), \
                patch.object(main, "filter_relevant_evidence", side_effect=lambda claim, hits: hits), \
                patch.object(main, "llm_chat", return_value=verify_json(**changes)):
            return main.verify_single_claim("说法", include_claim_origin=False)

    def test_uncited_evidence_is_not_reported_as_a_library_hit(self):
        result = self.verify([{"id": "E-1", "claim": "c"}])
        self.assertEqual((result["evidence_status"], result["evidence_tier"], result["strength"]), ("not_found", "无", "低"))

    def test_popular_source_alone_caps_strength(self):
        evidence = [{"id": "E-1", "claim": "c", "source_level": "popular"}, {"id": "E-2", "claim": "c", "source_level": "authority"}]
        self.assertEqual(self.verify(evidence, cited_evidence_ids=["E-1"])["strength"], "低")
        self.assertEqual(self.verify(evidence, cited_evidence_ids=["E-1", "E-2"])["strength"], "高")

    def test_malformed_model_fields_are_an_error_not_a_result(self):
        for bad in ({"verdict": None}, {"strength": ["高"]}, {"correction": {"a": 1}}):
            with self.assertRaises(main.HTTPException):
                main.parse_verify_result(verify_json(**bad), [])
        self.assertEqual(main.parse_verify_result(verify_json(cited_evidence_ids=[{"id": "E-1"}]), [{"id": "E-1"}])["cited_evidence_ids"], [])


class EvidenceStoreTests(unittest.TestCase):
    def test_colliding_ids_are_separated_and_excluded_docs_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            def write(name, doc, org, entry_id):
                entry = {"id": entry_id, "claim": f"{doc}的结论", "strength": "指南推荐", "source_doc": doc, "org": org}
                Path(tmp, name).write_text(json.dumps({"doc": doc, "org": org, "entries": [entry]}, ensure_ascii=False), encoding="utf-8")

            write("a.json", "甲指南", "世界卫生组织 (WHO)", "E-same-001")
            write("b.json", "乙新闻", "中国新闻网", "E-same-001")
            write("c.json", "盘点一下：什么时候发烧需要“捂汗”？", "北京市中医管理局", "E-c-001")
            write("d.json", "丙指南", "世界卫生组织 (WHO)", "E-d-001")
            store = evidence_store.EvidenceStore(entries_dir=tmp, cache_path=Path(tmp, "v.npz"), embedder=FakeEmbedder())
            entries = {e["source_doc"]: e for e in store._load_entries()}
        self.assertEqual(set(entries), {"甲指南", "乙新闻", "丙指南"})
        self.assertEqual(len({e["id"] for e in entries.values()}), 3)
        self.assertEqual(entries["丙指南"]["id"], "E-d-001")
        self.assertEqual((entries["乙新闻"]["source_level"], entries["乙新闻"]["strength"]), ("popular", "科普资料"))
        self.assertEqual(entries["甲指南"]["strength"], "指南推荐")

    def test_every_source_level_rule_matches_a_real_document(self):
        levels = evidence_store.SourceLevels()
        docs = [json.loads(p.read_text(encoding="utf-8")) for p in evidence_store.DEFAULT_ENTRIES_DIR.glob("*.json")]
        titles = {d["doc"] for d in docs}
        self.assertLessEqual(levels.excluded | set(levels.docs), titles)
        for org, _level in levels.orgs:
            self.assertTrue(any(str(d.get("org", "")).startswith(org) for d in docs), org)

    def test_fulltext_page_survives_collapsed_whitespace(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = "".join(f"[page {n}]\n\n\n\n" + f"第{n}页内容 \n\n\n   " * 20 for n in range(1, 8))
            Path(tmp, "doc.txt").write_text(raw, encoding="utf-8")
            store = evidence_store.FulltextChunkStore(fulltext_dir=tmp, chunk_size=40, overlap=0, metadata_by_doc={})
            for chunk in store._load_chunks():
                first = chunk["claim"].split("页内容")[0]
                if first.startswith("第"):
                    self.assertEqual(first[1:], chunk["page"], chunk["claim"])


class RobustnessTests(unittest.TestCase):
    def test_video_ref_id_with_text_does_not_fail_the_video(self):
        refs = [{"id": "视频2", "time": "0:12"}, {"id": None, "time": "0:20"}]
        claims = main.normalize_claims({"claims": [{"claim": "a", "video_refs": refs}]})
        self.assertEqual([r["id"] for r in claims[0]["video_refs"]], [2, 1])

    def test_route_quote_tolerates_punctuation_but_not_invention(self):
        data = {"scope": "explicit_claim", "decision": "continue", "need_visual": False, "reason": "", "quotes": ["每天吃鸡蛋,很好"]}
        self.assertEqual(normalize_content_route(data, "每天吃鸡蛋，很好。")["decision"], "continue")
        with self.assertRaises(ContentRoutingError):
            normalize_content_route({**data, "quotes": ["鸡蛋能治百病"]}, "每天吃鸡蛋，很好。")

    def test_content_route_retries_one_bad_answer(self):
        good = '{"scope":"explicit_claim","decision":"continue","need_visual":false,"reason":"","quotes":[]}'
        with patch.object(main, "llm_chat", side_effect=["{}", good]):
            self.assertEqual(main.route_video_content({}, "x")["decision"], "continue")
        with patch.object(main, "llm_chat", return_value="{}"), self.assertRaises(main.ContentRoutingError):
            main.route_video_content({}, "x")

    def test_no_text_model_call_has_a_small_output_budget(self):
        """思考过程也占额度，给少了会返回空内容（实测 1024 时约一成失败）。画面理解用的不是推理模型，除外。"""
        import inspect
        import re
        source = inspect.getsource(main).replace(inspect.getsource(main.describe_frame), "")
        limits = [int(n) for n in re.findall(r"max_tokens(?:: int)?\s*=\s*(\d+)", source)]
        self.assertTrue(limits)
        self.assertGreaterEqual(min(limits), 8192)

    def test_truncated_transcript_cleanup_keeps_the_original(self):
        raw = "每天吃鸡蛋对身体很好。" * 50
        with patch.object(main, "llm_chat", return_value=raw[:100]):
            self.assertEqual(main.clean_transcript(raw), raw)
        with patch.object(main, "llm_chat", return_value=raw[:-20]):
            self.assertEqual(main.clean_transcript(raw), raw[:-20])

    def test_auth_error_is_not_retried(self):
        error = type("AuthError", (Exception,), {"status_code": 401})
        client = MagicMock()
        client.chat.completions.create.side_effect = error("bad key")
        with patch.object(main, "get_llm_client", return_value=client), self.assertRaises(RuntimeError):
            main.llm_chat("x")
        self.assertEqual(client.chat.completions.create.call_count, 1)

    def test_overlong_input_is_rejected_before_any_model_call(self):
        from fastapi.testclient import TestClient
        client = TestClient(main.app)
        with patch.object(main, "llm_chat") as llm, patch.object(main, "get_llm_client") as raw:
            for path, body in (
                ("/api/verify_claim", {"claim": "长" * 501}),
                ("/api/verify_claim/stream", {"claim": "长" * 501}),
                ("/api/followup_single", {"question": "长" * 501}),
                ("/api/followup_single_stream", {"question": "长" * 501}),
            ):
                response = client.post(path, json=body)
                self.assertEqual(response.status_code, 400, path)
                self.assertIn("500 字以内", response.json()["detail"])
        llm.assert_not_called()
        raw.assert_not_called()


def douyin_detail(music, video_ms=31034):
    return {"data": {"aweme_detail": {
        "item_title": "标题", "author": {"nickname": "作者", "uid": "1"}, "music": music,
        "video": {"duration": video_ms, "play_addr": {"url_list": ["https://v.test/video.mp4"]}},
    }}}


class VideoSoundTests(unittest.TestCase):
    """抖音的 music 字段可能是原声，也可能是配乐。转写错了，说法就全是编的。"""

    def fetch(self, music):
        with patch.object(main.requests, "get") as get:
            get.return_value.json.return_value = douyin_detail(music)
            return main.fetch_video_detail("1")

    def test_background_song_is_never_transcribed_as_the_voice(self):
        song = {"play_url": {"uri": "https://m.test/song.mp3"}, "duration": 93, "is_original_sound": False}
        others_voice = {"play_url": {"uri": "https://m.test/other.mp3"}, "duration": 31, "is_original_sound": True, "owner_id": "2"}
        longer = {"play_url": {"uri": "https://m.test/long.mp3"}, "duration": 93, "is_original_sound": True, "owner_id": "1"}
        for music in (song, others_voice, longer, None, {}):
            detail = self.fetch(music)
            self.assertEqual(detail["audio_url"], "https://v.test/video.mp4", music)
            self.assertTrue(detail["audio_is_video"] and detail["background_music"], music)

    def test_original_sound_uses_the_smaller_audio_file(self):
        detail = self.fetch({"play_url": {"uri": "https://m.test/voice.mp3"}, "duration": 31, "is_original_sound": True, "owner_id": "1"})
        self.assertEqual(detail["audio_url"], "https://m.test/voice.mp3")
        self.assertFalse(detail["audio_is_video"] or detail["background_music"])


class CloudTranscriptionTests(unittest.TestCase):
    def setUp(self):
        self.api = MagicMock()
        for target in (patch.object(main.time, "sleep"), patch.object(main, "_raise_for_dashscope_response")):
            target.start()
            self.addCleanup(target.stop)

    def run_task(self, url="https://m.test/a.mp3"):
        return main._transcribe_dashscope_recorded(self.api, [url], "key")

    def test_network_drop_while_waiting_keeps_the_paid_task(self):
        self.api.wait.side_effect = [main.requests.exceptions.SSLError("断了"), main.requests.Timeout("慢"), "done"]
        with patch.object(main, "_dashscope_transcription_payload", return_value={}), \
                patch.object(main, "_extract_dashscope_text_and_segments", return_value=("你好", [])):
            self.assertEqual(self.run_task(), ("你好", []))
        self.assertEqual(self.api.async_call.call_count, 1)
        self.assertEqual(self.api.wait.call_count, 3)

    def test_video_without_speech_is_not_an_error(self):
        output = {"results": [{"subtask_status": "FAILED", "code": "SUCCESS_WITH_NO_VALID_FRAGMENT", "message": "x"}]}
        self.api.wait.return_value = SimpleNamespace(output=output)
        self.assertEqual(self.run_task(), ("", []))

    def test_real_subtask_failure_reports_its_code(self):
        output = {"results": [{"subtask_status": "FAILED", "code": "FILE_DOWNLOAD_FAILED", "message": "x"}]}
        self.api.wait.return_value = SimpleNamespace(output=output)
        with self.assertRaisesRegex(RuntimeError, "FILE_DOWNLOAD_FAILED"):
            self.run_task()

    def test_local_file_is_uploaded_before_transcription(self):
        with tempfile.NamedTemporaryFile(suffix=".mp3") as audio, \
                patch.dict("os.environ", {"DASHSCOPE_API_KEY": "key"}), \
                patch.object(main, "_upload_audio_to_dashscope", return_value="oss://tmp/a.mp3"), \
                patch.object(main, "_transcribe_dashscope_recorded", return_value=("你好", [])) as recorded:
            self.assertEqual(main.transcribe_dashscope(audio.name), ("你好", []))
            self.assertEqual(recorded.call_args.args[1], ["oss://tmp/a.mp3"])
            # 没装 Whisper 时要报真正的原因
            recorded.side_effect = RuntimeError("余额不足")
            with patch.object(main, "transcribe_local", side_effect=ImportError("No module named 'whisper'")), \
                    self.assertRaisesRegex(RuntimeError, "余额不足"):
                main.transcribe_dashscope(audio.name)

    def test_uploaded_file_asks_the_cloud_to_resolve_it(self):
        with patch.object(main, "_dashscope_transcription_payload", return_value={}), \
                patch.object(main, "_extract_dashscope_text_and_segments", return_value=("你好", [])):
            self.run_task("oss://tmp/a.mp3")
        self.assertEqual(self.api.async_call.call_args.kwargs["headers"], {"X-DashScope-OssResourceResolve": "enable"})


class CaptionOnlyVideoTests(unittest.TestCase):
    route = {"scope": "explicit_claim", "decision": "continue", "need_visual": False, "reason": "r", "quotes": ["q"]}

    def extract(self, speech, **media):
        detail = {"title": "五黑饮", "author": "作者", "audio_url": "https://v.test/a", "video_url": "https://v.test/v.mp4",
                  "cover_url": "https://v.test/c.jpg", "duration": 31.0, **media}
        with patch.dict("os.environ", {"ASR_PROVIDER": "dashscope"}), \
                patch.object(main, "route_video_metadata", return_value=None), \
                patch.object(main, "transcribe", return_value=(speech, [])), \
                patch.object(main, "download_video", return_value="v.mp4"), \
                patch.object(main, "remove_file_quietly"), \
                patch.object(main, "sample_keyframes", return_value=[{"time": 6, "path": "f.jpg"}]) as sample, \
                patch.object(main, "_describe_frames_parallel", return_value=[{"time": 6, "screen_text": "黑米富含花青素"}]), \
                patch.object(main, "route_video_content", return_value=self.route) as route:
            return main.extract_one_video(1, "https://v.douyin.com/x/", media=detail), sample, route

    def test_captions_are_read_when_the_sound_says_nothing(self):
        for speech, media in (("", {}), ("Thank.", {}), ("这是一段足够长的歌词内容，听起来像有人在说话一样", {"background_music": True})):
            video, sample, route = self.extract(speech, **media)
            self.assertEqual([frame["screen_text"] for frame in video["keyframes"]], ["黑米富含花青素"], speech)
            self.assertTrue(sample.call_args.kwargs["dense"])
            self.assertTrue(route.call_args.args[2])

    def test_talking_video_does_not_pay_for_reading_frames(self):
        video, sample, _ = self.extract("这是一段足够长的正常口播内容，讲的是高血压怎么吃药")
        sample.assert_not_called()
        self.assertEqual(video["keyframes"][0]["image"], "https://v.test/c.jpg")

    def test_sound_is_taken_from_the_video_when_the_cloud_cannot_reach_it(self):
        heard = []

        def transcribe(path, audio_url=None):
            heard.append(path or audio_url)
            if audio_url:
                raise RuntimeError("云端打不开这个地址")
            return "这是一段足够长的正常口播内容，讲的是高血压怎么吃药", []

        detail = {"title": "t", "author": "a", "audio_url": "https://v.test/v.mp4", "audio_is_video": True,
                  "cover_url": "https://v.test/c.jpg", "duration": 31.0}
        with patch.dict("os.environ", {"ASR_PROVIDER": "dashscope"}), \
                patch.object(main, "route_video_metadata", return_value=None), \
                patch.object(main, "transcribe", side_effect=transcribe), \
                patch.object(main, "download_video", return_value="v.mp4"), \
                patch.object(main, "extract_audio_from_video", return_value="voice.mp3"), \
                patch.object(main, "download_mp3") as download_mp3, \
                patch.object(main, "remove_file_quietly") as remove, \
                patch.object(main, "route_video_content", return_value=self.route):
            main.extract_one_video(1, "https://v.douyin.com/x/", media=detail)
        self.assertEqual(heard, ["https://v.test/v.mp4", "voice.mp3"])
        download_mp3.assert_not_called()
        self.assertEqual({call.args[0] for call in remove.call_args_list}, {"v.mp4", "voice.mp3"})

    def test_dense_sampling_stays_within_the_cap(self):
        self.assertEqual(main.dense_keyframe_budget(31), 12)
        self.assertLessEqual(main.dense_keyframe_budget(3600), main.KEYFRAME_HARD_CAP)
        self.assertGreaterEqual(main.dense_keyframe_budget(None), 1)

    def test_captions_alone_are_enough_but_nothing_at_all_is_not(self):
        video = {"content_route": self.route, "clean_text": "", "keyframes": [{"time": 6, "screen_text": "黑米富含花青素"}]}
        with patch.object(main, "extract_claims_from_video", return_value={"claims": []}):
            self.assertEqual(main.finish_single_analysis(video, "t")["status"], "accepted")
            with self.assertRaises(main.HTTPException):
                main.finish_single_analysis({**video, "keyframes": [{"time": 0, "screen_text": ""}]}, "t")

    def test_time_points_beyond_the_video_are_dropped(self):
        claim = {"claim": "黑米富含花青素", "signal": "较公认", "why": "w",
                 "video_refs": [{"id": 1, "time": "0:06"}, {"id": 1, "time": "1:31"}]}
        refs = main.normalize_claims({"claims": [claim]}, 31.0)[0]["video_refs"]
        self.assertEqual([ref["time"] for ref in refs], ["0:06"])


if __name__ == "__main__":
    unittest.main()
