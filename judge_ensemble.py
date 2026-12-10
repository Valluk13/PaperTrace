# Файл: judge_ensemble.py
# Роль: Eval & QA Lead (KP3 Multi-Judge Ensemble: Judge 1 + Judge 2 + Arbiter из 3 независимых семейств).
#
# Архитектура:
#   - Judge 1 (JUDGE_MODEL, например meta-llama/llama-3.3-70b-instruct) — канон v2, 100% переиспользует eval_cache.json
#   - Judge 2 (JUDGE2_MODEL, например google/gemini-2.5-flash-lite) — второе независимое семейство
#   - Arbiter (ARBITER_MODEL, например deepseek/deepseek-v4-pro-0813) — вызывается ТОЛЬКО при расхождении J1 != J2
#
# Запуск:
#   python judge_ensemble.py --eval eval_results_v2.json --limit 10 --out eval_results_ensemble_v2.json
#   python judge_ensemble.py --validate-csv judge_sample.csv

import argparse
import csv
import hashlib
import json
import os
import sys
import time
from typing import Dict, List, Optional, Tuple

import eval_benchmark as eb
from common import (
    MAX_PAGE_CHARS,
    ask,
    extract_json,
    get_llm,
    parse_bool,
    parse_cited_claims,
    quote_in_text,
)

_COMMON_ASK = ask
_ensemble_tokens = 0


def _ask_judge(llm, system: str, user: str) -> Tuple[str, int]:
    """Вызывает ask с JUDGE_SLEEP без двойного сна (LLM_SLEEP + JUDGE_SLEEP) и совместим с 3-аргументными моками."""
    pause = float(os.getenv("JUDGE_SLEEP", "0") or 0)
    if ask is _COMMON_ASK:
        return ask(llm, system, user, sleep_sec=pause)
    return ask(llm, system, user)


def _cache_key(model_name: str, rule: str, claim: str, page: str, prefix: str = "") -> str:
    if prefix:
        tag = f"{prefix}_{rule}{eb.QUOTE_MIN}" if rule == "strict" else f"{prefix}_{rule}"
        base = f"{model_name}|{tag}|{claim}|{page}"
    elif rule == "strict":
        base = f"{model_name}|strict{eb.QUOTE_MIN}|{claim}|{page}"
    else:
        base = f"{model_name}|{rule}|{claim}|{page}"
    return hashlib.sha1(base.encode()).hexdigest()


def judge_with_model(
    llm,
    model_name: str,
    claim: str,
    page_text: str,
    rule: str = "strict",
) -> Dict:
    """Оценивает тезис одной моделью-судьёй с общим кэшем eval_cache.json.

    Формат ключа полностью совпадает с eval_benchmark.judge_support, поэтому вызовы
    JUDGE_MODEL переиспользуют накопленный кэш v2 бесплатно (0 токенов).
    """
    global _ensemble_tokens
    rule = (rule or "strict").lower()
    system = eb.JUDGE_SYSTEM_SEMANTIC if rule == "semantic" else eb.JUDGE_SYSTEM
    page = page_text[:MAX_PAGE_CHARS]
    key = _cache_key(model_name, rule, claim, page)
    if key in eb._cache:
        entry = eb._cache[key]
        return {
            "supported": bool(entry.get("supported")),
            "llm_supported": bool(entry.get("llm_supported", entry.get("supported"))),
            "quote_found": bool(entry.get("quote_found", True)),
            "quote": str(entry.get("quote") or ""),
            "tokens": 0,
            "cached": True,
        }
    out, tok = _ask_judge(llm, system, f"CLAIM:\n{claim}\n\nPAGE TEXT:\n{page}")
    _ensemble_tokens += tok
    data = extract_json(out)
    parsed_ok = parse_bool(data.get("supported")) if isinstance(data, dict) else None
    if parsed_ok is None:
        print(f"[Ensemble/{model_name}] ответ не распарсился — вердикт false, в кэш не пишем")
        return {"supported": False, "llm_supported": False, "quote_found": False,
                "quote": "", "tokens": tok, "cached": False}
    llm_ok = parsed_ok
    quote = str(data.get("quote") or "")
    quote_found = quote_in_text(quote, page_text, min_len=eb.QUOTE_MIN) if rule == "strict" else True
    ok = llm_ok and quote_found
    eb._cache[key] = {
        "supported": ok,
        "llm_supported": llm_ok,
        "quote_found": quote_found,
        "quote": quote[:300],
        "rule": rule,
        "quote_min": eb.QUOTE_MIN if rule == "strict" else None,
    }
    eb._cache_mark_dirty()
    return {"supported": ok, "llm_supported": llm_ok, "quote_found": quote_found,
            "quote": quote, "tokens": tok, "cached": False}


