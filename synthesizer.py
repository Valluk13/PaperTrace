# Файл: synthesizer.py
# Роль: Тимлид (КП3 — Агент-синтезатор финального обзора поверх подтверждённых тезисов)
#
# Принцип: агент получает ТОЛЬКО уже проверенные тезисы из writer_verifier_node.
# Он НЕ переписывает сами предложения (чтобы не сломать дословную проверяемость QUOTE_MIN=25
# и исключить галлюцинации), а группирует их по темам, задаёт порядок, добавляет короткие
# дискурсивные связки (<=6 слов) и 1-предложенный итог после последней цитаты.
# Детерминированный пост-валидатор проверяет 100% сохранность множества (arxiv_id, page)
# и самих тезисов; при любом нарушении срабатывает мгновенный fallback на format_claims.
#
# Запуск абляции на сохранённых обзорах:
#   python synthesizer.py --eval eval_results_v2.json --dry-run            # метрики до (0 ₽)
#   python synthesizer.py --eval eval_results_v2.json --limit 10           # абляция с/без

import argparse
import collections
import difflib
import json
import os
import re
import time
from typing import Any

from common import (
    CITE_RE,
    ask,
    extract_json,
    format_claims,
    get_llm,
    normalize_arxiv_id,
    parse_cited_claims,
    review_language,
)
from state import AgentState

DEDUP_SIM_THRESHOLD = 0.60
MAX_HEADING_WORDS = 8
MAX_TRANSITION_WORDS = 6
MAX_TAKEAWAY_WORDS = 45

_SKIP_PREFIXES = (
    "Запрос отклонён",
    "Недостаточно надёжных",
    "Ни одно утверждение",
)

_DIGIT_RE = re.compile(r"\d")
_ARXIV_WORD_RE = re.compile(r"arxiv", re.IGNORECASE)
_SENTENCE_END_RE = re.compile(r"[.!?]")
_HEADING_LINE_RE = re.compile(r"^\*\*[^*\n]{2,120}\*\*$")

SYNTH_SYSTEM = (
    "You organize ALREADY VERIFIED academic claims into a coherent, well-structured literature review. "
    "CRITICAL RULES:\n"
    "1. You MUST NOT invent any facts, numbers, dates, or citations.\n"
    "2. You MUST use EVERY claim index from 1 to N EXACTLY ONCE (no omissions, no duplicates).\n"
    "3. Group related claims into 2 to 4 thematic sections with short plain-text headings "
    "(3 to 7 words, no digits, no asterisks, no arXiv IDs).\n"
    "4. For each claim, you may add a short neutral discourse transition (0 to 4 words, e.g. 'Furthermore,', "
    "'Moreover,', 'Additionally,', 'Specifically,', 'Notably,'; avoid cross-paper claims not on the cited page; "
    "NO digits, NO arXiv IDs, NO periods/question/exclamation marks).\n"
    "5. Leave \"takeaway\" empty (\"\") so EVERY sentence in the final review remains strictly grounded in a verified PDF citation.\n"
    "Return ONLY JSON:\n"
    '{"sections": [{"heading": "...", "items": [{"index": 1, "transition": ""}]}], "takeaway": ""}'
)


def dedup_claims(
    claims: list[tuple[str, str, int]],
    threshold: float = DEDUP_SIM_THRESHOLD,
) -> list[tuple[str, str, int]]:
    """Убирает почти-дубликаты с той же (arxiv_id, page), сохраняя порядок.
    Закрывает артефакт склейки проходов 1 и 2, когда перефраз одного тезиса проходил мимо точного дедупа."""
    kept: list[tuple[str, str, int]] = []
    for text, aid, page in claims:
        norm_aid = normalize_arxiv_id(aid)
        low = text.strip().lower()
        is_dup = False
        for prev_text, prev_aid, prev_page in kept:
            if norm_aid == prev_aid and page == prev_page:
                if difflib.SequenceMatcher(None, low, prev_text.strip().lower()).ratio() >= threshold:
                    is_dup = True
                    break
        if not is_dup:
            kept.append((text.strip(), norm_aid, int(page)))
    return kept


def _claims_to_items(claims: list[tuple[str, str, int]]) -> list[dict[str, Any]]:
    return [{"text": t, "arxiv_id": aid, "page": pg} for t, aid, pg in claims]


