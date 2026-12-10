# Файл: judge_sample.py
# Роль: Eval & QA Lead. Задача 1 брифа 06–07.11: выборка утверждений для ручной валидации судьи.
# Запуск: python judge_sample.py             (20–30 мин, ~15–25 ₽: полный пайплайн режима C + по одному
#                                             вызову судьи на каждое утверждение; вердикты судьи падают
#                                             в общий кэш eval_cache.json)
#       python judge_sample.py --semantic    (досчитывает колонку semantic_supported по уже собранному
#                                             CSV: пайплайн не запускается, платны только ~51 вызов
#                                             судьи, ~2–3 мин)
#
# Что делает: прогоняет темы через полный пайплайн, собирает утверждения вместе с текстом указанной
# страницы и пишет judge_sample.csv. Колонки rater1..rater4 заполняют четыре независимых разметчика
# (внешние LLM разных производителей) вслепую, по judge_labeling_kit.md;
# final_label считает judge_validation.py как большинство (≥3 из 4). Дальше:
#   python judge_validation.py  ->  judge_validation.md (accuracy судьи, каппа разметчиков, разбор ошибок)
# Прогон возобновляется после сбоя с места остановки (state в judge_sample_raw.json) — уже собранные
# темы повторно не оплачиваются. Если строк меньше 50, подключаются темы из TOPICS_EXTRA.
#
# Почему три столбца вердиктов (в брифе был один):
#   judge_supported    — вердикт СУДЬИ МЕТРИК (JUDGE_MODEL = llama-3.3-70b) через judge_support() из
#                        eval_benchmark.py, строгое правило (дословная цитата обязательна). Именно он
#                        считает claim_support_rate в таблице A/B/C — его и валидируем.
#   semantic_supported — тот же судья, то же утверждение и тот же текст страницы, но правило без
#                        требования цитаты. Нужен, чтобы сравнить с человеком ОБА правила: строгое
#                        совпадает с правилом верификатора режима C, семантическое — нет (см. отчёт,
#                        проверка на круговость). Досчитывается отдельно: python judge_sample.py --semantic.
#   pipeline_supported — вердикт верификатора внутри графа (c.is_supported, основная модель qwen).
#                        Оставлен для полноты: это другая модель, его согласие с человеком считаем отдельно.
# Человек и судья читают ОДИНАКОВЫЙ текст — первые MAX_PAGE_CHARS символов заявленной страницы,
# чтобы расхождение не объяснялось усечением.
# Строки, где текст страницы пустой (статьи/страницы нет), в выборку не попадают — сравнивать
# человека и судью не на чем; они считаются отдельно и видны в логе.

import argparse
import csv
import json
import os
import sys

import eval_benchmark
from agent_graph import run_pipeline
from common import MAX_PAGE_CHARS, get_llm
from eval_benchmark import _load_cache, judge_support, pages_of

CSV_PATH = "judge_sample.csv"
RAW_PATH = "judge_sample_raw.json"      # сырая выгрузка: CSV можно пересобрать без нового платного прогона
MAX_ROWS = 50                           # бриф: «возьми первые 50 строк» — лишние темы не оплачиваем
SEMANTIC_COL = "semantic_supported"

TOPICS = [
    "Mitigating hallucination in LLM-based literature review",
    "Evaluating RAG systems with LLM-as-a-judge",
    "Retrieval augmented generation for scientific literature review",
    "Survey on hallucination in large language models",
    "Speculative decoding for large language model inference",
    "Direct preference optimization for language model alignment",
]

# Подключаются автоматически, если после TOPICS собрано меньше MAX_ROWS строк
# (бриф: «возьми первые 50 строк»); формулировки — из eval_dataset_big.json.
TOPICS_EXTRA = [
    "Defending autonomous LLM agents against indirect prompt injection",
    "Multi-agent collaboration for complex reasoning tasks in LangGraph",
    "Self-correction and reflection mechanisms in Agentic AI",
    "GraphRAG versus standard semantic search for document question answering",
    "Cost-effective tool use and API routing in large language models",
]

FIELDS = ["claim_text", "arxiv_id", "page", "judge_supported", "pipeline_supported",
          "page_text", "rater1", "rater2", "rater3", "rater4", "final_label", SEMANTIC_COL]