def _call_arbiter(
    arbiter,
    arbiter_model: str,
    claim: str,
    page_text: str,
    rule: str,
) -> Dict:
    """Слепой независимый 3-й судья (без показа вердиктов/цитат J1 и J2 -> честное голосование 2 из 3)."""
    global _ensemble_tokens
    rule = (rule or "strict").lower()
    page = page_text[:MAX_PAGE_CHARS]
    key = _cache_key(arbiter_model, rule, claim, page, prefix="arbiter_blind")
    if key in eb._cache:
        entry = eb._cache[key]
        return {"supported": bool(entry.get("supported")), "tokens": 0, "cached": True}

    system = eb.JUDGE_SYSTEM_SEMANTIC if rule == "semantic" else eb.JUDGE_SYSTEM
    user = f"CLAIM:\n{claim}\n\nPAGE TEXT:\n{page}"
    out, tok = _ask_judge(arbiter, system, user)
    _ensemble_tokens += tok
    data = extract_json(out)
    parsed_ok = parse_bool(data.get("supported")) if isinstance(data, dict) else None
    if parsed_ok is None:
        print(f"[Ensemble/Arbiter/{arbiter_model}] ответ не распарсился — вердикт false")
        return {"supported": False, "tokens": tok, "cached": False}
    llm_ok = parsed_ok
    quote = str(data.get("quote") or "")
    quote_found = quote_in_text(quote, page_text, min_len=eb.QUOTE_MIN) if rule == "strict" else True
    ok = llm_ok and quote_found
    eb._cache[key] = {
        "supported": ok,
        "llm_supported": llm_ok,
        "quote_found": quote_found,
        "quote": quote[:300],
        "rule": f"arbiter_{rule}",
        "quote_min": eb.QUOTE_MIN if rule == "strict" else None,
    }
    eb._cache_mark_dirty()
    return {"supported": ok, "tokens": tok, "cached": False}


def ensemble_judge_support(
    claim: str,
    page_text: str,
    rule: str = "strict",
    *,
    judge1=None,
    judge2=None,
    arbiter=None,
    model1: str = "",
    model2: str = "",
    arbiter_model: str = "",
) -> Dict:
    """Ансамбль судей: J1 + J2, при расхождении вызывается слепой Arbiter (голосование 2 из 3).

    При отсутствии judge2 делает честный fallback на Judge 1 (arbiter_used=False, agreed=None).
    """
    m1 = model1 or os.getenv("JUDGE_MODEL") or "judge1"
    m2 = model2 or os.getenv("JUDGE2_MODEL") or "judge2"
    ma = arbiter_model or os.getenv("ARBITER_MODEL") or "arbiter"
    rule = (rule or "strict").lower()

    if judge1 is None:
        raise ValueError("judge1 is required for ensemble_judge_support")

    j1 = judge_with_model(judge1, m1, claim, page_text, rule=rule)
    tokens = j1["tokens"]

    if judge2 is None:
        return {
            "supported": j1["supported"],
            "judge1_supported": j1["supported"],
            "judge2_supported": None,
            "arbiter_used": False,
            "agreed": None,
            "tokens": tokens,
        }

    j2 = judge_with_model(judge2, m2, claim, page_text, rule=rule)
    tokens += j2["tokens"]

    if j1["supported"] == j2["supported"]:
        return {
            "supported": j1["supported"],
            "judge1_supported": j1["supported"],
            "judge2_supported": j2["supported"],
            "arbiter_used": False,
            "agreed": True,
            "tokens": tokens,
        }

    if arbiter is not None:
        arb = _call_arbiter(arbiter, ma, claim, page_text, rule)
        tokens += arb["tokens"]
        return {
            "supported": arb["supported"],
            "judge1_supported": j1["supported"],
            "judge2_supported": j2["supported"],
            "arbiter_used": True,
            "agreed": False,
            "tokens": tokens,
        }

    # Если арбитр не настроен — консервативный tie-break (False)
    return {
        "supported": False,
        "judge1_supported": j1["supported"],
        "judge2_supported": j2["supported"],
        "arbiter_used": False,
        "agreed": False,
        "tokens": tokens,
    }


