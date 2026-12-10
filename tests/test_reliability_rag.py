# Файл: tests/test_reliability_rag.py
# Роль: RAG & Vector DB — офлайн-тесты КП3 (diversity cap, 2-step reviewer agent, reusable ChromaDB collection).
import json
import os
import sys
import unittest
from typing import cast
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import reliability_rag as rr  # noqa: E402
from state import AgentState, DocumentChunk, PaperMeta  # noqa: E402


def _make_chunk(aid: str, idx: int, score: float) -> DocumentChunk:
    return DocumentChunk(
        chunk_id=f"{aid}_p1_{idx}",
        arxiv_id=aid,
        paper_title=f"Paper {aid}",
        page_number=1,
        text=f"Chunk {idx} from {aid} with enough text for retrieval.",
        relevance_score=score,
    )


def _make_paper(aid: str = "2401.00001") -> PaperMeta:
    return PaperMeta(
        arxiv_id=aid,
        title="Test Empirical Paper",
        published_year=2024,
        venue=None,
        abstract="We evaluate method X on dataset Y against baselines.",
        pages_text={1: "Introduction and method details with github.com/org/repo and Limitations section. " * 4},
        paper_type="empirical",
        has_code_link=True,
        has_dataset=True,
        has_baseline_comparison=False,
        has_limitations=False,
        reliability_score=0.5,
        is_reliable=True,
    )


class TestDiversitySelection(unittest.TestCase):
    def test_caps_dominant_paper_and_improves_diversity(self):
        chunks = [
            *[_make_chunk("2401.00001", i, 0.99 - i * 0.01) for i in range(6)],
            *[_make_chunk("2401.00002", i, 0.80 - i * 0.01) for i in range(4)],
            *[_make_chunk("2401.00003", i, 0.70 - i * 0.01) for i in range(3)],
        ]
        selected = rr.select_diverse_chunks(chunks, top_k=8, max_per_paper=3)
        self.assertEqual(len(selected), 8)
        counts: dict[str, int] = {}
        for c in selected:
            counts[c.arxiv_id] = counts.get(c.arxiv_id, 0) + 1
        self.assertEqual(counts["2401.00001"], 3)
        self.assertEqual(counts["2401.00002"], 3)
        self.assertEqual(counts["2401.00003"], 2)
        self.assertEqual(len(counts), 3)

    def test_backfills_when_too_few_papers(self):
        chunks = [_make_chunk("2401.00001", i, 0.9 - i * 0.05) for i in range(6)]
        selected = rr.select_diverse_chunks(chunks, top_k=5, max_per_paper=3)
        self.assertEqual(len(selected), 5)
        self.assertEqual([c.chunk_id for c in selected], [f"2401.00001_p1_{i}" for i in range(5)])


