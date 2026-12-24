"""核验可信度与稳定性：每条都对应一个真实出现过的问题。所有模型调用都是假的。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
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


if __name__ == "__main__":
    unittest.main()