def write_csv(rows, path=CSV_PATH, fieldnames=None, encoding="utf-8"):
    # restval: строки из старого RAW собраны до появления колонки semantic_supported.
    # extrasaction: в CSV могла прийти лишняя колонка — терять её молча не надо, но и падать нельзя.
    cols = list(fieldnames) if fieldnames else list(FIELDS)
    with open(path, "w", newline="", encoding=encoding) as f:
        w = csv.DictWriter(f, fieldnames=cols, restval="", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def load_previous():
    """Строки прошлых запусков из RAW, чтобы не платить второй раз за те же темы.
    Старый формат RAW (просто список строк до появления resume) считается
    полностью обработанным по TOPICS."""
    if not os.path.exists(RAW_PATH):
        return [], []
    try:
        data = json.load(open(RAW_PATH, encoding="utf-8"))
    except Exception as e:
        print(f"[Sample] ВНИМАНИЕ: {RAW_PATH} повреждён ({e!r}) — начинаю с чистого листа")
        return [], []
    if isinstance(data, list):
        return list(TOPICS), data
    return data.get("processed_topics", []), data.get("rows", [])


def save_state(processed, rows):
    with open(RAW_PATH, "w", encoding="utf-8") as f:
        json.dump({"processed_topics": processed, "rows": rows}, f, ensure_ascii=False, indent=2)


def main():
    judge = get_llm("judge")
    if judge is None:
        sys.exit("Не настроен судья: заполните JUDGE_MODEL (и при необходимости JUDGE_API_KEY) в .env")
    _load_cache()

    processed, rows = load_previous()
    all_topics = TOPICS + TOPICS_EXTRA
    dropped_no_page = dropped_net = 0
    graph_tokens = 0
    for i, topic in enumerate(all_topics, 1):
        if topic in processed:
            print(f"\n=== Тема {i}/{len(all_topics)} уже собрана ранее — пропускаю: {topic} ===")
            continue
        if len(rows) >= MAX_ROWS:
            print(f"\n[Sample] уже собрано {len(rows)} строк (>= {MAX_ROWS}) — "
                  f"темы {i}..{len(all_topics)} не запускаем, экономим общий ключ")
            break
        print(f"\n=== Тема {i}/{len(all_topics)}: {topic} ===")
        st = run_pipeline(topic, use_reliability_filter=True, use_verifier=True)
        claims = st.get("claims", [])
        graph_tokens += int(st.get("total_tokens", 0))
        print(f"[Sample] утверждений после верификатора: {len(claims)}")
        for c in claims:
            try:
                pages = pages_of(c.source_arxiv_id)
            except Exception as e:      # сеть легла — не «статьи нет», строку пропускаем честно
                print(f"[Sample] {c.source_arxiv_id}: arXiv недоступен, строка пропущена: {e!r}")
                dropped_net += 1
                continue
            page_text = (pages or {}).get(c.claimed_page, "")
            if not page_text:
                dropped_no_page += 1
                continue
            page_text = page_text[:MAX_PAGE_CHARS]
            rows.append({
                "claim_text": c.claim_text,
                "arxiv_id": c.source_arxiv_id,
                "page": c.claimed_page,
                "judge_supported": judge_support(judge, c.claim_text, page_text),
                "pipeline_supported": c.is_supported,
                "page_text": page_text,
                "rater1": "", "rater2": "", "rater3": "", "rater4": "", "final_label": "",
            })
        # Пишем после каждой темы: процесс умрёт — потеряна одна тема, а не весь прогон,
        # и перезапуск продолжит с места остановки, а не с нуля.
        processed.append(topic)
        save_state(processed, rows)
        write_csv(rows)
        print(f"[Sample] всего строк: {len(rows)} (пропущено: страниц нет {dropped_no_page}, сеть {dropped_net})")

    write_csv(rows)
    eval_benchmark._save_cache()
    print(f"\nГотово: {len(rows)} строк в {CSV_PATH}")
    if rows and len(rows) < MAX_ROWS:
        print(f"ВНИМАНИЕ: строк меньше {MAX_ROWS}. Добавьте темы в TOPICS_EXTRA и перезапустите — "
              f"оплатите только новые темы.")
    print(f"Токены: граф+писатель за этот запуск {graph_tokens}, судья всего "
          f"{eval_benchmark._judge_tokens} (судья = JUDGE_MODEL={os.getenv('JUDGE_MODEL')})")


def main_semantic(csv_path: str = CSV_PATH):
    """Досчитывает колонку semantic_supported по уже собранному CSV, сохраняя все существующие колонки и BOM.

    Судья читает ровно тот же обрезанный текст страницы, что лежит в CSV и что читает человек, поэтому
    оба правила сравниваются с разметкой на одинаковом входе. Пайплайн и писатель не вызываются: платны
    только судейские вызовы, а уже посчитанные берются из eval_cache.json."""
    if not os.path.exists(csv_path):
        sys.exit(f"Нет {csv_path} — сначала соберите выборку: python judge_sample.py")
    judge = get_llm("judge")
    if judge is None:
        sys.exit("Не настроен судья: заполните JUDGE_MODEL (и при необходимости JUDGE_API_KEY) в .env")
    _load_cache()
    with open(csv_path, "rb") as fb:
        has_bom = fb.read(3) == b"\xef\xbb\xbf"
    write_enc = "utf-8-sig" if has_bom else "utf-8"
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or FIELDS)
        rows = list(reader)
    if SEMANTIC_COL not in fieldnames:
        fieldnames.append(SEMANTIC_COL)
    todo = [r for r in rows if not (r.get(SEMANTIC_COL) or "").strip()]
    print(f"[Sample-semantic] {csv_path}: строк {len(rows)}, досчитать {len(todo)}", flush=True)
    dirty = False
    try:
        for i, r in enumerate(todo, 1):
            page = str(r.get("page_text") or "")
            if not page.strip():
                print(f"[Sample-semantic] строка {i}: пустой текст страницы — вердикт не считаем", flush=True)
                r[SEMANTIC_COL] = ""
                continue
            r[SEMANTIC_COL] = str(judge_support(judge, r["claim_text"], page, "semantic"))
            dirty = True
            if i % 10 == 0:
                write_csv(rows, csv_path + ".tmp", fieldnames=fieldnames, encoding=write_enc)
                os.replace(csv_path + ".tmp", csv_path)
                dirty = False
                print(f"[Sample-semantic] {i}/{len(todo)} — CSV перезаписан, "
                      f"токенов судьи {eval_benchmark._judge_tokens}", flush=True)
    finally:
        if dirty:
            write_csv(rows, csv_path + ".tmp", fieldnames=fieldnames, encoding=write_enc)
            os.replace(csv_path + ".tmp", csv_path)
        eval_benchmark._save_cache()

    filled = sum(1 for r in rows if (r.get(SEMANTIC_COL) or "").strip())
    sem_yes = sum(1 for r in rows if (r.get(SEMANTIC_COL) or "").strip().lower() == "true")
    strict_yes = sum(1 for r in rows if str(r.get("judge_supported") or "").strip().lower() == "true")
    print(f"\nГотово: {csv_path}, колонка {SEMANTIC_COL} заполнена в {filled} из {len(rows)} строк")
    print(f"Строгое правило: «да» у {strict_yes}/{len(rows)}; семантическое: «да» у {sem_yes}/{filled}")
    print(f"Токенов судьи за этот проход {eval_benchmark._judge_tokens}, "
          f"вердиктов в кэше {len(eval_benchmark._cache)}")
    print("Дальше: люди заполняют human_rater1 / human_rater2 / human_final, затем python judge_validation.py")


