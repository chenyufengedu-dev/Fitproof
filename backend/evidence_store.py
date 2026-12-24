"""Local semantic search over FitProof evidence entries.

This module is intentionally independent from main.py so it can be tested and
validated before being wired into the analysis pipeline.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any

import numpy as np


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ENTRIES_DIR = BASE_DIR / "evidence" / "entries"
# 全文有版权，放在单独的私有仓库（克隆到 evidence/private/）；没有它时只查结论库，不补查原文
DEFAULT_FULLTEXT_DIR = BASE_DIR / "evidence" / "private" / "fulltext"
DEFAULT_SOURCE_LEVELS_PATH = BASE_DIR / "evidence" / "source_levels.json"
DEFAULT_CACHE_PATH = BASE_DIR / "evidence" / "cache" / "evidence_vectors.npz"
DEFAULT_CHUNK_CACHE_PATH = BASE_DIR / "evidence" / "cache" / "fulltext_chunk_vectors.npz"
DEFAULT_MODEL_NAME = "BAAI/bge-small-zh-v1.5"
DEFAULT_THRESHOLD = 0.45
DEFAULT_CHUNK_SIZE = 400
DEFAULT_CHUNK_OVERLAP = 80

# ---- 关键词通道（与向量检索混合） ----
# 纯向量检索对「叶酸」「蛋黄」「降压药」这类具体名词不够敏感：语义相近但说的不是同一样东西的条目
# 可能排在前面，真正提到这个词的条目却因为整体句意差一点被阈值挡掉。
# 做法：向量分数仍是主依据；再按「查询里的二字词在条目中出现的比例」（按稀有度加权）算关键词分，
#   1) 排序用 向量分 + KEYWORD_WEIGHT × 关键词分（权重很小，只在向量分几乎打平时起作用；
#      实测 0.15 会把「血压正常就停药」的最相关条目挤下去，0.04 不会）；
#   2) 向量分略低于阈值（差距 ≤ KEYWORD_RESCUE_MARGIN）但关键词高度重合（≥ KEYWORD_RESCUE_MIN）的条目也收进来。
# 原本能检索到的条目一条都不会丢，只会多收、重排。EVIDENCE_HYBRID=0 可退回纯向量。
HYBRID_ENABLED = os.getenv("EVIDENCE_HYBRID", "1") not in ("0", "false", "False")
KEYWORD_WEIGHT = float(os.getenv("KEYWORD_WEIGHT", "0.04"))
KEYWORD_RESCUE_MARGIN = float(os.getenv("KEYWORD_RESCUE_MARGIN", "0.06"))
KEYWORD_RESCUE_MIN = float(os.getenv("KEYWORD_RESCUE_MIN", "0.6"))
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9\-]+|\d+(?:\.\d+)?")

_default_store: "EvidenceStore | None" = None
_default_chunk_store: "FulltextChunkStore | None" = None


def keyword_terms(text: str) -> set[str]:
    """中文按相邻二字切分（「叶酸」「补充」），英文/数字按整词。不需要分词词典。"""
    text = str(text or "")
    terms: set[str] = set()
    for run in _CJK_RUN.findall(text):
        if len(run) == 1:
            terms.add(run)
        terms.update(run[i:i + 2] for i in range(len(run) - 1))
    terms.update(word.lower() for word in _ASCII_WORD.findall(text))
    return terms


class SourceLevels:
    """文献来源分级：官方指南（authority）/ 期刊研究（research）/ 科普资料（popular）/ 停用。

    条目里的 strength 是抽取时模型给的，新闻和科普也会被标成「指南推荐」。
    来源是什么由 evidence/source_levels.json 说了算，不由模型说了算。
    """

    def __init__(self, path: str | Path = DEFAULT_SOURCE_LEVELS_PATH):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        self.labels: dict[str, str] = data.get("labels", {})
        self.excluded = set(data.get("excluded", []))
        self.docs = {doc: level for level, docs in data.get("docs", {}).items() for doc in docs}
        self.orgs = [(org, level) for level, orgs in data.get("orgs", {}).items() for org in orgs]

    def level_of(self, source_doc: str, org: str) -> str:
        if source_doc in self.docs:
            return self.docs[source_doc]
        return next((level for prefix, level in self.orgs if str(org or "").startswith(prefix)), "authority")


class KeywordIndex:
    def __init__(self, texts: list[str]):
        self.doc_terms = [keyword_terms(text) for text in texts]
        df: dict[str, int] = {}
        for terms in self.doc_terms:
            for term in terms:
                df[term] = df.get(term, 0) + 1
        n = max(len(texts), 1)
        # 越常见的词权重越低（「每天」「可以」几乎不起作用，「叶酸」「痛风」权重大）
        self.idf = {term: math.log((n + 1) / (count + 0.5)) for term, count in df.items()}

    def coverage(self, query: str, indices: list[int]) -> np.ndarray:
        """查询中（按稀有度加权的）词有多大比例出现在各条目里，0~1。"""
        # 库里从没出现过的词（多是跨词边界切出来的，如「天叶」）谁也匹配不上，只会拉低分母，不计入
        terms = {term for term in keyword_terms(query) if term in self.idf}
        if not terms:
            return np.zeros(len(indices), dtype=np.float32)
        weights = {term: self.idf[term] for term in terms}
        total = sum(weights.values()) or 1.0
        return np.asarray(
            [sum(w for term, w in weights.items() if term in self.doc_terms[i]) / total for i in indices],
            dtype=np.float32,
        )


def hybrid_rank(
    candidate_indices: list[int],
    vector_scores: np.ndarray,
    keyword_scores: np.ndarray | None,
    threshold: float,
) -> list[tuple[int, float, float]]:
    """返回 [(条目下标, 向量分, 排序分)]，已过滤并按排序分降序。"""
    ranked: list[tuple[int, float, float]] = []
    for pos, idx in enumerate(candidate_indices):
        vec = float(vector_scores[pos])
        kw = float(keyword_scores[pos]) if keyword_scores is not None else 0.0
        admitted = vec >= threshold or (
            keyword_scores is not None and kw >= KEYWORD_RESCUE_MIN and vec >= threshold - KEYWORD_RESCUE_MARGIN
        )
        if admitted:
            ranked.append((idx, vec, vec + KEYWORD_WEIGHT * kw))
    ranked.sort(key=lambda item: item[2], reverse=True)
    return ranked


class SentenceTransformerEmbedder:
    def __init__(self, model_name: str = DEFAULT_MODEL_NAME):
        from sentence_transformers import SentenceTransformer

        self.model = SentenceTransformer(model_name)

    def encode(self, texts: list[str]) -> np.ndarray:
        return np.asarray(
            self.model.encode(texts, normalize_embeddings=True, show_progress_bar=False),
            dtype=np.float32,
        )


class EvidenceStore:
    def __init__(
        self,
        entries_dir: str | Path = DEFAULT_ENTRIES_DIR,
        cache_path: str | Path = DEFAULT_CACHE_PATH,
        embedder: Any | None = None,
        threshold: float = DEFAULT_THRESHOLD,
        model_name: str = DEFAULT_MODEL_NAME,
    ):
        self.entries_dir = Path(entries_dir)
        self.cache_path = Path(cache_path)
        self.threshold = threshold
        self.model_name = model_name
        self._embedder = embedder
        self._entries: list[dict[str, Any]] | None = None
        self._vectors: np.ndarray | None = None

    @property
    def embedder(self):
        if self._embedder is None:
            self._embedder = SentenceTransformerEmbedder(self.model_name)
        return self._embedder

    def search(self, query: str, topic: str = "", top_k: int = 5) -> list[dict[str, Any]]:
        query = query.strip()
        if not query or top_k <= 0:
            return []

        entries, vectors = self._ensure_index()
        candidate_indices = self._candidate_indices(entries, topic.strip())
        if not candidate_indices:
            return []

        query_vector = self._normalize(self._encode([query]))[0]
        candidate_vectors = vectors[candidate_indices]
        scores = candidate_vectors @ query_vector
        keyword_scores = self._keyword_index(entries).coverage(query, candidate_indices) if HYBRID_ENABLED else None

        results: list[dict[str, Any]] = []
        for idx, score, _rank_score in hybrid_rank(candidate_indices, scores, keyword_scores, self.threshold):
            item = dict(entries[idx])
            item["score"] = round(float(score), 4)
            item.setdefault("source_doc", "")
            item.setdefault("url", "")
            results.append(item)
            if len(results) >= top_k:
                break
        return results

    def _keyword_index(self, entries: list[dict[str, Any]]) -> KeywordIndex:
        index = getattr(self, "_kw_index", None)
        if index is None or len(index.doc_terms) != len(entries):
            # 只用结论和章节：文献名/机构名会让「中国」「指南」之类的词到处命中
            index = KeywordIndex([f"{e.get('claim', '')} {e.get('section', '')}" for e in entries])
            self._kw_index = index
        return index

    def _ensure_index(self) -> tuple[list[dict[str, Any]], np.ndarray]:
        if self._entries is not None and self._vectors is not None:
            return self._entries, self._vectors

        entries = self._load_entries()
        fingerprint = self._fingerprint(entries)
        vectors = self._load_cached_vectors(fingerprint, len(entries))
        if vectors is None:
            texts = [self._entry_text(e) for e in entries]
            vectors = self._normalize(self._encode(texts))
            self._save_cached_vectors(vectors, fingerprint)

        self._entries = entries
        self._vectors = vectors
        return entries, vectors

    def _load_entries(self) -> list[dict[str, Any]]:
        if not self.entries_dir.exists():
            raise FileNotFoundError(f"证据条目目录不存在: {self.entries_dir}")

        levels = SourceLevels()
        loaded: list[tuple[str, dict[str, Any]]] = []
        for path in sorted(self.entries_dir.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            for raw_entry in data.get("entries", []):
                if not (raw_entry.get("id") and raw_entry.get("claim")):
                    continue
                entry = dict(raw_entry)
                source_doc = entry.get("source_doc") or data.get("doc", "")
                if source_doc in levels.excluded:
                    continue
                level = levels.level_of(source_doc, entry.get("org") or data.get("org", ""))
                entry["source_level"] = level
                if level in levels.labels:
                    entry["strength"] = levels.labels[level]
                loaded.append((path.stem, entry))

        # 不同文献抽取时可能生成同一个 id；引用靠 id 对应出处，重复就会标错文献。
        # 只给冲突的 id 加后缀（由文件名算出，增删其他文献不会改变它）。
        files_by_id: dict[str, set[str]] = {}
        for stem, entry in loaded:
            files_by_id.setdefault(entry["id"], set()).add(stem)
        entries: list[dict[str, Any]] = []
        for stem, entry in loaded:
            if len(files_by_id[entry["id"]]) > 1:
                entry["id"] = f"{entry['id']}-{hashlib.sha1(stem.encode('utf-8')).hexdigest()[:6]}"
            entries.append(entry)

        if not entries:
            raise ValueError(f"未找到可检索的证据条目: {self.entries_dir}")
        return entries

    def _load_cached_vectors(self, fingerprint: str, expected_count: int) -> np.ndarray | None:
        if not self.cache_path.exists():
            return None
        try:
            data = np.load(self.cache_path, allow_pickle=False)
            if str(data["fingerprint"]) != fingerprint:
                return None
            vectors = np.asarray(data["vectors"], dtype=np.float32)
            if vectors.shape[0] != expected_count:
                return None
            return vectors
        except Exception:
            return None

    def _save_cached_vectors(self, vectors: np.ndarray, fingerprint: str) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(self.cache_path, vectors=vectors, fingerprint=fingerprint)

    def _encode(self, texts: list[str]) -> np.ndarray:
        raw = self.embedder.encode(texts)
        return np.asarray(raw, dtype=np.float32)

    @staticmethod
    def _normalize(vectors: np.ndarray) -> np.ndarray:
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return vectors / norms

    @staticmethod
    def _candidate_indices(entries: list[dict[str, Any]], topic: str) -> list[int]:
        if not topic:
            return list(range(len(entries)))
        topic_lower = topic.lower()
        indices = []
        for i, entry in enumerate(entries):
            topics = [str(t).lower() for t in entry.get("topics", [])]
            if any(topic_lower == t or topic_lower in t or t in topic_lower for t in topics):
                indices.append(i)
        return indices

    @staticmethod
    def _entry_text(entry: dict[str, Any]) -> str:
        topics = " ".join(str(t) for t in entry.get("topics", []))
        return " ".join(
            str(part)
            for part in [
                entry.get("claim", ""),
                entry.get("section", ""),
                topics,
                entry.get("source_doc", ""),
                entry.get("org", ""),
            ]
            if part
        )

    @staticmethod
    def _fingerprint(entries: list[dict[str, Any]]) -> str:
        payload = json.dumps(
            [
                {
                    "id": e.get("id", ""),
                    "claim": e.get("claim", ""),
                    "topics": e.get("topics", []),
                    "source_doc": e.get("source_doc", ""),
                    "url": e.get("url", ""),
                }
                for e in entries
            ],
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


PAGE_MARK = re.compile(r"\[page\s+([^\]]+)\]", flags=re.IGNORECASE)


def split_text_chunks(text: str, chunk_size: int = DEFAULT_CHUNK_SIZE, overlap: int = DEFAULT_CHUNK_OVERLAP) -> list[tuple[str, int]]:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return []
    chunk_size = max(1, int(chunk_size))
    overlap = max(0, min(int(overlap), chunk_size - 1))
    step = chunk_size - overlap
    chunks: list[tuple[str, int]] = []
    start = 0
    while start < len(cleaned):
        chunk = cleaned[start:start + chunk_size].strip()
        if chunk:
            chunks.append((chunk, start))
        if start + chunk_size >= len(cleaned):
            break
        start += step
    return chunks


def _slugify_doc(name: str) -> str:
    return re.sub(r"[^\w]+", "-", name).strip("-").lower() or "doc"


def _load_metadata_from_entries(entries_dir: Path = DEFAULT_ENTRIES_DIR) -> dict[str, dict[str, Any]]:
    metadata: dict[str, dict[str, Any]] = {}
    if not entries_dir.exists():
        return metadata
    for path in sorted(entries_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        doc_name = data.get("doc") or path.stem
        topics = sorted({
            str(topic)
            for entry in data.get("entries", [])
            for topic in (entry.get("topics") or [])
            if topic
        })
        item = {
            "source_doc": doc_name,
            "org": data.get("org", ""),
            "year": data.get("year", ""),
            "url": data.get("url", ""),
            "topics": topics,
        }
        metadata[path.stem] = item
        metadata[_slugify_doc(str(doc_name))] = item
    return metadata


class FulltextChunkStore:
    def __init__(
        self,
        fulltext_dir: str | Path = DEFAULT_FULLTEXT_DIR,
        cache_path: str | Path = DEFAULT_CHUNK_CACHE_PATH,
        embedder: Any | None = None,
        threshold: float = DEFAULT_THRESHOLD,
        model_name: str = DEFAULT_MODEL_NAME,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        overlap: int = DEFAULT_CHUNK_OVERLAP,
        metadata_by_doc: dict[str, dict[str, Any]] | None = None,
    ):
        self.fulltext_dir = Path(fulltext_dir)
        self.cache_path = Path(cache_path)
        self.threshold = threshold
        self.model_name = model_name
        self.chunk_size = chunk_size
        self.overlap = overlap
        self.metadata_by_doc = metadata_by_doc
        self._embedder = embedder
        self._chunks: list[dict[str, Any]] | None = None
        self._vectors: np.ndarray | None = None

    @property
    def embedder(self):
        if self._embedder is None:
            self._embedder = SentenceTransformerEmbedder(self.model_name)
        return self._embedder

    def search(self, query: str, topic: str = "", top_k: int = 5) -> list[dict[str, Any]]:
        query = query.strip()
        if not query or top_k <= 0:
            return []

        chunks, vectors = self._ensure_index()
        if not chunks:
            return []
        candidate_indices = EvidenceStore._candidate_indices(chunks, topic.strip())
        if not candidate_indices:
            return []

        query_vector = EvidenceStore._normalize(self._encode([query]))[0]
        candidate_vectors = vectors[candidate_indices]
        scores = candidate_vectors @ query_vector
        keyword_scores = self._keyword_index(chunks).coverage(query, candidate_indices) if HYBRID_ENABLED else None

        results: list[dict[str, Any]] = []
        for idx, score, _rank_score in hybrid_rank(candidate_indices, scores, keyword_scores, self.threshold):
            item = dict(chunks[idx])
            item["score"] = round(float(score), 4)
            results.append(item)
            if len(results) >= top_k:
                break
        return results

    def _keyword_index(self, chunks: list[dict[str, Any]]) -> KeywordIndex:
        index = getattr(self, "_kw_index", None)
        if index is None or len(index.doc_terms) != len(chunks):
            index = KeywordIndex([str(c.get("claim", "")) for c in chunks])
            self._kw_index = index
        return index

    def _ensure_index(self) -> tuple[list[dict[str, Any]], np.ndarray]:
        if self._chunks is not None and self._vectors is not None:
            return self._chunks, self._vectors

        chunks = self._load_chunks()
        if not chunks:
            self._chunks = []
            self._vectors = np.zeros((0, 1), dtype=np.float32)
            return self._chunks, self._vectors

        fingerprint = self._fingerprint(chunks)
        vectors = self._load_cached_vectors(fingerprint, len(chunks))
        if vectors is None:
            texts = [self._chunk_text(c) for c in chunks]
            vectors = EvidenceStore._normalize(self._encode(texts))
            self._save_cached_vectors(vectors, fingerprint)

        self._chunks = chunks
        self._vectors = vectors
        return chunks, vectors

    def _load_chunks(self) -> list[dict[str, Any]]:
        if not self.fulltext_dir.exists():
            return []

        metadata_by_doc = self.metadata_by_doc
        if metadata_by_doc is None:
            metadata_by_doc = _load_metadata_from_entries()

        levels = SourceLevels()
        chunks: list[dict[str, Any]] = []
        for path in sorted(self.fulltext_dir.glob("*.txt")):
            raw = path.read_text(encoding="utf-8", errors="ignore")
            # 切块的 start 是「压缩空白后」的位置，页码也必须在同一份文本里数，否则越往后偏得越多
            cleaned = re.sub(r"\s+", " ", raw).strip()
            page_marks = [(m.start(), m.group(1).strip()) for m in PAGE_MARK.finditer(cleaned)]
            stem = path.stem
            meta = dict(metadata_by_doc.get(stem) or metadata_by_doc.get(_slugify_doc(stem)) or {})
            source_doc = meta.get("source_doc") or stem
            if source_doc in levels.excluded:
                continue
            topics = meta.get("topics") or []
            level = levels.level_of(source_doc, meta.get("org", ""))
            for i, (text, start) in enumerate(split_text_chunks(raw, self.chunk_size, self.overlap), 1):
                chunks.append({
                    "id": f"F-{_slugify_doc(stem)}-{i:03d}",
                    "claim": text,
                    "section": "全文原文段落",
                    "strength": "原文段落",
                    "topics": topics,
                    "source_doc": source_doc,
                    "org": meta.get("org", ""),
                    "year": meta.get("year", ""),
                    "url": meta.get("url", ""),
                    "page": self._page_label(page_marks, start),
                    "source_level": level,
                    "source_file": path.name,
                    "evidence_tier": "全文",
                })
        return chunks

    def _load_cached_vectors(self, fingerprint: str, expected_count: int) -> np.ndarray | None:
        if not self.cache_path.exists():
            return None
        try:
            data = np.load(self.cache_path, allow_pickle=False)
            if str(data["fingerprint"]) != fingerprint:
                return None
            vectors = np.asarray(data["vectors"], dtype=np.float32)
            if vectors.shape[0] != expected_count:
                return None
            return vectors
        except Exception:
            return None

    def _save_cached_vectors(self, vectors: np.ndarray, fingerprint: str) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(self.cache_path, vectors=vectors, fingerprint=fingerprint)

    def _encode(self, texts: list[str]) -> np.ndarray:
        raw = self.embedder.encode(texts)
        return np.asarray(raw, dtype=np.float32)

    @staticmethod
    def _chunk_text(chunk: dict[str, Any]) -> str:
        topics = " ".join(str(t) for t in chunk.get("topics", []))
        return " ".join(
            str(part)
            for part in [
                chunk.get("claim", ""),
                topics,
                chunk.get("source_doc", ""),
                chunk.get("org", ""),
            ]
            if part
        )

    @staticmethod
    def _page_label(page_marks: list[tuple[int, str]], start: int) -> str:
        """start 处所在的页。块正好以页标记开头时，算新的一页。"""
        page = ""
        for position, label in page_marks:
            if position > start:
                break
            page = label
        return page

    @staticmethod
    def _fingerprint(chunks: list[dict[str, Any]]) -> str:
        payload = json.dumps(
            [
                {
                    "id": c.get("id", ""),
                    "claim": c.get("claim", ""),
                    "source_doc": c.get("source_doc", ""),
                    "url": c.get("url", ""),
                    "page": c.get("page", ""),
                }
                for c in chunks
            ],
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def get_store() -> EvidenceStore:
    global _default_store
    if _default_store is None:
        _default_store = EvidenceStore()
    return _default_store


def get_fulltext_store() -> FulltextChunkStore:
    global _default_chunk_store
    if _default_chunk_store is None:
        _default_chunk_store = FulltextChunkStore()
    return _default_chunk_store


def search(query: str, topic: str = "", top_k: int = 5) -> list[dict[str, Any]]:
    return get_store().search(query=query, topic=topic, top_k=top_k)


def search_fulltext(query: str, topic: str = "", top_k: int = 5) -> list[dict[str, Any]]:
    return get_fulltext_store().search(query=query, topic=topic, top_k=top_k)


def _print_results(query: str, topic: str = "") -> None:
    start = time.perf_counter()
    results = search(query, topic=topic)
    elapsed = (time.perf_counter() - start) * 1000
    print(f"\nQuery: {query}  topic={topic or '-'}  results={len(results)}  {elapsed:.1f}ms")
    for item in results:
        print(
            f"- {item['id']} score={item['score']} [{item.get('source_doc', '')}] "
            f"{item.get('claim', '')} ({item.get('url', '')})"
        )


if __name__ == "__main__":
    _print_results("孕妇能吃蛋黄吗")
    _print_results("空腹运动会掉肌肉吗", topic="身体活动")
    _print_results("今天天气怎么样")
