# Файл: mode_d.py
# Роль: Eval & QA Lead. Режим D — аудит готовых ответов внешних продуктов нашим проверщиком.
#
# Зачем: A/B/C меряют нашу систему. D отвечает на вопрос защиты «а что с готовыми продуктами —
# Deep Research, Perplexity, ChatGPT с веб-поиском?». Мы НЕ запускаем их сами (нужны аккаунты
# и ручное копирование), а берём уже полученные ответы текстом и прогоняем через ту же проверку
# ссылок: существует ли каждая названная статья и указывает ли ответ конкретную страницу.
#
# Стоимость: НОЛЬ токенов — LLM не вызывается вовсе. Только скачивание PDF с arXiv (бесплатно)
# и разбор текста. Судья здесь не нужен: внешние продукты не дают ни страниц, ни тезисов в нашем
# формате, поэтому claim_support_rate для D не определяется (в отчёте — «н/д»), а сравниваются
# существование ссылок и доля предложений с указанием страницы.
#
# Вход: mode_d_input.json — список ответов, собранных человеком:
#   [{"question_id": "q01", "product": "Perplexity", "answer_text": "..."}, ...]
#   question_id должен совпадать с темой из eval_dataset_big.json (иначе сравнение с A/B/C
#   теряет смысл), product — название внешнего продукта.
# Выход: mode_d_details.json — его читает make_report.py (строка D в таблице режимов).
#
# Запуск:  python mode_d.py [--input mode_d_input.json] [--out mode_d_details.json]

import argparse
import json
import os
import re
import sys
import time
from typing import Callable, Dict, List, Optional, Tuple

from arxiv_searcher import get_paper_pages
from common import normalize_arxiv_id, parse_cited_claims

# Внешние продукты цитируют по-разному: ссылкой на arXiv, голым id, doi или нумерованным
# маркером [1] со списком литературы в конце. Для существования ссылки важен только arXiv id —
# всё остальное считаем «цитата без проверяемого идентификатора» и пишем отдельно.
# Старый формат (cs/0112017) распознаётся только после «arXiv:» или в ссылке на arxiv.org: голый
# «docs/1234567» выглядит так же, а 404 по нему был бы записан продукту как выдуманная ссылка.
RE_ARXIV_URL = re.compile(r"arxiv\.org/(?:abs|pdf|html)/([0-9]{4}\.[0-9]{4,5}|[a-z\-]+/\d{7})", re.I)
RE_ARXIV_TAG = re.compile(r"arXiv\s*:\s*([0-9]{4}\.[0-9]{4,5}|[a-z\-]+/\d{7})", re.I)
RE_ARXIV_BARE = re.compile(r"(?<![\w./])([0-9]{4}\.[0-9]{4,5})(?![\w.])")
RE_NUM_REF = re.compile(r"\[\d{1,3}\]")
RE_PAGE = re.compile(r"(?:стр\.|с\.|page|pp?\.|pages)\s*\d{1,4}", re.I)
RE_SENTENCE = re.compile(r"[^.!?]+[.!?]+")

PLACEHOLDER = "<ВСТАВЬТЕ"


def extract_ids(text: str) -> List[str]:
    """arXiv id из ответа: ссылки, явные теги и голые id. Идём по формам (ссылки → теги → голые),
    дубли схлопываются; для метрик важен состав множества, а не порядок."""
    raw = RE_ARXIV_URL.findall(text) + RE_ARXIV_TAG.findall(text) + RE_ARXIV_BARE.findall(text)
    seen, out = set(), []
    for r in raw:
        i = normalize_arxiv_id(r)
        if i and i not in seen:
            seen.add(i)
            out.append(i)
    return out


def _mask_ids(text: str):
    """Точки внутри id, URL и сокращения «стр. 5» ломают разбивку на предложения, поэтому на
    время_SPLIT они заменяются маркером, а после — возвращаются на место."""
    masks: List[str] = []

    def repl(m):
        masks.append(m.group(0))
        return f"\x00{len(masks) - 1}\x00"

    out = RE_ARXIV_URL.sub(repl, text)
    out = RE_ARXIV_TAG.sub(repl, out)
    out = RE_ARXIV_BARE.sub(repl, out)
    out = RE_PAGE.sub(repl, out)
    return out, masks


