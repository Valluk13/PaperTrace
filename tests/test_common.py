# Запуск: python -m unittest discover tests
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import (FallbackLLM, ask, enable_runtime_fallback, extract_json, format_claims,
                    get_llm, is_runtime_fallback_enabled, normalize_arxiv_id, normalize_text,
                    parse_bool, parse_cited_claims, parse_fallback_models, quote_in_text,
                    reset_model_cooldowns)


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

    def test_parse_fallback_models_dedup_and_clean(self):
        self.assertEqual(
            parse_fallback_models(" m2 , , m1, m3, m2 ", primary="m1"),
            ["m2", "m3"],
        )
        self.assertEqual(parse_fallback_models("", primary="m1"), [])

    def test_fallback_llm_failover_cooldown_and_auth_stop(self):
        reset_model_cooldowns()
        self.addCleanup(reset_model_cooldowns)

        class _Err503(Exception):
            status_code = 503

        class _Err401(Exception):
            status_code = 401

        class _Resp:
            def __init__(self, text):
                self.content = text
                self.usage_metadata = {"total_tokens": 12}
                self.response_metadata = {}

        log: list[str] = []

        class _Flaky:
            def __init__(self, name, fail_exc=None):
                self.name = name
                self.fail_exc = fail_exc

            def invoke(self, _msgs):
                log.append(self.name)
                if self.fail_exc is not None:
                    raise self.fail_exc
                return _Resp(f"from:{self.name}")

        c1 = _Flaky("qwen", _Err503("503"))
        c2 = _Flaky("llama", _Err503("503"))
        c3 = _Flaky("gemini", None)
        chain = FallbackLLM([("qwen", c1), ("llama", c2), ("gemini", c3)], cooldown_sec=60.0)

        # 1-й вызов: qwen (503) -> llama (503) -> gemini (OK)
        out1, tok1 = ask(chain, "sys", "usr", sleep_sec=0)
        self.assertEqual(out1, "from:gemini")
        self.assertEqual(tok1, 12)
        self.assertEqual(chain.model_name, "gemini")
        self.assertEqual(log, ["qwen", "llama", "gemini"])

        # 2-й вызов в окне cooldown: сразу идёт на gemini без повторных 503 на qwen/llama
        log.clear()
        out2, _ = ask(chain, "sys", "usr", sleep_sec=0)
        self.assertEqual(out2, "from:gemini")
        self.assertEqual(log, ["gemini"])

        # После сброса cooldown и восстановления qwen снова выбирается основная модель
        reset_model_cooldowns()
        c1.fail_exc = None
        log.clear()
        out3, _ = ask(chain, "sys", "usr", sleep_sec=0)
        self.assertEqual(out3, "from:qwen")
        self.assertEqual(log, ["qwen"])

        # Ошибка авторизации 401 НЕ переключает модели и не ретраится
        reset_model_cooldowns()
        c1.fail_exc = _Err401("bad key")
        log.clear()
        with self.assertRaises(_Err401):
            ask(chain, "sys", "usr", sleep_sec=0)
        self.assertEqual(log, ["qwen"])

        # Ошибка не-ASCII заголовка UnicodeEncodeError тоже останавливается сразу без перебора моделей
        reset_model_cooldowns()
        c1.fail_exc = UnicodeEncodeError("ascii", "Bearer ключ", 7, 11, "ordinal not in range(128)")
        log.clear()
        with self.assertRaises(UnicodeEncodeError):
            ask(chain, "sys", "usr", sleep_sec=0)
        self.assertEqual(log, ["qwen"])

    def test_runtime_fallback_opt_in_and_judges_never_fallback(self):
        from unittest.mock import patch

        prev = is_runtime_fallback_enabled()
        self.addCleanup(enable_runtime_fallback, prev)

        env = {
            "LLM_API_KEY": "test-key",
            "LLM_BASE_URL": "https://example.invalid/v1",
            "LLM_MODEL": "qwen/qwen-2.5-72b-instruct",
            "LLM_FALLBACK_MODELS": "meta-llama/llama-3.3-70b-instruct,google/gemini-2.5-flash-lite",
            "JUDGE_MODEL": "meta-llama/llama-3.3-70b-instruct",
        }
        with patch.dict(os.environ, env, clear=False):
            enable_runtime_fallback(False)
            self.assertNotIsInstance(get_llm("main"), FallbackLLM)
            self.assertNotIsInstance(get_llm("judge"), FallbackLLM)

            enable_runtime_fallback(True)
            main_llm = get_llm("main")
            self.assertIsInstance(main_llm, FallbackLLM)
            self.assertEqual([m for m, _ in main_llm.clients], [
                "qwen/qwen-2.5-72b-instruct",
                "meta-llama/llama-3.3-70b-instruct",
                "google/gemini-2.5-flash-lite",
            ])
            # Судьи НИКОГДА не используют фолбэк даже при включённом runtime fallback
            self.assertNotIsInstance(get_llm("judge"), FallbackLLM)


if __name__ == "__main__":
    unittest.main()