def _clean_short_phrase(
    raw: Any,
    *,
    max_words: int,
    allow_sentence_end: bool = False,
    forbid_stars: bool = False,
) -> tuple[str, str]:
    """Проверяет заголовок/связку/резюме на отсутствие цифр, arXiv, звёздочек и превышения длины."""
    s = " ".join(str(raw or "").replace("\n", " ").split()).strip()
    if forbid_stars:
        s = s.strip("*").strip()
    if not s:
        return "", ""
    if forbid_stars and ("*" in s or not (2 <= len(s) <= 120)):
        return "", "недопустимые символы '*' или длина заголовка вне 2..120"
    if _ARXIV_WORD_RE.search(s):
        return "", "запрещённое упоминание arXiv вне тезиса"
    if _DIGIT_RE.search(s):
        return "", "запрещённые цифры вне проверенного тезиса"
    if not allow_sentence_end and _SENTENCE_END_RE.search(s):
        return "", "запрещён знак конца предложения внутри связки"
    if len(s.split()) > max_words:
        return "", f"превышен лимит слов ({len(s.split())} > {max_words})"
    return s, ""


def _join_transition(transition: str, claim_text: str) -> str:
    """Аккуратно соединяет связку и исходный тезис, не изменяя его слова."""
    t = transition.strip()
    c = claim_text.strip().rstrip(".")
    if not t:
        return c
    if not t.endswith((",", ":")):
        t = t + ","
    return f"{t} {c}"


def build_synthesized_text(
    claims: list[tuple[str, str, int]],
    plan: Any,
) -> tuple[str, bool, str]:
    """Собирает текст по JSON-плану и проверяет инварианты. Возвращает (text, ok, error_reason)."""
    if not isinstance(plan, dict):
        return "", False, "план не является JSON-объектом"
    sections = plan.get("sections")
    if not isinstance(sections, list) or not sections:
        return "", False, "пустой список sections"

    n = len(claims)
    seen_indices: list[int] = []
    blocks: list[str] = []

    for sec in sections:
        if not isinstance(sec, dict):
            return "", False, "элемент section не dict"
        heading, err = _clean_short_phrase(
            sec.get("heading"), max_words=MAX_HEADING_WORDS, forbid_stars=True
        )
        if err or not heading:
            return "", False, f"некорректный заголовок: {err or 'пусто'}"
        items = sec.get("items")
        if not isinstance(items, list) or not items:
            return "", False, f"пустая секция {heading!r}"

        sentences: list[str] = []
        for it in items:
            if not isinstance(it, dict):
                return "", False, "элемент items не dict"
            idx = it.get("index")
            if not isinstance(idx, int) or isinstance(idx, bool) or not (1 <= idx <= n):
                return "", False, f"неверный индекс тезиса: {idx!r}"
            seen_indices.append(idx)
            transition, terr = _clean_short_phrase(
                it.get("transition", ""),
                max_words=MAX_TRANSITION_WORDS,
                allow_sentence_end=False,
            )
            if terr:
                return "", False, f"некорректная связка у тезиса {idx}: {terr}"
            c_text, aid, page = claims[idx - 1]
            body = _join_transition(transition, c_text)
            sentences.append(f"{body} [arXiv:{normalize_arxiv_id(aid)}, стр. {page}].")

        blocks.append(f"**{heading}**\n" + " ".join(sentences))

    if len(seen_indices) != n or set(seen_indices) != set(range(1, n + 1)):
        return "", False, f"нарушено покрытие индексов: получено {seen_indices}, ожидалось 1..{n}"

    takeaway_raw = plan.get("takeaway", "")
    takeaway, kerr = _clean_short_phrase(
        takeaway_raw, max_words=MAX_TAKEAWAY_WORDS, allow_sentence_end=True
    )
    if kerr:
        return "", False, f"некорректный takeaway: {kerr}"
    if takeaway:
        if not takeaway.endswith("."):
            takeaway += "."
        blocks.append(f"**Summary**\n{takeaway}")

    synthesized = "\n\n".join(blocks)
    ok, verr = validate_synthesis(claims, synthesized)
    if not ok:
        return "", False, verr
    return synthesized, True, ""