def sentences(text: str) -> List[str]:
    masked, masks = _mask_ids(text or "")
    res = []
    for s in RE_SENTENCE.findall(masked):
        s = re.sub(r"\x00(\d+)\x00", lambda m: masks[int(m.group(1))], s).strip()
        if s:
            res.append(s)
    return res


def check_ids(ids: List[str], status: Dict[str, Optional[bool]]) -> None:
    """True — статья скачалась, False — arXiv подтвердил, что её нет, None — сеть легла
    (в знаменатель не идёт: сбой сети не должен выглядеть как выдуманная ссылка)."""
    for i in ids:
        if i in status:
            continue
        try:
            status[i] = bool(get_paper_pages(i))
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"[ModeD] {i}: не проверен (сеть/скачивание) — {e!r}")
            status[i] = None


def audit_answer(item: dict, status: Dict[str, Optional[bool]]) -> Optional[dict]:
    text = item.get("answer_text") or ""
    if not text.strip():
        print(f"[ModeD] {item.get('question_id')}/{item.get('product')}: пустой ответ — пропускаю")
        return None
    if PLACEHOLDER in text:
        print(f"[ModeD] {item.get('question_id')}/{item.get('product')}: текст-заглушка — пропускаю. "
              f"Вставьте настоящий ответ продукта.")
        return None
    ids = extract_ids(text)
    check_ids(ids, status)
    sents = sentences(text)
    citing = [s for s in sents if extract_ids(s) or RE_NUM_REF.search(s)]
    with_page = [s for s in citing if RE_PAGE.search(s)]
    checked = [i for i in ids if status.get(i) is not None]
    dead = [i for i in checked if status[i] is False]
    unknown = [i for i in ids if status.get(i) is None]
    return {
        "question_id": item.get("question_id"),
        "product": item.get("product") or "не указан",
        "chars": len(text),
        "sentences": len(sents),
        "sentences_citing": len(citing),
        "sentences_with_page": len(with_page),
        "ids": ids,
        "ids_checked": len(checked),
        "ids_dead": dead,
        "ids_unknown_network": unknown,
        "has_dead_link": bool(dead),
    }


def _aggregate_mode_d(per_answer: List[dict]) -> dict:
    by_prod_rows: Dict[str, List[dict]] = {}
    for row in per_answer:
        by_prod_rows.setdefault(str(row.get("product") or "не указан"), []).append(row)

    def _agg(rows: List[dict]) -> dict:
        scored = [r for r in rows if int(r.get("total_claims", 0)) > 0]
        if not scored:
            return {"answers": 0, "total_claims": 0,
                    "citation_existence_rate": 0.0, "claim_support_rate": 0.0, "page_accuracy_rate": 0.0,
                    "pooled_existence_rate": 0.0, "pooled_support_rate": 0.0, "pooled_page_rate": 0.0,
                    "page1_share": 0.0}
        n = len(scored)
        tot_c = sum(int(r["total_claims"]) for r in scored)
        p_exist = p_supp = p_page = p_den = p_page1 = 0
        for r in scored:
            for c in r.get("claim_checks") or []:
                if c.get("arxiv_unavailable"):
                    continue
                p_den += 1
                p_exist += int(bool(c.get("paper_found")))
                p_supp += int(bool(c.get("supported_anywhere")))
                p_page += int(bool(c.get("supported_on_cited_page")))
                p_page1 += int(int(c.get("claimed_page") or 0) == 1)
        div = p_den or 1
        return {
            "answers": n,
            "total_claims": tot_c,
            "citation_existence_rate": round(sum(float(r["citation_existence_rate"]) for r in scored) / n, 3),
            "claim_support_rate": round(sum(float(r["claim_support_rate"]) for r in scored) / n, 3),
            "page_accuracy_rate": round(sum(float(r["page_accuracy_rate"]) for r in scored) / n, 3),
            "pooled_existence_rate": round(p_exist / div, 3),
            "pooled_support_rate": round(p_supp / div, 3),
            "pooled_page_rate": round(p_page / div, 3),
            "page1_share": round(p_page1 / div, 3),
        }

    by_product = {prod: _agg(rows) for prod, rows in sorted(by_prod_rows.items())}
    overall = _agg(per_answer)
    return {"per_answer": per_answer, "by_product": by_product, "overall": overall}


