# Файл: tests/test_judge_ensemble.py
# Роль: Eval & QA Lead — офлайн-тесты КП3 (ансамбль судей + арбитр, Mode D judge, human-kit, judge_validation).
import csv
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import eval_benchmark as eb  # noqa: E402
import judge_ensemble as je  # noqa: E402
import judge_sample as js  # noqa: E402
import judge_validation as jv  # noqa: E402
import mode_d  # noqa: E402

PAGE = (
    "In experiments on HotpotQA, our retrieval-augmented verifier reduces unsupported claims "
    "from 24 percent down to 3 percent across 35 scientific topics."
)
QUOTE_OK = "reduces unsupported claims from 24 percent down to 3 percent"


class _TagLLM:
    def __init__(self, name: str):
        self.name = name


class TestJudgeEnsemble(unittest.TestCase):
    def setUp(self):
        eb._cache.clear()
        eb._cache_dirty = 0
        je._ensemble_tokens = 0

    def test_agreement_skips_arbiter(self):
        j1, j2, arb = _TagLLM("j1"), _TagLLM("j2"), _TagLLM("arb")
        calls: list[str] = []

        def fake_ask(llm, system, user):
            calls.append(llm.name)
            return json.dumps({"supported": True, "quote": QUOTE_OK}), 40

        with mock.patch.object(je, "ask", side_effect=fake_ask):
            res = je.ensemble_judge_support(
                "Verifier reduces unsupported claims from 24% to 3%.",
                PAGE, rule="strict",
                judge1=j1, judge2=j2, arbiter=arb,
                model1="llama", model2="gemini", arbiter_model="deepseek",
            )
        self.assertTrue(res["supported"])
        self.assertTrue(res["agreed"])
        self.assertFalse(res["arbiter_used"])
        self.assertEqual(calls, ["j1", "j2"], "арбитр не должен вызываться при согласии J1 == J2")

    def test_disagreement_invokes_arbiter_enforces_quote_gate_and_caches(self):
        j1, j2, arb = _TagLLM("j1"), _TagLLM("j2"), _TagLLM("arb")
        calls: list[str] = []

        def fake_ask(llm, system, user):
            calls.append(llm.name)
            if llm.name == "j1":
                return json.dumps({"supported": True, "quote": QUOTE_OK}), 40
            if llm.name == "j2":
                return json.dumps({"supported": False, "quote": ""}), 30
            # Арбитр подтверждает, но даёт слишком короткую цитату (<25 знаков) -> строгий гейт отклоняет!
            if "SHORT_QUOTE" in user:
                return json.dumps({"supported": True, "quote": "reduces claims"}), 50
            return json.dumps({"supported": True, "quote": QUOTE_OK}), 50

        with mock.patch.object(je, "ask", side_effect=fake_ask):
            r1 = je.ensemble_judge_support(
                "Claim A", PAGE, rule="strict",
                judge1=j1, judge2=j2, arbiter=arb,
                model1="llama", model2="gemini", arbiter_model="deepseek",
            )
            # Повторный вызов на том же тезисе должен на 100% взяться из кэша
            r1_cached = je.ensemble_judge_support(
                "Claim A", PAGE, rule="strict",
                judge1=j1, judge2=j2, arbiter=arb,
                model1="llama", model2="gemini", arbiter_model="deepseek",
            )
            r2 = je.ensemble_judge_support(
                "Claim SHORT_QUOTE", PAGE, rule="strict",
                judge1=j1, judge2=j2, arbiter=arb,
                model1="llama", model2="gemini", arbiter_model="deepseek",
            )

        self.assertTrue(r1["supported"])
        self.assertTrue(r1["arbiter_used"])
        self.assertFalse(r1["agreed"])
        self.assertEqual(r1_cached["tokens"], 0)
        self.assertTrue(r1_cached["supported"])
        self.assertFalse(r2["supported"], "строгий quote_in_text(min_len=25) должен действовать и на арбитра")
        self.assertEqual(calls, ["j1", "j2", "arb", "j1", "j2", "arb"])

    def test_fallback_when_judge2_missing(self):
        j1 = _TagLLM("j1")
        with mock.patch.object(je, "ask", return_value=(json.dumps({"supported": True, "quote": QUOTE_OK}), 35)):
            res = je.ensemble_judge_support(
                "Fallback claim", PAGE, rule="strict",
                judge1=j1, judge2=None, arbiter=None, model1="llama",
            )
        self.assertTrue(res["supported"])
        self.assertIsNone(res["judge2_supported"])
        self.assertFalse(res["arbiter_used"])

    def test_fallback_pages_counted_in_page_checks_and_agreed_checks(self):
        j1, j2, arb = _TagLLM("j1"), _TagLLM("j2"), _TagLLM("arb")
        pages = {
            1: "Unrelated introduction about transformers and datasets.",
            2: PAGE,
        }

        def fake_ask(llm, system, user):
            if "Unrelated introduction" in user:
                return json.dumps({"supported": False, "quote": ""}), 20
            # На фолбэк-странице 2 J1 и J2 расходятся -> вызывается арбитр
            if llm.name == "j1":
                return json.dumps({"supported": True, "quote": QUOTE_OK}), 25
            if llm.name == "j2":
                return json.dumps({"supported": False, "quote": ""}), 25
            return json.dumps({"supported": True, "quote": QUOTE_OK}), 35

        with mock.patch.object(eb, "pages_of", return_value=pages), \
             mock.patch.object(je, "ask", side_effect=fake_ask):
            m = je.evaluate_claims_ensemble(
                [("Verifier reduces unsupported claims from 24 percent to 3 percent.", "2401.00001", 1)],
                rule="strict",
                judge1=j1, judge2=j2, arbiter=arb,
                model1="llama", model2="gemini", arbiter_model="deepseek",
            )
        # Проверено 2 страницы (стр. 1 с согласием + стр. 2 с расхождением и арбитром)
        self.assertEqual(m["page_checks"], 2)
        self.assertEqual(m["agreed_checks"], 1)
        self.assertEqual(m["arbiter_calls"], 1)
        self.assertLessEqual(m["arbiter_calls"], m["page_checks"])
        self.assertEqual(m["claim_support_rate"], 1.0)
        self.assertEqual(m["page_accuracy_rate"], 0.0)