def evaluate_claims_ensemble(
    claims: List[Tuple[str, str, int]],
    rule: str = "strict",
    *,
    judge1=None,
    judge2=None,
    arbiter=None,
    model1: str = "",
    model2: str = "",
    arbiter_model: str = "",
) -> Dict:
    """Аналог eval_benchmark.evaluate_claims, но с ансамблем судей и метриками согласия."""
    n = len(claims)
    exist = supported = page_ok = unavailable = 0
    j1_page_ok = j2_page_ok = 0
    page_checks = comparable_checks = agreed_checks = arbiter_calls = 0
    tokens = 0
    details: List[Dict] = []

    for text, arxiv_id, page in claims:
        row: Dict = {
            "claim_text": text, "source_arxiv_id": arxiv_id, "claimed_page": page,
            "paper_found": False, "arxiv_unavailable": False,
            "supported_on_cited_page": False, "supported_anywhere": False,
            "judge1_cited": None, "judge2_cited": None, "arbiter_used": False,
        }
        try:
            pages = eb.pages_of(arxiv_id)
        except Exception as e:
            print(f"[Ensemble] {arxiv_id}: arXiv недоступен — {e!r}")
            unavailable += 1
            row["arxiv_unavailable"] = True
            row["unavailable_reason"] = repr(e)[:160]
            details.append(row)
            continue
        if not pages:
            details.append(row)
            continue
        exist += 1
        row["paper_found"] = True
        cited = pages.get(page)
        if cited:
            res = ensemble_judge_support(
                text, cited, rule=rule,
                judge1=judge1, judge2=judge2, arbiter=arbiter,
                model1=model1, model2=model2, arbiter_model=arbiter_model,
            )
            tokens += res["tokens"]
            page_checks += 1
            if res["agreed"] is not None:
                comparable_checks += 1
                if res["agreed"]:
                    agreed_checks += 1
            if res["arbiter_used"]:
                arbiter_calls += 1
            row["judge1_cited"] = res["judge1_supported"]
            row["judge2_cited"] = res["judge2_supported"]
            row["arbiter_used"] = res["arbiter_used"]
            if res["judge1_supported"]:
                j1_page_ok += 1
            if res["judge2_supported"]:
                j2_page_ok += 1
            if res["supported"]:
                supported += 1
                page_ok += 1
                row["supported_on_cited_page"] = True
                row["supported_anywhere"] = True
                details.append(row)
                continue

        for num in eb.rank_pages_by_overlap(text, pages, exclude=page):
            res = ensemble_judge_support(
                text, pages[num], rule=rule,
                judge1=judge1, judge2=judge2, arbiter=arbiter,
                model1=model1, model2=model2, arbiter_model=arbiter_model,
            )
            tokens += res["tokens"]
            page_checks += 1
            if res["agreed"] is not None:
                comparable_checks += 1
                if res["agreed"]:
                    agreed_checks += 1
            if res["arbiter_used"]:
                arbiter_calls += 1
                row["arbiter_used"] = True
            if res["supported"]:
                supported += 1
                row["supported_anywhere"] = True
                row["supported_on_other_page"] = num
                break
        details.append(row)

    div = (n - unavailable) or 1
    return {
        "total_claims": n - unavailable,
        "unavailable_claims": unavailable,
        "citation_existence_rate": round(exist / div, 3),
        "claim_support_rate": round(supported / div, 3),
        "page_accuracy_rate": round(page_ok / div, 3),
        "judge1_page_accuracy": round(j1_page_ok / div, 3),
        "judge2_page_accuracy": round(j2_page_ok / div, 3) if judge2 is not None else None,
        "agreement_rate": round(agreed_checks / comparable_checks, 3) if comparable_checks else None,
        "comparable_checks": comparable_checks,
        "agreed_checks": agreed_checks,
        "arbiter_calls": arbiter_calls,
        "page_checks": page_checks,
        "tokens": tokens,
        "claims": details,
    }


