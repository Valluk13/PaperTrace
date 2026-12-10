# Файл: dump_papers.py
# Роль: Data Engineer — выгрузка papers.json для ручной разметки фильтра надёжности (без LLM).
# Запуск:
#   python dump_papers.py --with-pages                        # 3 типовые темы с текстами страниц
#   python dump_papers.py --with-pages --append "новая тема"  # дописать новые статьи к papers.json
import argparse
import json
import os
from typing import cast

import arxiv_searcher as S
from state import AgentState

DEFAULT_TOPICS = [
    "LLM agents tool use",
    "retrieval augmented generation",
    "prompt injection defense",
]


def main() -> None:
    ap = argparse.ArgumentParser(description="Выгрузка PaperMeta в papers.json для калибровки надёжности")
    ap.add_argument("topics", nargs="*", help="темы поиска (если пусто — 3 типовые)")
    ap.add_argument("--out", default="papers.json", help="путь к выходному JSON")
    ap.add_argument("--with-pages", action="store_true", default=True,
                    help="сохранять pages_text (включено по умолчанию для воспроизводимости калибровки)")
    ap.add_argument("--no-pages", action="store_true", help="не сохранять pages_text")
    ap.add_argument("--append", action="store_true",
                    help="добавить новые уникальные статьи к уже существующему файлу")
    args = ap.parse_args()
    with_pages = args.with_pages and not args.no_pages

    topics = args.topics or DEFAULT_TOPICS
    existing: dict[str, dict] = {}
    if args.append and os.path.exists(args.out):
        with open(args.out, encoding="utf-8") as f:
            for item in json.load(f):
                existing[S.clean_id(item["arxiv_id"])] = item

    exclude = set() if with_pages else {"pages_text"}
    for topic in topics:
        out = S.arxiv_search_node(cast(AgentState, {
            "user_query": topic,
            "search_queries": [topic],
            "found_papers": [],
            "use_screener": False,
        }))
        for p in out["found_papers"]:
            cid = S.clean_id(p.arxiv_id)
            if cid not in existing:
                existing[cid] = p.model_dump(exclude=exclude)
        print(f"{topic!r}: {len(out['found_papers'])} найдено, уникальных всего {len(existing)}")

    dump = list(existing.values())
    out_dir = os.path.dirname(args.out)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(dump, f, ensure_ascii=False, indent=2)
    print(f"\n{args.out}: {len(dump)} статей (with_pages={with_pages}).")


if __name__ == "__main__":
    main()