class TestReviewerAgent(unittest.TestCase):
    def test_reviewer_clamps_delta_updates_verdict_and_reason(self):
        p = _make_paper()
        p.reliability_score = 0.55
        p.is_reliable = True

        fake_reply = json.dumps({
            "verdict": "weak",
            "score_delta": -0.9,  # должно зажаться до -0.45 (REVIEWER_DELTA_MIN)
            "reason": "No quantitative table or concrete baseline numbers found.",
        })
        with mock.patch.object(rr, "ask", return_value=(fake_reply, 120)):
            toks = rr.review_evidence_with_llm(p, object(), threshold=0.5)

        self.assertEqual(toks, 120)
        self.assertEqual(p.reliability_score, 0.1)  # 0.55 - 0.45
        self.assertFalse(p.is_reliable)
        self.assertIn("quantitative table", p.reliability_reason)

    def test_reviewer_fallback_on_bad_json_or_no_llm(self):
        p = _make_paper()
        p.reliability_score = 0.65
        p.is_reliable = True

        self.assertEqual(rr.review_evidence_with_llm(p, None), 0)
        self.assertEqual(p.reliability_score, 0.65)

        with mock.patch.object(rr, "ask", return_value=("not valid json", 40)):
            toks = rr.review_evidence_with_llm(p, object())
        self.assertEqual(toks, 40)
        self.assertEqual(p.reliability_score, 0.65)
        self.assertTrue(p.is_reliable)
        self.assertEqual(p.reliability_reason, "")

    def test_node_respects_use_reviewer_agent_false(self):
        p = _make_paper()
        p.paper_type = "empirical"  # шаг 1 классификации пропускается
        with mock.patch.object(rr, "get_llm", return_value=object()), \
             mock.patch.object(rr, "review_evidence_with_llm") as rev_mock, \
             mock.patch.object(rr, "build_index_and_retrieve", return_value=[]):
            res = rr.reliability_and_rag_node(cast(AgentState, {
                "user_query": "test",
                "search_queries": ["test"],
                "found_papers": [p],
                "use_reliability_filter": True,
                "use_reviewer_agent": False,
            }))
        rev_mock.assert_not_called()
        self.assertEqual(len(res["found_papers"]), 1)

    def test_second_search_iteration_preserves_reviewer_rejection(self):
        # Статья с 1-й итерации уже была отклонена агентом-ревьювером (0.55 - 0.20 = 0.35 < 0.5)
        p = _make_paper()
        p.paper_type = "empirical"
        p.reliability_score = 0.35
        p.is_reliable = False
        p.reliability_reason = "No quantitative baseline table."

        with mock.patch.object(rr, "get_llm", return_value=object()), \
             mock.patch.object(rr, "review_evidence_with_llm") as rev_mock, \
             mock.patch.object(rr, "build_index_and_retrieve", return_value=[]):
            res = rr.reliability_and_rag_node(cast(AgentState, {
                "user_query": "test",
                "search_queries": ["test"],
                "found_papers": [p],
                "use_reliability_filter": True,
                "use_reviewer_agent": True,
            }))
        rev_mock.assert_not_called()
        out_p = res["found_papers"][0]
        self.assertEqual(out_p.reliability_score, 0.35, "score_paper не должен затирать вердикт ревьювера на 2-м круге")
        self.assertFalse(out_p.is_reliable)
        self.assertEqual(res["reliable_papers"], [])

    def test_reviewer_rejects_bool_nan_and_exception_fallback(self):
        p = _make_paper()
        p.reliability_score = 0.65
        p.is_reliable = True
        for bad_reply in (
            json.dumps({"score_delta": True, "reason": "bad bool"}),
            json.dumps({"score_delta": "nan", "reason": "bad nan"}),
            json.dumps({"other_key": 0.1}),
        ):
            with mock.patch.object(rr, "ask", return_value=(bad_reply, 20)):
                rr.review_evidence_with_llm(p, object())
            self.assertEqual(p.reliability_score, 0.65)
            self.assertTrue(p.is_reliable)
        with mock.patch.object(rr, "ask", side_effect=RuntimeError("API 503")):
            toks = rr.review_evidence_with_llm(p, object())
        self.assertEqual(toks, 0)
        self.assertEqual(p.reliability_score, 0.65)

    def test_mode_b_disables_diversity_cap(self):
        p = _make_paper()
        with mock.patch.object(rr, "build_index_and_retrieve", return_value=[]) as m_rag:
            rr.reliability_and_rag_node(cast(AgentState, {
                "user_query": "test",
                "search_queries": ["test"],
                "found_papers": [p],
                "use_reliability_filter": False,
            }))
        m_rag.assert_called_once()
        self.assertEqual(m_rag.call_args.kwargs.get("max_per_paper"), 0,
                         "Режим B (vanilla RAG) не должен применять diversity cap режима C")


class TestReusableCollection(unittest.TestCase):
    def test_reuses_single_collection_and_clears_ids(self):
        class FakeCollection:
            def __init__(self):
                self.items: dict[str, tuple[str, dict]] = {}
                self.delete_calls = 0

            def get(self, include=None):
                return {"ids": list(self.items.keys())}

            def delete(self, ids):
                self.delete_calls += 1
                for i in ids:
                    self.items.pop(i, None)

            def add(self, ids, documents, metadatas):
                for cid, doc, meta in zip(ids, documents, metadatas):
                    self.items[cid] = (doc, meta)

            def query(self, query_texts, n_results):
                keys = list(self.items.keys())[:n_results]
                return {
                    "ids": [keys],
                    "documents": [[self.items[k][0] for k in keys]],
                    "metadatas": [[self.items[k][1] for k in keys]],
                    "distances": [[0.1 * (i + 1) for i in range(len(keys))]],
                }

        fake_col = FakeCollection()
        p1 = _make_paper("2401.00001")
        p2 = _make_paper("2401.00002")

        old_col = rr._chroma_col
        old_fail = rr._rag_failures
        rr._chroma_col = None
        rr._rag_failures = 0
        try:
            with mock.patch.object(rr, "_get_collection", return_value=fake_col) as get_col:
                out1 = rr.build_index_and_retrieve([p1, p2], ["method X"], top_k=4, max_per_paper=2)
                out2 = rr.build_index_and_retrieve([p1], ["method X"], top_k=4, max_per_paper=2)
        finally:
            rr._chroma_col = old_col
            rr._rag_failures = old_fail

        self.assertEqual(get_col.call_count, 2)
        self.assertTrue(len(out1) > 0)
        self.assertTrue(len(out2) > 0)
        self.assertEqual(fake_col.items, {}, "коллекция должна очищаться в finally после каждого вызова")
        self.assertGreaterEqual(fake_col.delete_calls, 2)


if __name__ == "__main__":
    unittest.main()