def evaluate_mode_d_claims(
    items: List[dict],
    evaluate_fn: Callable[[List[Tuple[str, str, int]]], dict],
    *,
    existing_rows: Optional[List[dict]] = None,
    on_progress: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Поутвержденческая оценка ответов Mode D тем же судьёй/ансамблем, что и A/B/C.

    В mode_d_input.json 40 ответов (4 продукта × q01..q10) содержат явные цитаты вида
    [arXiv:ID, стр. N] и распарсиваются common.parse_cited_claims в 237 утверждений.
    """
    per_answer: List[dict] = list(existing_rows or [])
    done_keys = {(str(r.get("question_id") or ""), str(r.get("product") or "")) for r in per_answer}

    for item in items:
        if not isinstance(item, dict):
            continue
        text = (item.get("answer_text") or "").strip()
        if not text or PLACEHOLDER in text:
            continue
        qid = str(item.get("question_id") or "")
        prod = str(item.get("product") or "не указан")
        if (qid, prod) in done_keys:
            continue
        parsed = parse_cited_claims(text)
        if not parsed:
            continue
        try:
            m = evaluate_fn(parsed)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"[ModeD-Judge] {qid}/{prod}: сбой судьи ({type(e).__name__}: {e}) — пропускаю")
            continue
        row = {
            "question_id": qid,
            "product": prod,
            "total_claims": int(m.get("total_claims", 0)),
            "unavailable_claims": int(m.get("unavailable_claims", 0)),
            "citation_existence_rate": float(m.get("citation_existence_rate", 0.0)),
            "claim_support_rate": float(m.get("claim_support_rate", 0.0)),
            "page_accuracy_rate": float(m.get("page_accuracy_rate", 0.0)),
            "agreement_rate": m.get("agreement_rate"),
            "arbiter_calls": m.get("arbiter_calls", 0),
            "claim_checks": m.get("claims", []),
        }
        per_answer.append(row)
        done_keys.add((qid, prod))
        if on_progress is not None:
            on_progress(_aggregate_mode_d(per_answer))

    return _aggregate_mode_d(per_answer)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="mode_d_input.json")
    ap.add_argument("--out", default="mode_d_details.json")
    ap.add_argument("--judge", action="store_true",
                    help="запустить поутвержденческую проверку LLM-судьёй по всем цитатам mode_d_input.json")
    ap.add_argument("--ensemble", action="store_true",
                    help="использовать ансамбль судей (Judge1 + Judge2 + Arbiter) при --judge")
    ap.add_argument("--rule", choices=["strict", "semantic"], default="strict",
                    help="правило судьи при --judge (по умолчанию strict)")
    ap.add_argument("--judge-out", default="mode_d_judge_details.json",
                    help="куда сохранить результаты поутвержденческой проверки при --judge")
    ap.add_argument("--fresh", action="store_true",
                    help="игнорировать прошлый --judge-out и пересчитать заново")
    args = ap.parse_args()

    if not os.path.exists(args.input):
        sys.exit(f"Нет {args.input}. Соберите его вручную: список {{question_id, product, answer_text}} "
                 f"из ответов внешнего продукта на темы eval_dataset_big.json. Шаблон — "
                 f"mode_d_input.example.json. Режим D не запускает продукты сам и ничего не выдумывает: "
                 f"нет ответа человека — нет строки D в отчёте.")
    with open(args.input, encoding="utf-8") as f:
        items = json.load(f)
    if not isinstance(items, list):
        sys.exit(f"{args.input}: ожидается список объектов")

    if args.judge:
        import eval_benchmark as eb
        from common import get_llm
        eb._load_cache()
        judge1 = get_llm("judge")
        if judge1 is None:
            sys.exit("JUDGE_MODEL не настроен в .env — для --judge нужен независимый судья")
        if os.getenv("JUDGE_MODEL") in (None, "", os.getenv("LLM_MODEL")):
            sys.exit("ОСТАНОВ: JUDGE_MODEL не задан или совпадает с LLM_MODEL — судья не независим.")
        t0 = time.time()
        judge2 = None
        arbiter = None
        if args.ensemble:
            import judge_ensemble as je
            judge2 = get_llm("judge2")
            arbiter = get_llm("arbiter")

            def eval_fn(claims):
                return je.evaluate_claims_ensemble(claims, rule=args.rule, judge1=judge1, judge2=judge2, arbiter=arbiter)
        else:
            def eval_fn(claims):
                return eb.evaluate_claims(judge1, claims, rule=args.rule)

        ens_active = bool(args.ensemble and judge2 is not None)
        existing_rows: List[dict] = []
        if not args.fresh and os.path.exists(args.judge_out):
            try:
                with open(args.judge_out, encoding="utf-8") as f:
                    prev = json.load(f)
                if (isinstance(prev, dict) and prev.get("rule") == args.rule
                        and bool(prev.get("ensemble")) == ens_active):
                    existing_rows = list(prev.get("per_answer") or [])
                    if existing_rows:
                        print(f"[ModeD-Judge] возобновление: уже проверено {len(existing_rows)} ответов")
            except Exception as e:
                print(f"[ModeD-Judge] не удалось прочитать {args.judge_out}: {e!r}")

        def _make_payload(res_obj: dict) -> dict:
            return {
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "input_file": args.input,
                "rule": args.rule,
                "ensemble": ens_active,
                "judge_model": os.getenv("JUDGE_MODEL", ""),
                "judge2_model": os.getenv("JUDGE2_MODEL", "") if ens_active else "",
                "arbiter_model": os.getenv("ARBITER_MODEL", "") if (ens_active and arbiter is not None) else "",
                **res_obj,
            }

        def _flush_progress(res_obj: dict) -> None:
            eb._atomic_dump(args.judge_out, _make_payload(res_obj))

        try:
            res = evaluate_mode_d_claims(items, eval_fn, existing_rows=existing_rows, on_progress=_flush_progress)
        finally:
            eb._save_cache()
        eb._atomic_dump(args.judge_out, _make_payload(res))

        ov = res["overall"]
        print(f"\n[ModeD-Judge] ответов {ov['answers']}, утверждений {ov['total_claims']} | "
              f"время {time.time() - t0:.0f} с | правило={args.rule} | ensemble={ens_active}")
        for prod, st in res["by_product"].items():
            print(f"  {prod:20s}: n={st['answers']:2d}, claims={st['total_claims']:3d} | "
                  f"exist={st['citation_existence_rate']:.3f}, support={st['claim_support_rate']:.3f}, "
                  f"page={st['page_accuracy_rate']:.3f}, p1={st['page1_share']:.0%}")
        print(f"  {'ИТОГО (overall)':20s}: exist={ov['citation_existence_rate']:.3f}, "
              f"support={ov['claim_support_rate']:.3f}, page={ov['page_accuracy_rate']:.3f}, "
              f"p1={ov['page1_share']:.0%}")
        print(f"Сохранено: {args.judge_out}")
        return

    t0 = time.time()
    status: Dict[str, Optional[bool]] = {}
    per_answer = []
    for item in items:
        if not isinstance(item, dict):
            continue
        r = audit_answer(item, status)
        if r:
            per_answer.append(r)
            print(f"[ModeD] {r['question_id']}/{r['product']}: ссылок {len(r['ids'])} "
                  f"(мертвых {len(r['ids_dead'])}, не проверено {len(r['ids_unknown_network'])}), "
                  f"предложений с цитатой {r['sentences_citing']} из {r['sentences']}, "
                  f"с указанием страницы {r['sentences_with_page']}")

    if not per_answer:
        sys.exit(f"Ни одного настоящего ответа не найдено: все {len(items)} записей пустые или "
                 f"с текстом-заглушкой. Файл {args.out} не записан, чтобы make_report.py не принял "
                 f"пустой замер за данные.")

    checked = [i for i, v in status.items() if v is not None]
    exist = [i for i in checked if status[i]]
    citing = sum(a["sentences_citing"] for a in per_answer)
    with_page = sum(a["sentences_with_page"] for a in per_answer)
    dead_ans = sum(1 for a in per_answer if a["has_dead_link"])

    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "input_file": args.input,
                   "per_answer": per_answer, "id_status": status}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, args.out)

    print(f"\nОтветов: {len(per_answer)} из {len(items)}  |  время {time.time() - t0:.0f} с  |  токенов 0")
    if checked:
        print(f"Существование ссылок: {len(exist)}/{len(checked)} = {len(exist) / len(checked):.2f}"
              f"  (не проверено из-за сети: {len(status) - len(checked)})")
    if citing:
        print(f"Предложений с цитатой: {citing}, из них с указанием страницы: {with_page} "
              f"= {with_page / citing:.2f}")
    print(f"Ответов хотя бы с одной мертвой ссылкой: {dead_ans} из {len(per_answer)} "
          f"= {dead_ans / len(per_answer):.0%}")
    print(f"Сохранено: {args.out} — make_report.py подхватит его при следующем запуске.")


if __name__ == "__main__":
    main()