HUMAN_KIT_FIELDS = [
    "row_id", "source_mode", "question_id", "claim_text", "arxiv_id", "page", "page_text",
    "human_rater1", "human_rater2", "human_final", "comment",
    "judge_supported", "semantic_supported", "pipeline_supported",
    "judge2_supported", "ensemble_supported", "arbiter_used",
]

BLIND_KIT_FIELDS = [
    "row_id", "source_mode", "question_id", "claim_text", "arxiv_id", "page", "page_text",
    "human_rater1", "human_rater2", "human_final", "comment",
]


def _has_human_labels(csv_path: str) -> bool:
    if not os.path.exists(csv_path):
        return False
    try:
        with open(csv_path, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                if any((r.get(k) or "").strip() for k in ("human_rater1", "human_rater2", "human_final")):
                    return True
    except Exception:
        return False
    return False


def export_blind_kit(src_csv: str, out_csv: str) -> int:
    """Экспортирует слепую копию human-kit БЕЗ колонок вердиктов LLM-судей (исключает confirmation bias)."""
    if not os.path.exists(src_csv):
        sys.exit(f"Файл не найден: {src_csv}")
    with open(src_csv, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    with open(out_csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=BLIND_KIT_FIELDS, restval="", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"[Sample-Blind] сохранён слепой файл {out_csv} ({len(rows)} строк, без вердиктов судей)")
    return len(rows)


def merge_blind_labels(master_csv: str, blind_csv: str) -> int:
    """Переносит заполненные людьми колонки (human_rater1/2, human_final, comment) из слепого CSV обратно в master."""
    if not os.path.exists(master_csv) or not os.path.exists(blind_csv):
        sys.exit(f"Не найден файл для слияния: {master_csv} / {blind_csv}")
    with open(blind_csv, encoding="utf-8-sig", newline="") as f:
        blind_by_id = {
            (r.get("row_id") or "").strip(): r for r in csv.DictReader(f) if (r.get("row_id") or "").strip()
        }
    with open(master_csv, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or HUMAN_KIT_FIELDS)
        rows = list(reader)
    merged = 0
    for r in rows:
        rid = (r.get("row_id") or "").strip()
        src = blind_by_id.get(rid)
        if not src:
            continue
        changed = False
        for col in ("human_rater1", "human_rater2", "human_final", "comment"):
            val = str(src.get(col) or "").strip()
            if val:
                r[col] = val
                changed = True
        if changed:
            merged += 1
    write_csv(rows, master_csv + ".tmp", fieldnames=fieldnames, encoding="utf-8-sig")
    os.replace(master_csv + ".tmp", master_csv)
    print(f"[Sample-Merge] перенесены человеческие метки в {merged} из {len(rows)} строк ({master_csv})")
    return merged


def build_human_kit(
    eval_results_path: str,
    b_count: int = 20,
    out_csv: str = "judge_sample_human.csv",
    c_csv_path: str = CSV_PATH,
    force: bool = False,
) -> list[dict]:
    """Собирает расширенный CSV для ручной разметки людьми (0 ₽, без LLM, только локальные PDF).

    Объединяет существующие строки режима C из judge_sample.csv (до 50 шт.) и стратифицированную
    выборку тезисов режима B из eval_results_v2.json (поровну подтверждённых и неподтверждённых
    на указанной странице), чтобы человек валидировал судью на обоих режимах и видел реальные ошибки.
    """
    if not force and _has_human_labels(out_csv):
        sys.exit(f"ОСТАНОВ: {out_csv} уже содержит ручные метки human_*. Передайте --force, если действительно хотите перезаписать.")
    out_rows: list[dict] = []
    if os.path.exists(c_csv_path):
        with open(c_csv_path, encoding="utf-8-sig", newline="") as f:
            for r in list(csv.DictReader(f))[:MAX_ROWS]:
                out_rows.append({
                    "row_id": f"c_{len(out_rows) + 1:02d}",
                    "source_mode": "mode_c_papertrace",
                    "question_id": r.get("question_id", ""),
                    "claim_text": r.get("claim_text", ""),
                    "arxiv_id": r.get("arxiv_id", ""),
                    "page": r.get("page", ""),
                    "page_text": r.get("page_text", ""),
                    "human_rater1": "",
                    "human_rater2": "",
                    "human_final": "",
                    "comment": "",
                    "judge_supported": r.get("judge_supported", ""),
                    "semantic_supported": r.get(SEMANTIC_COL, ""),
                    "pipeline_supported": r.get("pipeline_supported", ""),
                    "judge2_supported": r.get("judge2_supported", ""),
                    "ensemble_supported": r.get("ensemble_supported", ""),
                    "arbiter_used": r.get("arbiter_used", ""),
                })

    if b_count > 0 and os.path.exists(eval_results_path):
        with open(eval_results_path, encoding="utf-8") as f:
            cells = json.load(f)
        b_cells = [c for c in cells if c.get("mode") == "mode_b_vanilla_rag" and c.get("claim_checks")]
        pos_pool: list[tuple[str, dict, str]] = []
        neg_pool: list[tuple[str, dict, str]] = []
        for cell in b_cells:
            qid = str(cell.get("question_id") or "")
            for chk in cell.get("claim_checks") or []:
                if not chk.get("paper_found") or chk.get("arxiv_unavailable"):
                    continue
                aid = str(chk.get("source_arxiv_id") or "")
                page = int(chk.get("claimed_page") or 0)
                try:
                    pages = pages_of(aid)
                except Exception:
                    pages = None
                page_text = ((pages or {}).get(page) or "")[:MAX_PAGE_CHARS]
                if not page_text.strip():
                    continue
                if chk.get("supported_on_cited_page"):
                    pos_pool.append((qid, chk, page_text))
                else:
                    neg_pool.append((qid, chk, page_text))

        def _pick_stratified(pool: list[tuple[str, dict, str]], limit: int) -> list[tuple[str, dict, str]]:
            picked: list[tuple[str, dict, str]] = []
            seen_q: set[str] = set()
            # Сначала по одному тезису из разных тем, затем добираем остаток
            for qid, chk, ptxt in pool:
                if len(picked) >= limit:
                    break
                if qid not in seen_q:
                    picked.append((qid, chk, ptxt))
                    seen_q.add(qid)
            for item in pool:
                if len(picked) >= limit:
                    break
                if item not in picked:
                    picked.append(item)
            return picked

        half = b_count // 2
        neg_picked = _pick_stratified(neg_pool, half)
        pos_picked = _pick_stratified(pos_pool, b_count - len(neg_picked))
        if len(pos_picked) + len(neg_picked) < b_count:
            extra = [x for x in neg_pool + pos_pool if x not in neg_picked and x not in pos_picked]
            pos_picked.extend(extra[:b_count - len(neg_picked) - len(pos_picked)])

        for b_idx, (qid, chk, page_text) in enumerate(neg_picked + pos_picked, 1):
            out_rows.append({
                "row_id": f"b_{b_idx:02d}",
                "source_mode": "mode_b_vanilla_rag",
                "question_id": qid,
                "claim_text": str(chk.get("claim_text") or ""),
                "arxiv_id": str(chk.get("source_arxiv_id") or ""),
                "page": int(chk.get("claimed_page") or 0),
                "page_text": page_text,
                "human_rater1": "",
                "human_rater2": "",
                "human_final": "",
                "comment": "",
                "judge_supported": str(bool(chk.get("supported_on_cited_page"))),
                "semantic_supported": "",
                "pipeline_supported": "",
                "judge2_supported": "",
                "ensemble_supported": "",
                "arbiter_used": "",
            })

    with open(out_csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=HUMAN_KIT_FIELDS, restval="", extrasaction="ignore")
        w.writeheader()
        w.writerows(out_rows)
    n_c = sum(1 for r in out_rows if r["source_mode"] == "mode_c_papertrace")
    n_b = sum(1 for r in out_rows if r["source_mode"] == "mode_b_vanilla_rag")
    print(f"[Sample-HumanKit] сохранено {len(out_rows)} строк ({n_c} режим C + {n_b} режим B) в {out_csv} (0 токенов)")
    return out_rows


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="PaperTrace judge_sample: сбор выборки, semantic-досчёт и human-kit")
    ap.add_argument("--csv", default=CSV_PATH, help="целевой CSV для --semantic / --export-blind / --merge-blind")
    ap.add_argument("--semantic", action="store_true", help="досчитать колонку semantic_supported по --csv")
    ap.add_argument("--build-human-kit", dest="human_kit", default=None,
                    help="собрать CSV для ручной разметки (C + B) из eval_results_v2.json (0 ₽)")
    ap.add_argument("--export-blind", dest="export_blind", default=None,
                    help="сохранить слепую копию --csv без вердиктов судей (например judge_sample_human_blind.csv)")
    ap.add_argument("--merge-blind", dest="merge_blind", default=None,
                    help="перенести заполненные human_* колонки из слепого CSV обратно в --csv")
    ap.add_argument("--b-count", type=int, default=20, help="сколько строк режима B добавить в human-kit")
    ap.add_argument("--out", default="judge_sample_human.csv", help="выходной CSV для --build-human-kit")
    ap.add_argument("--force", action="store_true", help="разрешить перезапись --out, даже если там есть human_* метки")
    args = ap.parse_args()
    if args.human_kit:
        build_human_kit(args.human_kit, b_count=args.b_count, out_csv=args.out, force=args.force)
    elif args.export_blind:
        export_blind_kit(args.csv, args.export_blind)
    elif args.merge_blind:
        merge_blind_labels(args.csv, args.merge_blind)
    elif args.semantic:
        main_semantic(args.csv)
    else:
        main()
