# Запуск: python -m unittest discover -s tests
# Офлайн-тесты Агента-синтезатора: дедупликация, сборка, 4 инварианта валидации, fallback и граф.
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import synthesizer as syn  # noqa: E402
from common import parse_cited_claims  # noqa: E402


SAMPLE_CLAIMS = [
    ("RAG reduces hallucinations by grounding answers in retrieved passages", "2401.00001", 2),
    ("Verifier cycles filter out claims lacking verbatim page quotes", "2401.00002", 5),
    ("Strict quote matching improves auditability over vanilla RAG", "2401.00003", 7),
]


class TestSynthesizerPure(unittest.TestCase):
    def test_dedup_removes_near_duplicate_same_paper_page(self):
        claims = [
            ("Prompt injection exploits inability to separate instructions from data", "2410.05451", 1),
            ("Prompt injection exploits the inability to separate instructions and data", "2410.05451", 1),
            ("Prompt injection exploits inability to separate instructions from data", "2410.05451", 3),
            ("Different claim on same page about fine-tuning loss functions", "2410.05451", 1),
        ]
        out = syn.dedup_claims(claims)
        self.assertEqual(len(out), 3)
        self.assertEqual([c[2] for c in out], [1, 3, 1])

    def test_build_valid_plan_preserves_all_citations_and_texts(self):
        plan = {
            "sections": [
                {
                    "heading": "Grounding and Retrieval",
                    "items": [{"index": 1, "transition": ""}],
                },
                {
                    "heading": "Verification Mechanisms",
                    "items": [
                        {"index": 2, "transition": "Building on this,"},
                        {"index": 3, "transition": "Furthermore"},
                    ],
                },
            ],
            "takeaway": "Together these methods improve verifiable attribution in literature reviews.",
        }
        text, ok, err = syn.build_synthesized_text(SAMPLE_CLAIMS, plan)
        self.assertTrue(ok, f"unexpected validation failure: {err}")
        self.assertIn("**Grounding and Retrieval**", text)
        self.assertIn("**Summary**", text)
        parsed = parse_cited_claims(text)
        self.assertEqual(len(parsed), 3)
        self.assertEqual([(a, p) for _, a, p in parsed], [("2401.00001", 2), ("2401.00002", 5), ("2401.00003", 7)])

        m = syn.coherence_metrics(text)
        self.assertEqual(m["sections"], 2)
        self.assertTrue(m["has_summary"])
        self.assertEqual(m["near_duplicate_pairs"], 0)
        self.assertEqual(m["unparsed_citations"], 0)
        self.assertGreater(m["transition_ratio"], 0.5)

    def test_rejects_missing_or_duplicate_index(self):
        bad_missing = {"sections": [{"heading": "Only Two", "items": [{"index": 1}, {"index": 2}]}]}
        _, ok, _ = syn.build_synthesized_text(SAMPLE_CLAIMS, bad_missing)
        self.assertFalse(ok)

        bad_dup = {"sections": [{"heading": "Dup", "items": [{"index": 1}, {"index": 1}, {"index": 3}]}]}
        _, ok, _ = syn.build_synthesized_text(SAMPLE_CLAIMS, bad_dup)
        self.assertFalse(ok)

    def test_rejects_digits_or_arxiv_in_heading_transition_or_takeaway(self):
        plan_digits = {
            "sections": [
                {"heading": "Top 5 Methods", "items": [{"index": 1}, {"index": 2}, {"index": 3}]}
            ]
        }
        _, ok, err = syn.build_synthesized_text(SAMPLE_CLAIMS, plan_digits)
        self.assertFalse(ok)
        self.assertIn("цифры", err)

        plan_arxiv = {
            "sections": [
                {"heading": "Methods", "items": [{"index": 1}, {"index": 2}, {"index": 3}]}
            ],
            "takeaway": "See arXiv:2401.99999 for more details.",
        }
        _, ok, err = syn.build_synthesized_text(SAMPLE_CLAIMS, plan_arxiv)
        self.assertFalse(ok)
        self.assertIn("arXiv", err)

        plan_long_trans = {
            "sections": [
                {
                    "heading": "Methods",
                    "items": [
                        {"index": 1, "transition": "One two three four five six seven words"},
                        {"index": 2},
                        {"index": 3},
                    ],
                }
            ]
        }
        _, ok, _ = syn.build_synthesized_text(SAMPLE_CLAIMS, plan_long_trans)
        self.assertFalse(ok)

    def test_rejects_asterisks_in_heading_and_tail_digits(self):
        # Внешние ** аккуратно снимаются, чтобы не получалось ****Bold****; внутренние * отвергаются
        plan_outer = {
            "sections": [
                {"heading": "**Bold Heading**", "items": [{"index": 1}, {"index": 2}, {"index": 3}]}
            ]
        }
        txt_outer, ok_outer, _ = syn.build_synthesized_text(SAMPLE_CLAIMS, plan_outer)
        self.assertTrue(ok_outer)
        self.assertNotIn("****", txt_outer)

        plan_inner_stars = {
            "sections": [
                {"heading": "Bold *Mid* Heading", "items": [{"index": 1}, {"index": 2}, {"index": 3}]}
            ]
        }
        _, ok, err = syn.build_synthesized_text(SAMPLE_CLAIMS, plan_inner_stars)
        self.assertFalse(ok)
        self.assertIn("заголовок", err)

        # validate_synthesis должен отвергать новые цифры в хвосте после последней цитаты
        raw_text = (
            "**Methods**\n"
            "RAG reduces hallucinations by grounding answers in retrieved passages [arXiv:2401.00001, стр. 2]. "
            "Verifier cycles filter out claims lacking verbatim page quotes [arXiv:2401.00002, стр. 5]. "
            "Strict quote matching improves auditability over vanilla RAG [arXiv:2401.00003, стр. 7].\n\n"
            "**Summary**\nOverall accuracy reaches 98 percent across benchmarks."
        )
        ok_tail, err_tail = syn.validate_synthesis(SAMPLE_CLAIMS, raw_text)
        self.assertFalse(ok_tail)
        self.assertIn("цифры", err_tail)