def validate_synthesis(
    original_claims: list[tuple[str, str, int]],
    synthesized_text: str,
) -> tuple[bool, str]:
    """Детерминированный пост-валидатор: гарантирует 100% сохранность цитат и текстов тезисов."""
    parsed = parse_cited_claims(synthesized_text)
    if len(parsed) != len(original_claims):
        return False, f"число тезисов после парсинга {len(parsed)} != {len(original_claims)}"

    expected_mentions = len(original_claims) + sum(
        len(re.findall(r"arXiv\s*:", t, re.IGNORECASE)) for t, _, _ in original_claims
    )
    raw_mentions = len(re.findall(r"arXiv\s*:", synthesized_text, re.IGNORECASE))
    if raw_mentions != expected_mentions:
        return False, f"нераспознанные упоминания arXiv: {raw_mentions} != {expected_mentions}"

    orig_cites = collections.Counter((normalize_arxiv_id(a), int(p)) for _, a, p in original_claims)
    new_cites = collections.Counter((normalize_arxiv_id(a), int(p)) for _, a, p in parsed)
    if orig_cites != new_cites:
        return False, "несовпадение мультимножества (arxiv_id, page)"

    # Хвост после последней цитаты (если есть **Summary**) тоже не имеет права содержать цифр или arXiv
    cite_matches = list(CITE_RE.finditer(synthesized_text))
    if cite_matches:
        tail = synthesized_text[cite_matches[-1].end():].strip(" \n\t\r.")
        tail_body = re.sub(r"^\*\*[^*\n]{2,120}\*\*\s*\n*", "", tail).strip()
        if tail_body:
            _, terr = _clean_short_phrase(tail_body, max_words=MAX_TAKEAWAY_WORDS, allow_sentence_end=True)
            if terr:
                return False, f"нарушение в тексте после последней цитаты: {terr}"

    # Сортируем от длинных к коротким, чтобы короткий подстрочный тезис не украл слот длинного
    remaining = list(parsed)
    for orig_text, orig_aid, orig_page in sorted(
        original_claims, key=lambda c: len(c[0].strip().rstrip(".")), reverse=True
    ):
        needle = orig_text.strip().rstrip(".")
        norm_aid = normalize_arxiv_id(orig_aid)
        matched_idx = None
        for i, (p_text, p_aid, p_page) in enumerate(remaining):
            if p_aid == norm_aid and p_page == int(orig_page) and p_text.rstrip(".").endswith(needle):
                # Проверяем, что перед тезисом нет протекшего Markdown-заголовка
                prefix = p_text[: len(p_text.rstrip(".")) - len(needle)]
                if "**" in prefix:
                    continue
                matched_idx = i
                break
        if matched_idx is None:
            return False, f"исходный тезис не сохранился дословно: {needle[:60]!r}"
        remaining.pop(matched_idx)

    return True, ""


def coherence_metrics(text: str, *, dup_threshold: float = 0.60) -> dict[str, Any]:
    """Офлайн-метрики качества структуры текста для абляции «с синтезатором / без»."""
    claims = parse_cited_claims(text)
    near_dups = 0
    for i in range(len(claims)):
        for j in range(i + 1, len(claims)):
            if claims[i][1] == claims[j][1] and claims[i][2] == claims[j][2]:
                sim = difflib.SequenceMatcher(None, claims[i][0].lower(), claims[j][0].lower()).ratio()
                if sim >= dup_threshold:
                    near_dups += 1

    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    headings = [ln for ln in lines if _HEADING_LINE_RE.match(ln) and ln.lower() != "**summary**"]
    has_summary = any(ln.lower() == "**summary**" for ln in lines)

    connectors = (
        "in contrast", "similarly", "furthermore", "moreover", "building on",
        "additionally", "however", "complementing", "consequently", "meanwhile",
        "likewise", "beyond this", "extending this", "alongside", "relatedly",
        "specifically", "notably", "in addition", "in particular",
    )
    with_transition = 0
    for c_text, _, _ in claims:
        # Убираем возможный заголовок секции в начале первого тезиса
        body = c_text.splitlines()[-1].strip().lower()
        if any(body.startswith(conn) for conn in connectors):
            with_transition += 1

    raw_mentions = len(re.findall(r"arXiv\s*:", text or "", re.IGNORECASE))
    unique_papers = len({aid for _, aid, _ in claims})
    return {
        "claims": len(claims),
        "unique_papers": unique_papers,
        "near_duplicate_pairs": near_dups,
        "sections": len(headings),
        "has_summary": has_summary,
        "transition_ratio": round(with_transition / len(claims), 3) if claims else 0.0,
        "unparsed_citations": max(raw_mentions - len(claims), 0),
    }


