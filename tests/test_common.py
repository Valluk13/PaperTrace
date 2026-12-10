# Запуск: python -m unittest discover tests
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import (ask, extract_json, format_claims, normalize_arxiv_id, normalize_text,
                    parse_bool, parse_cited_claims, quote_in_text)


class TestCommon(unittest.TestCase):
    def test_parse_claims(self):
        text = "First fact [arXiv:2411.14199, стр. 3]. Second fact [arXiv:2402.00001, стр. 12]. tail"
        self.assertEqual(parse_cited_claims(text),
                         [("First fact", "2411.14199", 3), ("Second fact", "2402.00001", 12)])

    def test_format_roundtrip(self):
        items = [{"text": "A claim.", "arxiv_id": "2411.14199", "page": 4}]
        self.assertEqual(parse_cited_claims(format_claims(items)), [("A claim", "2411.14199", 4)])

    def test_double_prefix_regression(self):
        # Модель отдаёт id с префиксом из заголовка фрагмента, format_claims добавлял свой:
        # 'arXiv:arXiv:...' не находил статью и обнулял все три метрики ячейки (q17/q19/q30/q33).
        self.assertEqual(normalize_arxiv_id("arXiv:arXiv:2408.07413v2"), "2408.07413")
        self.assertEqual(parse_cited_claims("Fact [arXiv:arXiv:2408.07413, стр. 3]."),
                         [("Fact", "2408.07413", 3)])
        text = format_claims([{"text": "Fact", "arxiv_id": "arXiv:2408.07413v2", "page": 3}])
        self.assertEqual(text.count("arXiv:"), 1)
        self.assertEqual(parse_cited_claims(text), [("Fact", "2408.07413", 3)])

    def test_extract_json_fenced(self):
        self.assertEqual(extract_json('```json\n["a", "b"]\n```'), ["a", "b"])
        self.assertEqual(extract_json('Sure! {"supported": true}'), {"supported": True})
        self.assertEqual(
            extract_json('<think>Maybe {"supported": true}, no wait.</think>\n{"supported": false}'),
            {"supported": False},
        )
        self.assertIsNone(extract_json("no json here"))

    def test_quote_in_text(self):
        page = "Agentic verifi-\ncation reduces unsupported   claims in literature synthesis."
        self.assertTrue(quote_in_text("reduces unsupported claims in literature", page))
        self.assertFalse(quote_in_text("completely invented sentence about nothing", page))
        self.assertFalse(quote_in_text("too short", page))

    def test_normalize(self):
        self.assertEqual(normalize_text("A,  B!\nC"), "a b c")

    def test_parse_claims_strips_leading_section_headings(self):
        synthesized = (
            "**Retrieval Architecture**\n"
            "Dense retrieval improves recall by 14% [arXiv:2401.00001, стр. 2].\n\n"
            "**Verification Methods**\n"
            "Furthermore, page-level verification cuts hallucinations [arXiv:2401.00002, стр. 5].\n\n"
            "**Summary**\n"
            "Combining retrieval with verification yields reliable reviews."
        )
        claims = parse_cited_claims(synthesized)
        self.assertEqual(len(claims), 2)
        self.assertEqual(claims[0][0], "Dense retrieval improves recall by 14%")
        self.assertEqual(claims[1][0], "Furthermore, page-level verification cuts hallucinations")

    def test_parse_bool_strict(self):
        self.assertIs(parse_bool(True), True)
        self.assertIs(parse_bool(False), False)
        self.assertIs(parse_bool("true"), True)
        self.assertIs(parse_bool("FALSE"), False)
        self.assertIs(parse_bool("0"), False)
        self.assertIs(parse_bool("1"), True)
        self.assertIsNone(parse_bool("maybe"))
        self.assertIsNone(parse_bool(""))
        self.assertIsNone(parse_bool(None))

    def test_extract_json_skips_prose_bracket_ref(self):
        text = 'According to [1] and [2], the claim fails: {"supported": false, "quote": ""}'
        self.assertEqual(extract_json(text), {"supported": False, "quote": ""})
        self.assertEqual(extract_json('{"a": 1, "b": [2, 3,],}'), {"a": 1, "b": [2, 3]})

    def test_ask_handles_none_token_usage_and_4xx_no_retry(self):
        class _Resp:
            content = "ok"
            response_metadata = {"token_usage": None}
            usage_metadata = None

        class _OkLLM:
            def invoke(self, _msgs):
                return _Resp()

        out, tok = ask(_OkLLM(), "sys", "usr", sleep_sec=0)
        self.assertEqual(out, "ok")
        self.assertEqual(tok, 0)

        calls = [0]

        class _Err401(Exception):
            status_code = 401

        class _BadLLM:
            def invoke(self, _msgs):
                calls[0] += 1
                raise _Err401("Unauthorized")

        with self.assertRaises(_Err401):
            ask(_BadLLM(), "sys", "usr", sleep_sec=0)
        self.assertEqual(calls[0], 1, "401 не должен ретраиться 4 раза")


if __name__ == "__main__":
    unittest.main()
