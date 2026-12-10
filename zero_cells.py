"""Дозапись ячеек режима C, обнулённых из-за префикса 'arXiv:' в id.

Пока живой процесс eval_benchmark пишется в eval_results.json, файл не трогаем —
скрипт это проверяет и отказывается. Режимы:
  python zero_cells.py            -- показать
  python zero_cells.py --purge    -- резервная копия + удалить обнулённые ячейки, чтобы следующий запуск их пересчитал
"""
import argparse
import datetime
import glob
import json
import os
import shutil
import subprocess
import sys

DEFAULT_RESULTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "eval_results.json")
MODE_C = "mode_c_papertrace"
SKIP_STATUSES = ("guard_blocked", "no_sources")


def is_run_alive() -> bool:
    if sys.platform == "win32":
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | ForEach-Object { $_.CommandLine }"],
                capture_output=True, text=True, timeout=10).stdout
            return "eval_benchmark" in out
        except Exception:
            return False
    try:
        out = subprocess.run(["pgrep", "-f", "eval_benchmark"], capture_output=True, text=True, timeout=5)
        return out.returncode == 0
    except Exception:
        return False


def load(results_path: str):
    with open(results_path, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        return data, data
    for value in data.values():
        if isinstance(value, list):
            return data, value
    raise SystemExit(f"в {results_path} нет списка ячеек")


def _is_zero_bug_cell(r: dict) -> bool:
    return (
        r.get("mode") == MODE_C
        and not r.get("total_claims")
        and r.get("status") not in SKIP_STATUSES
    )


def main():
    ap = argparse.ArgumentParser(description="Поиск и удаление обнулённых ячеек режима C (не трогая guard_blocked/no_sources)")
    ap.add_argument("--results", default=DEFAULT_RESULTS, help="путь к файлу результатов (по умолчанию eval_results.json)")
    ap.add_argument("--purge", action="store_true", help="сделать резервную копию и удалить обнулённые ячейки")
    args = ap.parse_args()

    results_path = args.results
    if is_run_alive():
        raise SystemExit("живой прогон не завершён — файл не трогаем")
    data, rows = load(results_path)
    bad = [r for r in rows if _is_zero_bug_cell(r)]
    print(f"файл {results_path}: ячеек всего {len(rows)}, обнулённых C {len(bad)}:")
    for r in bad:
        print("  ", r["question_id"], r.get("status"), r.get("latency_sec"), r.get("total_tokens"))
    if not args.purge or not bad:
        return
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = results_path + ".bak-" + stamp
    shutil.copy2(results_path, backup)
    print("резервная копия:", backup)
    keep = [r for r in rows if not _is_zero_bug_cell(r)]
    if isinstance(data, list):
        payload = keep
    else:
        for key, value in list(data.items()):
            if value is rows:
                data[key] = keep
                break
        payload = data
    tmp = f"{results_path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, results_path)
    print(f"удалено {len(rows) - len(keep)} ячеек, осталось {len(keep)} — следующий запуск их пересчитает")
    for path in sorted(glob.glob(results_path + ".bak-*"))[:-3]:
        print("старые копии (можно удалить вручную):", path)


if __name__ == "__main__":
    main()
