"""拆条脚本：模型失败不能被当成「这份文献没有结论」。不联网、不调用真实模型。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.modules.setdefault("fitz", MagicMock())  # 拆条才需要 pymupdf，后端运行环境里没有

from backend import ingest_evidence as ingest  # noqa: E402


class FakePdf:
    def __init__(self, pages):
        self.pages = pages
        self.page_count = len(pages)

    def __getitem__(self, index):
        return SimpleNamespace(get_text=lambda: self.pages[index])


def entry(claim):
    return json.dumps({"entries": [{"claim": claim, "topics": []}]}, ensure_ascii=False)


class IngestTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.dir / "a.pdf").touch()
        pages = [f"第{i}页" + "正文" * 30 for i in range(4)]
        for target in (
            patch.object(ingest, "ENTRIES_DIR", str(self.dir)), patch.object(ingest, "FULLTEXT_DIR", str(self.dir)),
            patch.object(ingest, "CACHE_DIR", str(self.dir)), patch.object(ingest.time, "sleep"),
            patch.object(ingest.fitz, "open", return_value=FakePdf(pages)), patch("builtins.print"),
        ):
            self.enterContext(target)

    def run_with(self, replies):
        with patch.object(ingest, "llm", side_effect=replies) as llm:
            ingest.ingest_one(str(self.dir / "a.pdf"), "机构", "文献", window=2)
        return json.loads((self.dir / "文献.json").read_text(encoding="utf-8")), llm.call_count

    def test_failed_window_is_remembered_and_only_it_is_retried(self):
        broken = RuntimeError("模型没有给出完整结果（length）")
        first, _ = self.run_with([broken, broken, broken, entry("后两页的结论")])
        self.assertFalse(first["complete"])
        self.assertEqual(first["failed_windows"], [0])
        second, calls = self.run_with([entry("前两页的结论")])
        self.assertEqual(calls, 1)
        self.assertTrue(second["complete"])
        self.assertNotIn("failed_windows", second)
        self.assertEqual({item["claim"] for item in second["entries"]}, {"前两页的结论", "后两页的结论"})

    def test_document_without_conclusions_is_complete(self):
        result, calls = self.run_with(['{"entries": []}'] * 2)
        self.assertEqual((result["complete"], result["count"], calls), (True, 0, 2))

    def test_empty_or_truncated_answer_is_an_error(self):
        for content, reason in (("", "length"), ("", "stop"), ('{"entries": [', "length")):
            reply = SimpleNamespace(choices=[SimpleNamespace(finish_reason=reason, message=SimpleNamespace(content=content))])
            with patch.object(ingest, "client") as client:
                client.return_value.chat.completions.create.return_value = reply
                with self.assertRaises(RuntimeError):
                    ingest.llm("x", "m")


if __name__ == "__main__":
    unittest.main()
