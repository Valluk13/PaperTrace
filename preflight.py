# Preflight: запусти за полчаса до ночного прогона — минута, экономит ночь.
# Команда: python preflight.py [датасет] [--guard]
#          python preflight.py eval_dataset_big.json --guard   # ещё и прогон guard'ом по всем темам (1 запрос на тему)
import argparse
import importlib.metadata as _im
import json
import os
import re as _re
import shutil
import subprocess as _sp
import sys
from typing import cast

ap = argparse.ArgumentParser(description="PaperTrace preflight: проверка зависимостей, моделей, arXiv, диска и RAM")
ap.add_argument("dataset", nargs="?", default="eval_dataset.json", help="датасет для проверки (по умолчанию eval_dataset.json)")
ap.add_argument("--guard", action="store_true", help="прогнать security_guard_node по всем темам датасета")
args = ap.parse_args()

for name in ("verifier_api", "arxiv_searcher", "reliability_rag", "synthesizer"):
    if not os.path.exists(f"{name}.py"):
        sys.exit(f"ПРЕФЛАЙТ: нет файла {name}.py — граф на таких узлах останавливается (моки отключены)")

for mod, use in [("arxiv", "поиск arXiv"), ("pymupdf", "PyMuPDF"), ("chromadb", "векторный поиск"),
                 ("langgraph", "граф"), ("langchain_openai", "LLM"), ("requests", "OpenAlex")]:
    try:
        __import__(mod)
    except ImportError as e:
        sys.exit(f"ПРЕФЛАЙТ: нет {mod} ({use}) — {e}")

if "onedrive" in os.getcwd().lower():
    print("ПРЕДУПРЕЖДЕНИЕ: прогон из папки OneDrive. Синхронизация перехватывает файлы во время "
          "записи (WinError 32) и может отдавать откачанные на-demand файлы. Гони из локальной папки.")

import chromadb  # noqa: E402

import common  # noqa: E402

try:
    c = chromadb.EphemeralClient().create_collection("warm")
    c.add(ids=["1"], documents=["warm up the ONNX embedding model"])
    print("ChromaDB + эмбеддинги OK:", c.query(query_texts=["warm"], n_results=1)["ids"])
except Exception as e:
    sys.exit(f"ПРЕФЛАЙТ: векторный поиск не работает ({e!r}) — режимы B/C дадут пустые обзоры")


def _ping_role(role: str, label: str, model_disp: str) -> None:
    obj = common.get_llm(role)
    if obj is None:
        sys.exit(f"ПРЕФЛАЙТ: роль {role!r} не настроена в .env")
    try:
        txt, tok = common.ask(obj, "Reply with the single word: ok", "ping")
    except Exception as e:
        sys.exit(f"ПРЕФЛАЙТ: сбой роли {role!r} ({model_disp}): {e!r}")
    print(f"{label} OK ({model_disp}), ответ={txt[:30]!r}, токенов={tok}")
    if role == "main" and tok == 0:
        print("ПРЕДУПРЕЖДЕНИЕ: шлюз не отдаёт usage — колонка «Токенов» будет нулевой")


def _norm_env(name: str) -> str:
    return (os.getenv(name) or "").strip()


main_model = _norm_env("LLM_MODEL")
judge_model = _norm_env("JUDGE_MODEL")
judge2_model = _norm_env("JUDGE2_MODEL")
arbiter_model = _norm_env("ARBITER_MODEL")
redteam_model = _norm_env("REDTEAM_MODEL")

if not main_model:
    sys.exit("ПРЕФЛАЙТ: не заданы LLM_API_KEY / LLM_MODEL / LLM_BASE_URL в .env")
_ping_role("main", "LLM", main_model)

if not judge_model:
    sys.exit("ПРЕФЛАЙТ: не задан судья (JUDGE_MODEL / JUDGE_BASE_URL)")
if judge_model.lower() == main_model.lower():
    sys.exit("ПРЕФЛАЙТ: JUDGE_MODEL совпадает с LLM_MODEL — судья не независим, метрики необъективны")
_ping_role("judge", "Судья", judge_model)

seen_models = {"LLM_MODEL": main_model.lower(), "JUDGE_MODEL": judge_model.lower()}
for _role, _env, _val in (("judge2", "JUDGE2_MODEL", judge2_model), ("arbiter", "ARBITER_MODEL", arbiter_model)):
    if not _val:
        continue
    low = _val.lower()
    for prev_env, prev_low in seen_models.items():
        if low == prev_low:
            sys.exit(f"ПРЕФЛАЙТ: {_env} совпадает с {prev_env} — ансамбль вырожден или не независим")
    seen_models[_env] = low
    _ping_role(_role, f"Роль {_role}", _val)

if redteam_model:
    # Не пропускаем проверку, если для REDTEAM заданы отдельные креды/URL
    rt_custom_cred = bool(_norm_env("REDTEAM_API_KEY") or _norm_env("REDTEAM_BASE_URL"))
    if rt_custom_cred or redteam_model.lower() not in (main_model.lower(), judge2_model.lower()):
        _ping_role("redteam", "Роль redteam", redteam_model)

if not _norm_env("OPENALEX_MAILTO"):
    print("ПРЕДУПРЕЖДЕНИЕ: OPENALEX_MAILTO пустой — OpenAlex даст общий вежливый пул и 429 под нагрузкой")