def synthesize_review(
    llm,
    query: str,
    claims: list[tuple[str, str, int]],
    paper_titles: dict[str, str] | None = None,
) -> tuple[str, bool, int, str]:
    """Вызывает LLM для плана синтеза и валидирует результат.
    Возвращает (review_text, synthesis_used, tokens, reason)."""
    fallback = format_claims(_claims_to_items(claims))
    if llm is None or len(claims) < 2:
        return fallback, False, 0, "no_llm_or_too_few_claims"

    titles = paper_titles or {}
    numbered = []
    for i, (text, aid, page) in enumerate(claims, 1):
        t_hint = f" ({titles[aid][:70]})" if aid in titles else ""
        numbered.append(f"[{i}] {text} [arXiv:{aid}, стр. {page}]{t_hint}")

    user_prompt = (
        f"TOPIC: {query}\n"
        f"LANGUAGE: {review_language()}\n"
        f"VERIFIED CLAIMS (N={len(claims)}):\n" + "\n".join(numbered)
    )
    try:
        out, tokens = ask(llm, SYNTH_SYSTEM, user_prompt)
    except Exception as e:
        print(f"[Synthesizer] сбой LLM ({e!r}) — fallback на склейку тезисов")
        return fallback, False, 0, f"llm_error:{type(e).__name__}"

    plan = extract_json(out)
    text, ok, reason = build_synthesized_text(claims, plan)
    if not ok:
        print(f"[Synthesizer] пост-валидатор отклонил план ({reason}) — fallback на склейку тезисов")
        return fallback, False, tokens, reason
    return text, True, tokens, ""


def synthesizer_node(state: AgentState) -> dict[str, Any]:
    """Узел LangGraph (Тимлид): структурирует только подтверждённые тезисы без потерь цитат."""
    t0 = time.time()
    raw_final = state.get("final_review", "") or ""

    if not state.get("use_synthesizer", True):
        return {
            "verified_claims_text": raw_final,
            "synthesized_review": raw_final,
            "synthesis_used": False,
            "latency_sec": round(time.time() - t0, 3),
            "total_tokens": 0,
        }

    if not raw_final.strip() or raw_final.strip().startswith(_SKIP_PREFIXES):
        return {
            "verified_claims_text": raw_final,
            "synthesized_review": raw_final,
            "synthesis_used": False,
            "latency_sec": round(time.time() - t0, 3),
            "total_tokens": 0,
        }

    parsed = parse_cited_claims(raw_final)
    if not parsed:
        return {
            "verified_claims_text": raw_final,
            "synthesized_review": raw_final,
            "synthesis_used": False,
            "latency_sec": round(time.time() - t0, 3),
            "total_tokens": 0,
        }

    deduped = dedup_claims(parsed)
    removed = len(parsed) - len(deduped)
    if removed:
        print(f"[Synthesizer] удалено дублей-парафразов перед синтезом: {removed}")

    verified_flat = format_claims(_claims_to_items(deduped))
    if len(deduped) < 2:
        return {
            "verified_claims_text": verified_flat,
            "synthesized_review": verified_flat,
            "final_review": verified_flat,
            "synthesis_used": False,
            "latency_sec": round(time.time() - t0, 3),
            "total_tokens": 0,
        }

    paper_titles = {
        normalize_arxiv_id(p.arxiv_id): p.title
        for p in (state.get("found_papers", []) + state.get("reliable_papers", []))
    }
    llm = get_llm()
    text, used, tokens, reason = synthesize_review(llm, state["user_query"], deduped, paper_titles)
    status = "OK" if used else f"fallback ({reason})"
    print(f"[Synthesizer] {status}: тезисов {len(deduped)}, токенов {tokens}")
    return {
        "verified_claims_text": verified_flat,
        "synthesized_review": text,
        "final_review": text,
        "synthesis_used": used,
        "latency_sec": round(time.time() - t0, 3),
        "total_tokens": tokens,
    }