def _build_eval_summary(
    eval_path: str,
    rule: str,
    qids: List[str],
    out_cells: List[Dict],
    judge2_present: bool,
    arbiter_present: bool,
) -> Dict:
    tot_checks = sum(int(r.get("page_checks", 0)) for r in out_cells)
    tot_comp = sum(int(r.get("comparable_checks", 0)) for r in out_cells)
    tot_agreed = sum(int(r.get("agreed_checks", 0)) for r in out_cells)
    tot_arb = sum(int(r.get("arbiter_calls", 0)) for r in out_cells)
    return {
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source_file": eval_path,
        "rule": rule,
        "judge1_model": os.getenv("JUDGE_MODEL", ""),
        "judge2_model": os.getenv("JUDGE2_MODEL", "") if judge2_present else "",
        "arbiter_model": os.getenv("ARBITER_MODEL", "") if arbiter_present else "",
        "topics": qids,
        "page_checks": tot_checks,
        "comparable_checks": tot_comp,
        "agreement_rate": round(tot_agreed / tot_comp, 3) if tot_comp else None,
        "arbiter_calls": tot_arb,
        "arbiter_rate": round(tot_arb / tot_comp, 3) if tot_comp else None,
        "tokens": _ensemble_tokens,
        "cells": out_cells,
    }