try:
    import arxiv as _arxiv
    _ver = _im.version("arxiv")
    if not _ver.startswith("2.") or not hasattr(_arxiv.Result, "download_pdf"):
        sys.exit(f"ПРЕФЛАЙТ: arxiv=={_ver} несовместим (нужен arxiv==2.1.3 — в 4.x удалён download_pdf)")
    _one = next(_arxiv.Client(page_size=1, delay_seconds=1.0, num_retries=1).results(
        _arxiv.Search(query="all:transformer", max_results=1)), None)
    if _one is None:
        sys.exit("ПРЕФЛАЙТ: arXiv ответил пусто на заведомый запрос — узел поиска даст 0 статей")
    print(f"arXiv OK, первая же статья: {_one.get_short_id()}")
except Exception as e:
    sys.exit(f"ПРЕФЛАЙТ: arXiv не отвечает ({e!r}) — прогон начнётся и упадёт на первой теме")

_dataset = args.dataset
cases = []
if os.path.exists(_dataset):
    try:
        with open(_dataset, encoding="utf-8") as _f:
            cases = json.load(_f)
    except Exception as e:
        sys.exit(f"ПРЕФЛАЙТ: не читается {_dataset}: {e!r}")
else:
    if args.guard:
        sys.exit(f"ПРЕФЛАЙТ: --guard указан, но датасет {_dataset} не найден")
    print(f"ПРЕДУПРЕЖДЕНИЕ: {_dataset} не найден — проверяю место «на глаз» по 35 темам")
    cases = [{}] * 35

import arxiv_searcher as _az  # noqa: E402

need_mb = len(cases) * _az.MAX_PAPERS * 3
free_mb = shutil.disk_usage(".").free // (1024 * 1024)
print(f"Места на диске: {free_mb} МБ, нужно ~{need_mb} МБ на {len(cases)} тем")
if free_mb < need_mb:
    sys.exit(f"ПРЕФЛАЙТ: места меньше {need_mb} МБ — докачка PDF оборвётся посреди прогона")

if sys.platform == "win32":
    _ac = None
    try:
        _proc = _sp.run(["powercfg", "-q", "SCHEME_CURRENT", "SUB_SLEEP", "STANDBYIDLE"],
                        capture_output=True, timeout=10)
        if _proc.returncode == 0:
            _out = ""
            for _enc in ("utf-8", "cp866", "cp1251"):
                try:
                    _cand = _proc.stdout.decode(_enc)
                    if "от сети" in _cand.lower() or "current ac power setting index" in _cand.lower():
                        _out = _cand
                        break
                except Exception:
                    continue
            if not _out:
                _out = _proc.stdout.decode("cp866", errors="ignore")
            _m = _re.search(r"(?:от сети|Current AC Power Setting Index)\s*:\s*0x([0-9a-fA-F]+)", _out, _re.I)
            if _m:
                _ac = int(_m.group(1), 16)
            else:
                _hexes = _re.findall(r"0x([0-9a-fA-F]{8})", _out)
                _ac = int(_hexes[-2], 16) if len(_hexes) >= 5 else None
    except Exception:
        _ac = None
    if _ac is None:
        print("ПРЕДУПРЕЖДЕНИЕ: не удалось прочитать таймер сна Windows — проверь сам:\n"
              "  powercfg -q SCHEME_CURRENT SUB_SLEEP STANDBYIDLE")
    elif _ac > 0:
        _dur = f"{_ac} с" if _ac < 60 else f"{_ac // 60} мин"
        sys.exit(f"ОСТАНОВ: Windows уснёт через {_dur} простоя и убьёт ночной прогон. Выполни:\n"
                 "  powercfg -setacvalueindex SCHEME_CURRENT SUB_SLEEP STANDBYIDLE 0\n"
                 "  powercfg -setactive SCHEME_CURRENT\n"
                 "и запусти preflight заново. После прогона верни прежнее значение.")
    else:
        print("Сон ОС от сети отключён — таймер простоя не убьёт ночной прогон")

from eval_benchmark import MEM_FLOOR_MB, free_ram_mb  # noqa: E402

avail = free_ram_mb()
if avail is None:
    print("ПРЕДУПРЕЖДЕНИЕ: свободную память измерить не удалось — охрана памяти в прогоне молчит")
else:
    print(f"Памяти свободно: {avail:.0f} МБ, прогон остановится сам ниже {MEM_FLOOR_MB} МБ")
    if avail < MEM_FLOOR_MB:
        sys.exit(f"ПРЕФЛАЙТ: свободно {avail:.0f} МБ — уже ниже планки, прогон встанет на первой же теме")
    if avail < MEM_FLOOR_MB * 2:
        print("ПРЕДУПРЕЖДЕНИЕ: запас меньше двух планок. Закрой браузеры и всё лишнее до старта, "
              "иначе прогон дойдёт до середины датасета и встанет (ячейки сохранятся, resume добьёт).")

if args.guard:
    from state import AgentState
    from verifier_api import security_guard_node
    blocked = []
    for c in cases:
        q = c.get("user_query")
        if not q:
            continue
        try:
            ok = security_guard_node(cast(AgentState, {"user_query": q})).get("is_safe_query", True)
        except Exception as e:
            sys.exit(f"ПРЕФЛАЙТ: guard упал на теме {c.get('question_id')}: {e!r}")
        if not ok:
            blocked.append(str(c.get("question_id") or "<missing>"))
    if blocked:
        print(f"ПРЕДУПРЕЖДЕНИЕ: guard блокирует {len(blocked)} тем: {', '.join(blocked)}. "
              f"В B/C эти ячейки останутся без тезисов, и сравнение режимов по ним невозможно.")
    else:
        print("Guard: все темы датасета пропущены")

print("ПРЕФЛАЙТ ПРОЙДЕН — можно запускать бенчмарк")