class TestModeDJudgeAndValidation(unittest.TestCase):
    def test_mode_d_evaluate_claims_per_product_and_overall(self):
        items = [
            {"question_id": "q01", "product": "ProductA",
             "answer_text": "Claim one [arXiv:2401.00001, стр. 1]. Claim two [arXiv:2401.99999, стр. 2]."},
            {"question_id": "q01", "product": "ProductB",
             "answer_text": "Solid claim [arXiv:2401.00001, стр. 1]."},
            {"question_id": "q02", "product": "ProductB",
             "answer_text": "<ВСТАВЬТЕ СЮДА>"},
        ]

        def fake_eval(claims):
            checks = []
            exist = supp = page_ok = 0
            for txt, aid, pg in claims:
                found = not aid.endswith("99999")
                exist += int(found)
                supp += int(found)
                page_ok += int(found)
                checks.append({
                    "claim_text": txt, "source_arxiv_id": aid, "claimed_page": pg,
                    "paper_found": found, "arxiv_unavailable": False,
                    "supported_anywhere": found, "supported_on_cited_page": found,
                })
            n = len(claims) or 1
            return {
                "total_claims": len(claims), "unavailable_claims": 0,
                "citation_existence_rate": round(exist / n, 3),
                "claim_support_rate": round(supp / n, 3),
                "page_accuracy_rate": round(page_ok / n, 3),
                "claims": checks,
            }

        res = mode_d.evaluate_mode_d_claims(items, fake_eval)
        self.assertEqual(len(res["per_answer"]), 2)
        self.assertEqual(res["by_product"]["ProductA"]["page_accuracy_rate"], 0.5)
        self.assertEqual(res["by_product"]["ProductB"]["page_accuracy_rate"], 1.0)
        self.assertEqual(res["overall"]["total_claims"], 3)
        self.assertEqual(res["overall"]["pooled_page_rate"], 0.667)

    def test_extended_judge_validation_and_human_kit(self):
        work = tempfile.mkdtemp(prefix="je_test_")
        self.addCleanup(shutil.rmtree, work, True)
        cache_patch = mock.patch.object(eb, "CACHE_PATH", os.path.join(work, "test_eval_cache.json"))
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        eb._cache.clear()
        eb._cache_dirty = 0

        # 1. Тест build_human_kit (0 LLM вызовов)
        c_csv = os.path.join(work, "judge_sample.csv")
        with open(c_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["claim_text", "arxiv_id", "page", "judge_supported",
                                              "pipeline_supported", "page_text", "semantic_supported"])
            w.writeheader()
            w.writerow({"claim_text": "C claim 1", "arxiv_id": "2401.00001", "page": 1,
                        "judge_supported": "True", "pipeline_supported": "True",
                        "page_text": PAGE, "semantic_supported": "True"})

        eval_json = os.path.join(work, "eval_v2.json")
        with open(eval_json, "w", encoding="utf-8") as f:
            json.dump([
                {"mode": "mode_b_vanilla_rag", "question_id": "q01", "claim_checks": [
                    # Выдуманная стр. 99 должна отсеяться ДО выборки, не уменьшая итоговые b_count=2!
                    {"claim_text": "B ghost page", "source_arxiv_id": "2401.00001", "claimed_page": 99,
                     "paper_found": True, "supported_on_cited_page": False},
                    {"claim_text": "B ok claim", "source_arxiv_id": "2401.00001", "claimed_page": 1,
                     "paper_found": True, "supported_on_cited_page": True},
                    {"claim_text": "B fail claim", "source_arxiv_id": "2401.00001", "claimed_page": 1,
                     "paper_found": True, "supported_on_cited_page": False},
                ]}
            ], f)

        kit_csv = os.path.join(work, "human_kit.csv")
        with mock.patch.object(js, "pages_of", return_value={1: PAGE}):
            rows = js.build_human_kit(eval_json, b_count=2, out_csv=kit_csv, c_csv_path=c_csv)
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(1 for r in rows if r["source_mode"] == "mode_c_papertrace"), 1)
        self.assertEqual(sum(1 for r in rows if r["source_mode"] == "mode_b_vanilla_rag"), 2)

        # Проверяем, что validate_csv сохраняет UTF-8 BOM для Excel (judge_sample_human.csv)
        j1 = _TagLLM("j1")
        with mock.patch.object(je, "ask", return_value=(json.dumps({"supported": True, "quote": QUOTE_OK}), 20)):
            je.validate_csv(kit_csv, "strict", j1, None, None)
        with open(kit_csv, "rb") as fb:
            self.assertEqual(fb.read(3), b"\xef\xbb\xbf", "UTF-8 BOM для Excel потерялся при перезаписи CSV")

        # 2. Тест judge_validation с новыми колонками (ensemble + human_final + source_mode)
        ext_csv = os.path.join(work, "ext.csv")
        ext_md = os.path.join(work, "ext.md")
        fields = ["claim_text", "arxiv_id", "page", "judge_supported", "judge2_supported",
                  "ensemble_supported", "arbiter_used", "semantic_supported", "pipeline_supported",
                  "page_text", "rater1", "rater2", "final_label",
                  "human_rater1", "human_rater2", "human_final", "source_mode"]
        with open(ext_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerow({"claim_text": "c1", "arxiv_id": "2401.00001", "page": 1,
                        "judge_supported": "True", "judge2_supported": "True",
                        "ensemble_supported": "True", "arbiter_used": "False",
                        "semantic_supported": "True", "pipeline_supported": "True",
                        "page_text": PAGE, "rater1": "good", "rater2": "good", "final_label": "good",
                        "human_rater1": "good", "human_rater2": "good", "human_final": "good",
                        "source_mode": "mode_c_papertrace"})
            w.writerow({"claim_text": "b1", "arxiv_id": "2401.00001", "page": 1,
                        "judge_supported": "False", "judge2_supported": "True",
                        "ensemble_supported": "False", "arbiter_used": "True",
                        "semantic_supported": "False", "pipeline_supported": "",
                        "page_text": PAGE, "rater1": "trash", "rater2": "trash", "final_label": "trash",
                        "human_rater1": "trash", "human_rater2": "trash", "human_final": "trash",
                        "source_mode": "mode_b_vanilla_rag"})

        jv.main(csv_path=ext_csv, md_path=ext_md, max_n=50)
        with open(ext_md, encoding="utf-8") as f:
            md = f.read()
        self.assertIn("Accuracy Judge 2 vs final_label", md)
        self.assertIn("Accuracy ансамбля (J1 + J2 + Arbiter)", md)
        self.assertIn("арбитр вызван в 1/2", md)
        self.assertIn("## Валидация людьми (human_final, КП3)", md)
        self.assertIn("### Разбивка валидации людьми по режимам (C vs B)", md)

    def test_arbiter_is_strictly_blind_and_judge2_none_gives_none_agreement(self):
        eb._cache.clear()
        j1, j2, arb = _TagLLM("j1"), _TagLLM("j2"), _TagLLM("arb")
        arb_prompts: list[str] = []

        def fake_ask(llm, system, user):
            if llm.name == "j1":
                return json.dumps({"supported": True, "quote": QUOTE_OK}), 20
            if llm.name == "j2":
                return json.dumps({"supported": False, "quote": ""}), 20
            arb_prompts.append(system + "\n" + user)
            return json.dumps({"supported": True, "quote": QUOTE_OK}), 30

        with mock.patch.object(je, "ask", side_effect=fake_ask):
            res = je.ensemble_judge_support(
                "Blind arbiter test claim", PAGE, rule="strict",
                judge1=j1, judge2=j2, arbiter=arb,
                model1="llama", model2="gemini", arbiter_model="deepseek",
            )
        self.assertTrue(res["arbiter_used"])
        self.assertEqual(len(arb_prompts), 1)
        self.assertNotIn("JUDGE 1 VERDICT", arb_prompts[0], "арбитр должен быть строго слепым")
        self.assertNotIn("JUDGE 2 VERDICT", arb_prompts[0])

        with mock.patch.object(eb, "pages_of", return_value={1: PAGE}), \
             mock.patch.object(je, "ask", return_value=(json.dumps({"supported": True, "quote": QUOTE_OK}), 20)):
            m = je.evaluate_claims_ensemble(
                [("Single judge claim", "2401.00001", 1)],
                rule="strict", judge1=j1, judge2=None, arbiter=None, model1="llama",
            )
        self.assertIsNone(m["agreement_rate"], "без judge2 agreement_rate должен быть None, а не 1.0")

    def test_validate_csv_flushes_when_last_row_skipped(self):
        work = tempfile.mkdtemp(prefix="je_flush_")
        self.addCleanup(shutil.rmtree, work, True)
        cache_patch = mock.patch.object(eb, "CACHE_PATH", os.path.join(work, "cache.json"))
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        eb._cache.clear()
        eb._cache_dirty = 0

        p = os.path.join(work, "sample.csv")
        with open(p, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["claim_text", "page_text"])
            w.writeheader()
            w.writerow({"claim_text": "Valid claim", "page_text": PAGE})
            w.writerow({"claim_text": "Empty page trailing row", "page_text": ""})

        with mock.patch.object(je, "ask", return_value=(json.dumps({"supported": True, "quote": QUOTE_OK}), 10)):
            updated = je.validate_csv(p, "strict", _TagLLM("j1"), None, None)
        self.assertEqual(updated, 1)
        with open(p, encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[0]["ensemble_supported"], "True", "обновлённая строка 1 не должна теряться при continue на последней строке")

    def test_human_kappa_includes_disagreements_and_standalone_report(self):
        work = tempfile.mkdtemp(prefix="jv_hum_")
        self.addCleanup(shutil.rmtree, work, True)
        h_csv = os.path.join(work, "human_only.csv")
        h_md = os.path.join(work, "human_only.md")
        fields = ["row_id", "source_mode", "claim_text", "arxiv_id", "page", "page_text",
                  "human_rater1", "human_rater2", "human_final", "judge_supported"]
        with open(h_csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            # 2 согласия good, 1 согласие trash, 1 неразрешённое расхождение (без human_final) -> kappa < 1.0!
            w.writerow({"row_id": "c_01", "source_mode": "mode_c_papertrace", "claim_text": "a", "arxiv_id": "2401.1", "page": 1, "page_text": "p", "human_rater1": "good", "human_rater2": "good", "human_final": "", "judge_supported": "True"})
            w.writerow({"row_id": "c_02", "source_mode": "mode_c_papertrace", "claim_text": "b", "arxiv_id": "2401.1", "page": 1, "page_text": "p", "human_rater1": "good", "human_rater2": "good", "human_final": "", "judge_supported": "True"})
            w.writerow({"row_id": "b_01", "source_mode": "mode_b_vanilla_rag", "claim_text": "c", "arxiv_id": "2401.1", "page": 1, "page_text": "p", "human_rater1": "trash", "human_rater2": "trash", "human_final": "", "judge_supported": "False"})
            w.writerow({"row_id": "b_02", "source_mode": "mode_b_vanilla_rag", "claim_text": "d", "arxiv_id": "2401.1", "page": 1, "page_text": "p", "human_rater1": "good", "human_rater2": "trash", "human_final": "", "judge_supported": "False"})

        jv.main(csv_path=h_csv, md_path=h_md)
        with open(h_md, encoding="utf-8") as f:
            md = f.read()
        self.assertNotIn("человек в разметке не участвовал", md)
        self.assertIn("пар 4", md, "каппа обязана учитывать все 4 пары, включая неразрешённое расхождение")
        self.assertIn("Cohen's kappa human_rater1 vs human_rater2 | 0.50", md)

    def test_blind_kit_export_and_merge_roundtrip(self):
        work = tempfile.mkdtemp(prefix="js_blind_")
        self.addCleanup(shutil.rmtree, work, True)
        master = os.path.join(work, "master.csv")
        blind = os.path.join(work, "blind.csv")
        with open(master, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=js.HUMAN_KIT_FIELDS)
            w.writeheader()
            w.writerow({"row_id": "c_01", "source_mode": "mode_c_papertrace", "claim_text": "x",
                        "arxiv_id": "2401.1", "page": 1, "page_text": "txt", "judge_supported": "True"})
        js.export_blind_kit(master, blind)
        with open(blind, encoding="utf-8-sig", newline="") as f:
            rd = csv.DictReader(f)
            self.assertNotIn("judge_supported", rd.fieldnames or [])
            rows = list(rd)
        rows[0]["human_rater1"] = "good"
        rows[0]["human_rater2"] = "good"
        with open(blind, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=js.BLIND_KIT_FIELDS)
            w.writeheader()
            w.writerows(rows)
        merged = js.merge_blind_labels(master, blind)
        self.assertEqual(merged, 1)
        with open(master, encoding="utf-8-sig", newline="") as f:
            mrows = list(csv.DictReader(f))
        self.assertEqual(mrows[0]["human_rater1"], "good")
        self.assertEqual(mrows[0]["judge_supported"], "True")

    def test_eval_benchmark_flush_preserves_pending_cells(self):
        from state import ModeEvalResult
        work = tempfile.mkdtemp(prefix="eb_flush_")
        self.addCleanup(shutil.rmtree, work, True)
        out_path = os.path.join(work, "eval_results_v3.json")
        r_done = ModeEvalResult(mode="mode_b_vanilla_rag", question_id="q01", total_claims=2,
                                citation_existence_rate=1.0, claim_support_rate=0.5, page_accuracy_rate=0.5,
                                latency_sec=10.0, total_tokens=500, status="ok", review_text="done")
        r_pend = ModeEvalResult(mode="mode_c_papertrace", question_id="q02", total_claims=0,
                                citation_existence_rate=0.0, claim_support_rate=0.0, page_accuracy_rate=0.0,
                                latency_sec=12.0, total_tokens=800, status="judge_error", review_text="PAID TEXT")
        old_cwd = os.getcwd()
        os.chdir(work)
        try:
            eb._flush([r_done], out_path, pending={("q02", "mode_c_papertrace"): r_pend})
            with open(out_path, encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(len(saved), 2, "_flush не должен стирать необработанные pending-ячейки")
            self.assertTrue(any(x["review_text"] == "PAID TEXT" for x in saved))
            self.assertTrue(os.path.exists(os.path.join(work, "results_table_v3.md")))
        finally:
            os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