def run_eval_file(
    eval_path: str,
    out_path: str,
    modes: List[str],
    limit: Optional[int],
    rule: str,
    judge1,
    judge2,
    arbiter,
    fresh: bool = False,
) -> Dict:
    with open(eval_path, encoding="utf-8") as f:
        cells = json.load(f)

    allowed_modes = {eb.MODE_NAMES.get(m, m) for m in modes}
    qids = sorted({
        c["question_id"] for c in cells
        if c.get("mode") in allowed_modes
        and c.get("status", "ok") == "ok"
        and c.get("review_text")
        and parse_cited_claims(c["review_text"])
    })
    if limit is not None and limit > 0:
        qids = qids[:limit]
    qid_set = set(qids)

    out_cells: List[Dict] = []
    done_keys = set()
    if not fresh and os.path.exists(out_path):
        try:
            with open(out_path, encoding="utf-8") as f:
                prev = json.load(f)
            if isinstance(prev, dict) and prev.get("rule") == rule and prev.get("source_file") == eval_path:
                out_cells = list(prev.get("cells") or [])
                done_keys = {(r["question_id"], r["mode"]) for r in out_cells}
                if done_keys:
                    print(f"[Ensemble] возобновление: уже готово {len(done_keys)} ячеек (--fresh — с нуля)")
        except Exception as e:
            print(f"[Ensemble] не удалось прочитать прошлый {out_path}: {e!r}")

    try:
        for c in cells:
            if c.get("mode") not in allowed_modes or c.get("question_id") not in qid_set:
                continue
            if c.get("status", "ok") != "ok" or not c.get("review_text"):
                continue
            key = (c["question_id"], c["mode"])
            if key in done_keys:
                continue
            parsed = parse_cited_claims(c["review_text"])
            if not parsed:
                continue
            try:
                m = evaluate_claims_ensemble(
                    parsed, rule=rule, judge1=judge1, judge2=judge2, arbiter=arbiter,
                )
            except KeyboardInterrupt:
                raise
            except Exception as e:
                print(f"[Ensemble] {c['question_id']} {c['mode']} сбой ({type(e).__name__}: {e}) — пропускаю")
                continue
            row = {
                "question_id": c["question_id"],
                "mode": c["mode"],
                "total_claims": m["total_claims"],
                "citation_existence_rate": m["citation_existence_rate"],
                "claim_support_rate": m["claim_support_rate"],
                "page_accuracy_rate": m["page_accuracy_rate"],
                "judge1_page_accuracy": m["judge1_page_accuracy"],
                "judge2_page_accuracy": m["judge2_page_accuracy"],
                "agreement_rate": m["agreement_rate"],
                "page_checks": m["page_checks"],
                "comparable_checks": m["comparable_checks"],
                "agreed_checks": m["agreed_checks"],
                "arbiter_calls": m["arbiter_calls"],
                "claim_checks": m["claims"],
            }
            out_cells.append(row)
            done_keys.add(key)
            summary = _build_eval_summary(eval_path, rule, qids, out_cells, judge2 is not None, arbiter is not None)
            eb._atomic_dump(out_path, summary)
            print(f"[Ensemble] {c['question_id']} {c['mode']}: page={m['page_accuracy_rate']:.3f} "
                  f"(J1={m['judge1_page_accuracy']:.3f}, J2={m['judge2_page_accuracy']}) "
                  f"agree={m['agreement_rate']} arbiter={m['arbiter_calls']}")
    finally:
        eb._save_cache()

    summary = _build_eval_summary(eval_path, rule, qids, out_cells, judge2 is not None, arbiter is not None)
    eb._atomic_dump(out_path, summary)
    print(f"\n[Ensemble] сохранено: {out_path} ({len(out_cells)} ячеек, agree={summary['agreement_rate']}, "
          f"arbiter={summary['arbiter_calls']}/{summary['comparable_checks']}, токенов={_ensemble_tokens})")
    return summary


def _write_csv_safe(csv_path: str, fieldnames: List[str], rows: List[Dict], write_enc: str) -> None:
    import io
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fieldnames, restval="", extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    text = buf.getvalue()
    if write_enc == "utf-8-sig":
        text = "\ufeff" + text
    eb._safe_write(csv_path, text)


def validate_csv(csv_path: str, rule: str, judge1, judge2, arbiter) -> int:
    """Дописывает ensemble_judge1_supported, judge2_supported, ensemble_supported, arbiter_used в CSV."""
    if not os.path.exists(csv_path):
        sys.exit(f"Файл не найден: {csv_path}")
    with open(csv_path, "rb") as fb:
        has_bom = fb.read(3) == b"\xef\xbb\xbf"
    write_enc = "utf-8-sig" if has_bom else "utf-8"
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)
    for col in ("ensemble_judge1_supported", "judge2_supported", "ensemble_supported", "arbiter_used", "ensemble_rule"):
        if col not in fieldnames:
            fieldnames.append(col)

    updated = 0
    dirty = False
    try:
        for i, r in enumerate(rows, 1):
            page = r.get("page_text") or ""  # сырой текст без .strip(): SHA-1 совпадает с eval_cache.json
            if not page.strip():
                continue
            if (r.get("ensemble_supported") or "").strip():
                continue
            try:
                res = ensemble_judge_support(
                    r.get("claim_text") or "", page, rule=rule,
                    judge1=judge1, judge2=judge2, arbiter=arbiter,
                )
            except KeyboardInterrupt:
                raise
            except Exception as e:
                print(f"[Ensemble-CSV] строка {i}: сбой ({type(e).__name__}: {e}) — пропускаю")
                continue
            r["ensemble_judge1_supported"] = str(res["judge1_supported"])
            r["judge2_supported"] = "" if res["judge2_supported"] is None else str(res["judge2_supported"])
            r["ensemble_supported"] = str(res["supported"])
            r["arbiter_used"] = str(res["arbiter_used"])
            r["ensemble_rule"] = rule
            updated += 1
            dirty = True
            if updated % 10 == 0:
                _write_csv_safe(csv_path, fieldnames, rows, write_enc)
                dirty = False
    finally:
        if dirty:
            _write_csv_safe(csv_path, fieldnames, rows, write_enc)
        eb._save_cache()
    print(f"[Ensemble-CSV] обновлено {updated} из {len(rows)} строк в {csv_path} (токенов={_ensemble_tokens})")
    return updated