class TestSynthesizerNode(unittest.TestCase):
    def _base_state(self, final_review: str, use_synthesizer: bool = True) -> dict:
        return {
            "user_query": "RAG verification",
            "use_synthesizer": use_synthesizer,
            "final_review": final_review,
            "found_papers": [],
            "reliable_papers": [],
        }

    def test_disabled_synthesizer_is_exact_passthrough(self):
        raw = "Claim one [arXiv:2401.00001, стр. 1]. Claim one [arXiv:2401.00001, стр. 1]."
        out = syn.synthesizer_node(self._base_state(raw, use_synthesizer=False))
        self.assertFalse(out["synthesis_used"])
        self.assertEqual(out["synthesized_review"], raw)
        self.assertEqual(out["total_tokens"], 0)
        self.assertNotIn("final_review", out)

    def test_guard_block_skips_llm(self):
        with mock.patch.object(syn, "get_llm") as m_llm:
            out = syn.synthesizer_node(self._base_state("Запрос отклонён фильтром безопасности."))
        m_llm.assert_not_called()
        self.assertFalse(out["synthesis_used"])

    def test_fallback_on_bad_llm_json_keeps_deduped_claims(self):
        raw = (
            "RAG reduces hallucinations in reviews [arXiv:2401.00001, стр. 2]. "
            "RAG reduces hallucination in reviews [arXiv:2401.00001, стр. 2]. "
            "Verifier checks verbatim page quotes [arXiv:2401.00002, стр. 5]."
        )
        with mock.patch.object(syn, "get_llm", return_value=object()), \
             mock.patch.object(syn, "ask", return_value=("not valid json", 42)):
            out = syn.synthesizer_node(self._base_state(raw))
        self.assertFalse(out["synthesis_used"])
        self.assertEqual(out["total_tokens"], 42)
        self.assertEqual(len(parse_cited_claims(out["final_review"])), 2)

    def test_success_with_mocked_llm(self):
        raw = (
            "RAG reduces hallucinations by grounding answers [arXiv:2401.00001, стр. 2]. "
            "Verifier cycles filter out unsupported claims [arXiv:2401.00002, стр. 5]."
        )
        plan = {
            "sections": [
                {"heading": "Grounded Generation", "items": [{"index": 1, "transition": ""}]},
                {"heading": "Claim Verification", "items": [{"index": 2, "transition": "In addition,"}]},
            ],
            "takeaway": "Grounded retrieval and claim verification complement each other.",
        }
        with mock.patch.object(syn, "get_llm", return_value=object()), \
             mock.patch.object(syn, "ask", return_value=(json.dumps(plan), 120)):
            out = syn.synthesizer_node(self._base_state(raw))
        self.assertTrue(out["synthesis_used"])
        self.assertEqual(out["total_tokens"], 120)
        self.assertIn("**Grounded Generation**", out["final_review"])
        self.assertEqual(len(parse_cited_claims(out["final_review"])), 2)


if __name__ == "__main__":
    unittest.main()