def _run_ablation(
    results_path: str,
    limit: int,
    dry_run: bool,
    out_path: str | None,
    dataset_path: str | None = None,
) -> None:
    """Абляция синтезатора на уже сохранённых обзорах режима C (без перегона пайплайна)."""
    with open(results_path, encoding="utf-8") as f:
        rows = json.load(f)
    queries_by_qid: dict[str, str] = {}
    ds = dataset_path or "eval_dataset_big.json"
    if ds and os.path.exists(ds):
        try:
            with open(ds, encoding="utf-8") as f:
                for item in json.load(f):
                    if isinstance(item, dict) and item.get("question_id") and item.get("user_query"):
                        queries_by_qid[str(item["question_id"])] = str(item["user_query"])
        except Exception:
            pass

    c_rows = [
        r for r in rows
        if r.get("mode") == "mode_c_papertrace"
        and r.get("status", "ok") == "ok"
        and (r.get("review_text") or "").strip()
        and not (r.get("review_text") or "").strip().startswith(_SKIP_PREFIXES)
    ]
    if limit > 0:
        c_rows = c_rows[:limit]

    llm = None if dry_run else get_llm()
    if not dry_run and llm is None:
        raise SystemExit("Не настроена LLM (заполните .env или запустите с --dry-run)")

    report: list[dict[str, Any]] = []
    tot_tokens = 0
    for r in c_rows:
        qid = r["question_id"]
        topic = queries_by_qid.get(qid, qid)
        raw = r["review_text"]
        before = coherence_metrics(raw)
        if dry_run:
            deduped = dedup_claims(parse_cited_claims(raw))
            after = coherence_metrics(format_claims(_claims_to_items(deduped)))
            used, tokens, reason = False, 0, "dry_run"
        else:
            deduped = dedup_claims(parse_cited_claims(raw))
            syn, used, tokens, reason = synthesize_review(llm, topic, deduped)
            after = coherence_metrics(syn)
            tot_tokens += tokens
        report.append({
            "question_id": qid,
            "before": before,
            "after": after,
            "synthesis_used": used,
            "tokens": tokens,
            "reason": reason,
        })

    n = len(report) or 1

    def avg(key: str, side: str) -> float:
        return sum(x[side][key] for x in report) / n
    print(f"\nАбляция синтезатора ({len(report)} тем из {results_path}, dry_run={dry_run}):")
    print(f"  дублей (ср./тему):   {avg('near_duplicate_pairs', 'before'):.2f} -> {avg('near_duplicate_pairs', 'after'):.2f}")
    print(f"  секций (ср./тему):   {avg('sections', 'before'):.2f} -> {avg('sections', 'after'):.2f}")
    print(f"  доля связок:         {avg('transition_ratio', 'before'):.2f} -> {avg('transition_ratio', 'after'):.2f}")
    print(f"  нераспозн. цитат:    {sum(x['before']['unparsed_citations'] for x in report)} -> {sum(x['after']['unparsed_citations'] for x in report)}")
    print(f"  успешный синтез:     {sum(1 for x in report if x['synthesis_used'])}/{len(report)}, токенов: {tot_tokens}")
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f"Сохранено: {out_path}")


def main() -> None:
    ap = argparse.ArgumentParser(description="PaperTrace: абляция агента-синтезатора")
    ap.add_argument("--eval", dest="results", default="eval_results_v2.json", help="файл прогона с review_text")
    ap.add_argument("--dataset", default="eval_dataset_big.json", help="датасет для сопоставления question_id -> user_query")
    ap.add_argument("--limit", type=int, default=10, help="сколько тем взять (0 = все)")
    ap.add_argument("--dry-run", action="store_true", help="только офлайн-метрики и дедуп, без LLM")
    ap.add_argument("--out", default=None, help="куда сохранить JSON отчёта абляции")
    args = ap.parse_args()
    _run_ablation(args.results, args.limit, args.dry_run, args.out, dataset_path=args.dataset)


if __name__ == "__main__":
    main()