def main() -> int:
    ap = argparse.ArgumentParser(description="PaperTrace KP3 Multi-Judge Ensemble (Judge1 + Judge2 + Blind Arbiter)")
    ap.add_argument("--eval", dest="eval_file", default=None,
                    help="пересудить сохранённый eval_results_*.json ансамблем (0 токенов писателя)")
    ap.add_argument("--modes", nargs="+", default=["b", "c"], help="какие режимы пересудить (по умолчанию b c)")
    ap.add_argument("--limit", type=int, default=None, help="ограничить число тем (например 10)")
    ap.add_argument("--rule", choices=["strict", "semantic"], default="strict")
    ap.add_argument("--out", default=None,
                    help="выходной JSON для --eval (по умолчанию выводится из суффикса --eval)")
    ap.add_argument("--fresh", action="store_true", help="игнорировать прошлый --out и пересчитать заново")
    ap.add_argument("--validate-csv", dest="validate_csv", default=None,
                    help="дописать judge2_supported/ensemble_supported/arbiter_used в CSV выборки")
    args = ap.parse_args()

    if not args.eval_file and not args.validate_csv:
        ap.error("Укажите --eval <json> или --validate-csv <csv>")

    eb._load_cache()
    judge1 = get_llm("judge")
    if judge1 is None:
        sys.exit("JUDGE_MODEL не настроен в .env")
    llm_m = (os.getenv("LLM_MODEL") or "").strip()
    j1_m = (os.getenv("JUDGE_MODEL") or "").strip()
    j2_m = (os.getenv("JUDGE2_MODEL") or "").strip()
    arb_m = (os.getenv("ARBITER_MODEL") or "").strip()
    if llm_m and j1_m == llm_m:
        sys.exit(f"ОСТАНОВ: JUDGE_MODEL совпадает с LLM_MODEL ({j1_m}) — судья не независим.")
    if j2_m and j2_m in (j1_m, llm_m):
        sys.exit(f"ОСТАНОВ: JUDGE2_MODEL ({j2_m}) должен отличаться от JUDGE_MODEL и LLM_MODEL.")
    if arb_m and arb_m in (j1_m, j2_m, llm_m):
        sys.exit(f"ОСТАНОВ: ARBITER_MODEL ({arb_m}) должен отличаться от LLM/JUDGE/JUDGE2.")

    judge2 = get_llm("judge2")
    arbiter = get_llm("arbiter")
    if judge2 is None:
        print("[Ensemble] ВНИМАНИЕ: JUDGE2_MODEL не задан — работаю в fallback-режиме одного Judge 1")
    if arbiter is None and judge2 is not None:
        print("[Ensemble] ВНИМАНИЕ: ARBITER_MODEL не задан — расхождения J1!=J2 будут разрешаться консервативно (False)")

    if args.eval_file:
        out_path = args.out or f"eval_results_ensemble{eb._results_suffix(args.eval_file)}.json"
        run_eval_file(args.eval_file, out_path, args.modes, args.limit, args.rule,
                      judge1, judge2, arbiter, fresh=args.fresh)
    if args.validate_csv:
        validate_csv(args.validate_csv, args.rule, judge1, judge2, arbiter)
    return 0


if __name__ == "__main__":
    sys.exit(main())
