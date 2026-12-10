# Запуск: python -m unittest discover -s tests
# Офлайн-тесты батчевого Агента-скринера/реранкера поиска (Data Engineer, КП3).
import json
import os
import sys
import unittest
from typing import cast
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import arxiv_searcher as S  # noqa: E402
import recall_test as rt  # noqa: E402
from state import AgentState, PaperMeta  # noqa: E402


CANDIDATES = [
    ("2401.00001", "Unrelated physics paper on optics", "Lasers and mirrors."),
    ("2401.00002", "Survey on RAG for Scientific Literature", "Comprehensive review of RAG."),
    ("2401.00003", "Random cooking benchmark", "Recipes and ingredients."),
    ("2401.00004", "Citation Verification in LLMs", "Verifies page-level citations."),
    ("2401.00005", "Another unrelated paper", "Gardening automation."),
    ("2401.00006", "Hallucination Mitigation Survey", "Methods to reduce hallucinations."),
    ("2401.00007", "GraphRAG for Document QA", "Knowledge graphs and RAG."),
]


class TestSearchScreener(unittest.TestCase):
    def test_batch_screener_reranks_and_filters_hallucinated_ids(self):
        fake_resp = json.dumps([
            {"arxiv_id": "arXiv:2401.00002v2", "reason": "Direct survey on RAG for literature"},
            {"arxiv_id": "9999.99999", "reason": "Hallucinated ID not in list"},
            {"arxiv_id": "2401.00004", "reason": "Directly studies citation verification"},
            {"arxiv_id": "2401.00006", "reason": "Survey on hallucination mitigation"},
        ])
        with mock.patch.object(S, "ask", return_value=(fake_resp, 310)):
            picked, reasons, tok = S.screen_candidates_with_llm(
                "RAG citation verification", CANDIDATES, llm=object(), max_papers=4
            )
        self.assertEqual(tok, 310)
        self.assertNotIn("9999.99999", picked)
        self.assertEqual(picked[:3], ["2401.00002", "2401.00004", "2401.00006"])
        self.assertEqual(len(picked), 4)  # padded from original order
        self.assertIn("2401.00002", reasons)

    def test_screener_fallback_on_bad_json_or_no_llm(self):
        picked_no_llm, reasons, tok = S.screen_candidates_with_llm("topic", CANDIDATES, llm=None, max_papers=3)
        self.assertEqual(picked_no_llm, ["2401.00001", "2401.00002", "2401.00003"])
        self.assertEqual(reasons, {})
        self.assertEqual(tok, 0)

        with mock.patch.object(S, "ask", return_value=("not json at all", 55)):
            picked_bad, reasons_bad, tok_bad = S.screen_candidates_with_llm(
                "topic", CANDIDATES, llm=object(), max_papers=3
            )
        self.assertEqual(picked_bad, ["2401.00001", "2401.00002", "2401.00003"])
        self.assertEqual(reasons_bad, {})
        self.assertEqual(tok_bad, 55)

    def test_recall_ablation_helper_measures_gain_from_reranking(self):
        # Эталон стоит на позиции 7 (вне baseline top-6, но внутри top-25) -> скринер поднимает его в top-6
        fake_resp = json.dumps([
            {"arxiv_id": "2401.00007", "reason": "Exact match for GraphRAG"},
            {"arxiv_id": "2401.00002", "reason": "Survey"},
        ])
        with mock.patch.object(S, "ask", return_value=(fake_resp, 200)):
            res = rt.evaluate_topic_candidates(
                "GraphRAG", ["2401.00007"], CANDIDATES, llm=object(), mode="both"
            )
        self.assertEqual(res["hits6_base"], 0)
        self.assertEqual(res["hits6_screener"], 1)
        self.assertEqual(res["hits25"], 1)
        self.assertEqual(res["tokens"], 200)

    def test_second_iteration_downloads_new_papers_when_prev_rejected(self):
        # На 1-й итерации скачано MAX_PAPERS статей и все отклонены фильтром (is_reliable=False).
        # На 2-й итерации узел обязан докачать новые статьи, а не сразу выйти по len(found) >= MAX_PAPERS.
        prev = [
            PaperMeta(arxiv_id=f"2401.0000{i}", title=f"Old {i}", published_year=2024, venue=None, is_reliable=False)
            for i in range(1, S.MAX_PAPERS + 1)
        ]

        class _FakeAuthor:
            name = "A. Author"

        class _FakePublished:
            year = 2025

        class _FakeResult:
            def __init__(self, aid: str):
                self._aid = aid
                self.title = f"New paper {aid}"
                self.summary = "Relevant abstract."
                self.authors = [_FakeAuthor()]
                self.published = _FakePublished()
                self.pdf_url = f"https://arxiv.org/pdf/{aid}.pdf"

            def get_short_id(self):
                return f"{self._aid}v1"

            def download_pdf(self, dirpath, filename):
                pass

        class _FakeClient:
            def results(self, _search):
                return [_FakeResult("2501.00010"), _FakeResult("2501.00011")]

        with mock.patch.object(S, "_candidate_ids", return_value=["2501.00010", "2501.00011"]), \
             mock.patch.object(S, "_get_client", return_value=_FakeClient()), \
             mock.patch.object(S, "_download_pdf_safe", return_value=True), \
             mock.patch.object(S, "parse_pdf_pages", return_value={1: "Some page text."}), \
             mock.patch.object(S, "fetch_openalex_venue", return_value=None):
            out = S.arxiv_search_node(cast(AgentState, {
                "user_query": "RAG",
                "search_queries": ["RAG"],
                "found_papers": prev,
                "use_screener": False,
            }))
        ids = {p.arxiv_id for p in out["found_papers"]}
        self.assertIn("2501.00010", ids)
        self.assertIn("2501.00011", ids)
        self.assertEqual(len(ids), S.MAX_PAPERS + 2)

    def test_get_paper_pages_rejects_path_traversal_and_invalid_ids(self):
        with mock.patch.object(S, "_get_client") as m_client:
            self.assertIsNone(S.get_paper_pages("../../etc/passwd"))
            self.assertIsNone(S.get_paper_pages("not-an-arxiv-id"))
            self.assertIsNone(S.get_paper_pages("2401.123456789"))
        m_client.assert_not_called()

    def test_candidate_ids_round_robin_reaches_second_query(self):
        class _R:
            def __init__(self, sid):
                self._sid = sid

            def get_short_id(self):
                return self._sid

        class _Client:
            def results(self, search):
                q = search.query
                if "alpha" in q:
                    return [_R("2401.00001v1"), _R("2401.00002v1")]
                return [_R("2402.00001v1"), _R("2402.00002v1")]

        with mock.patch.object(S, "_get_client", return_value=_Client()), \
             mock.patch.object(S, "openalex_candidate_ids", return_value=[]):
            cands = S._candidate_ids(["alpha retrieval method", "beta verification method"])
        # Раунд-робин обязан вывести первый хит 2-го запроса до исчерпания 1-го запроса
        self.assertEqual(cands[:2], ["2401.00001", "2402.00001"])


if __name__ == "__main__":
    unittest.main()
