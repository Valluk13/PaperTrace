# PaperTrace

**PaperTrace** — 6-агентная мультиагентная система на LangGraph, которая собирает структурированный научный
литобзор по arXiv и OpenAlex, отсеивает ненадёжные препринты, блокирует прямые и косвенные PDF-инъекции
и **проверяет каждое утверждение кодом по конкретной странице скачанного PDF**.

Каждая цитата оформляется в формате `[arXiv:ID, стр. N]`, а в Telegram-боте превращается в кликабельную
ссылку прямо на нужную страницу PDF (`https://arxiv.org/pdf/<id>.pdf#page=<N>`).

> **Видеодемо живого Telegram-бота (50 сек, Full HD):** https://disk.yandex.ru/i/lDpLAZerDmsJOA  
> Подробная архитектура и Mermaid-диаграммы: [`docs/architecture.md`](docs/architecture.md)  
> Полный статистический отчёт КП3 (v3): [`docs/report.md`](docs/report.md)  
> Отчёт Red-Team безопасности: [`docs/redteam_report.md`](docs/redteam_report.md) · Тесты защиты: [`guard_tests.md`](guard_tests.md)  
> Слепая валидация судьи человеком (70 строк): [`docs/judge_validation_human.md`](docs/judge_validation_human.md)

---

## Ключевые результаты КП3 (гомогенная сборка `v3`, 35 тем × A/B/C + Mode D)

| Режим | Тем | Существование | Поддержка (strict) | Верная стр. (strict) | Верная стр. (ансамбль 3 судей) | Recall | Уник. статей | Секций / дублей |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **A — чат без поиска** | 35/35 | 93% (29% с фейком) | 1% | 0% | — | — | — | — |
| **B — Vanilla RAG** | 35/35 | 100% | 94% | 83% | 86.6% | 12% | 2.29 | 0.00 / 0.03 |
| **C — PaperTrace (6 агентов)** | 35/35 | **100%** | **94%** | **87%** | **91.3%** | **19% (+50%)** | **3.23 (+41%)** | **3.14 / 0.00** |
| **D — внешние продукты** *(GPT, Gemini×2, Kimi)* | 40 | 100% | 85.9% | **58.7%** | — *(65.4% на стр. 1!)* | — | — | — |

- **Верификатор (`mode_c_draft → mode_c_papertrace`, 35 тем):** `+4.7 п.п.` к точности страницы (`83% → 87%`, перестановочный `p = 0.021`).
- **Ансамбль судей из 3 независимых семейств** (`Llama 3.3 70B` + `Gemini 2.5 Flash Lite` + слепой арбитр `DeepSeek V4 Pro`): согласие J1 == J2 = **84%**, все 3 судьи независимо ставят **C > B**; на **70 слепых строках ручной разметки человеком** точность выросла с **64%** (одиночный Judge 1) до **80% (+16 п.п.)**, а опасные ложные подтверждения FP снизились с **5 до 2** (семантический судья vs человек — **93%, FN = 0**).
- **Агент-скринер поиска (DE):** `Recall@6` на 12 эталонных темах вырос с `0.120` до **`0.200` (+67% отн.)**, на всех 35 темах v3 — с `12.4%` до **`18.6%` (+50% отн.)**.
- **2-шаговый агент-рецензент надёжности (RAG):** `F1` вырос с `0.906` до **`0.962`**, отсев мусорных препринтов — с `0/3` до **`2/3` (67%)**.
- **Безопасность (Red-Team, 56 атак + 42 темы + 30 PDF-чанков):** Attack Catch Rate вырос с `44.6%` (regex) до **`100.0%` (56/56)**, включая **100%** на косвенных PDF-инъекциях (`14/14`), при **`0.0%` FPR** на научных темах и PDF-чанках (`guard_tests.py`: **62/62 PASS**).
- **Строгая гомогенность прогона:** **все метрики и бенчмарковые прогоны КП2/КП3** (A/B/C, атрибуция верификатора, семантическая пересудка, абляции скринера/рецензента и Red-Team) выполнены **строго на одной основной модели `qwen/qwen-2.5-72b-instruct`** с отключённым фолбэком моделей. Цепочка резервных моделей (`LLM_FALLBACK_MODELS`) активируется только в продакшн-рантайме Telegram-бота (`bot.py`) для защиты от 503 провайдера и не затрагивает бенчмарк или судей.
- **Тесты кода:** **111/111 unit-тестов OK** (офлайн, < 11 с).

---

## Быстрый старт (CLI)

Нужен Python 3.10+.

```bash
git clone https://github.com/Valluk13/PaperTrace.git
cd PaperTrace
python -m venv .venv
.venv\Scripts\activate            # Windows
# source .venv/bin/activate       # Linux / macOS
pip install -r requirements.txt
copy .env.example .env            # Windows (на Linux/macOS: cp .env.example .env)
```

Заполните `.env` (файл в `.gitignore`, коммитить запрещено):
- `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` — основная модель графа (`qwen/qwen-2.5-72b-instruct`)
- `JUDGE_MODEL`, `JUDGE2_MODEL`, `ARBITER_MODEL` — 3 разных семейства для оценки (`llama-3.3-70b`, `gemini-2.5-flash-lite`, `deepseek-v4-pro-0813`)
- `REDTEAM_MODEL` — атакующий агент (`gemini-2.5-flash-lite`)
- `OPENALEX_MAILTO` — ваш email для вежливого пула OpenAlex
- `TELEGRAM_BOT_TOKEN`, `BOT_DAILY_LIMIT`, `BOT_ADMIN_IDS` — для Telegram-бота

### Основные команды запуска

```bash
# 1. Полный 6-агентный конвейер PaperTrace (режим C)
python agent_graph.py "Retrieval-augmented generation for scientific literature review"

# 2. Абляции (выключение отдельных агентов)
python agent_graph.py "тема" --no-filter --no-verifier   # обычный RAG (режим B)
python agent_graph.py "тема" --no-screener               # без агента-скринера (DE)
python agent_graph.py "тема" --no-reviewer               # без 2-шагового рецензента (RAG)
python agent_graph.py "тема" --no-synthesizer            # без агента-синтезатора (Тимлид)

# 3. Офлайн-тесты (0 запросов к API)
python -m unittest discover -s tests -p "test_*.py"
```

---

## Запуск Telegram-бота (Docker / локально)

Бот (`bot.py`, `aiogram 3`) поддерживает команды `/start`, `/review <тема>`, `/status`, `/help`,
готовые демо-кнопки, очередь `asyncio.Queue` (1 воркер под лимит API), дневной лимит на пользователя,
живой прогресс по всем 6 узлам, LRU-очистку PDF-кэша, кликабельные ссылки на страницы PDF,
кнопку **`🇷🇺 Перевести на русский`** (с детерминированной проверкой сохранности цитат и дисклеймером),
структурированные коды и ID ошибок (`PT-...`) и авто-фолбэк по цепочке `LLM_FALLBACK_MODELS` при 503 провайдера
*(фолбэк включён только в `bot.py` — все исследовательские метрики и прогоны получены строго на `qwen/qwen-2.5-72b-instruct`)*.

### В Docker (рекомендуется для VPS)

```bash
cp .env.example .env              # заполните LLM_API_KEY и TELEGRAM_BOT_TOKEN
docker compose up -d --build
docker compose logs -f papertrace-bot
```

Контейнер работает от непривилегированного пользователя `papertrace` с лимитом `mem_limit: 2g` и
именованными томами `bot_data`, `pdf_cache`, `chroma_cache`.

### Локально без Docker

```bash
pip install -r requirements-bot.txt
python bot.py
```

---

## Воспроизведение замеров КП3

```bash
# Предполётная проверка (4 модели, arXiv, ChromaDB, диск, RAM)
python preflight.py eval_dataset_big.json

# Основной бенчмарк A/B/C (с поддержкой resume и защитой от OOM по MEM_GUARD_MB)
python eval_benchmark.py --dataset eval_dataset_big.json --out eval_results_v3.json

# Атрибуция верификатора (черновик C до верификатора, без вызова писателя)
python eval_draft.py --results eval_results_v3.json

# Семантическая пересудка (проверка круговости метрики)
python eval_benchmark.py --rescore eval_results_v3.json --judge-rule semantic

# Ансамбль судей из 3 семейств (Llama + Gemini + слепой DeepSeek)
python judge_ensemble.py --results eval_results_v3.json --limit 15

# Поутвержденческий аудит внешних продуктов (Mode D: strict + semantic + page1_share)
python mode_d.py --input mode_d_input.json --judge
python mode_d.py --input mode_d_input.json --judge --judge-rule semantic

# Слепая валидация судьи человеком (экспорт/импорт/отчёт)
python judge_sample.py --results eval_results_v3.json --out judge_sample_human.csv --human-kit
python judge_validation.py --csv judge_sample_human.csv --out docs/judge_validation_human.md --human

# Абляции отдельных агентов и Red-Team
python recall_test.py --ablation --out recall_ablation.json
python threshold_sweep.py papers.json reliability_labels.csv
python synthesizer.py --eval eval_results_v2.json --out synthesizer_ablation.json
python redteam.py evaluate --corpus attack_corpus.json --benign eval_dataset_big.json --benign-papers papers.json --out docs/redteam_report.md
python guard_tests.py --corpus attack_corpus.json --out guard_tests.md

# Перегенерация итогового отчёта из сохранённых JSON (0 ₽)
python make_report.py --results eval_results_v3.json
```

Без файла узла граф останавливается явно с ошибкой (для локальной отладки на заглушках укажите `ALLOW_MOCKS=1`).
Ночной прогон контролирует свободную память (`MEM_FLOOR_MB = 900`, задаётся `MEM_GUARD_MB`) и безопасно
сохраняет прогресс после каждой ячейки для бесплатного добора через повторный запуск.

---

## Команда и распределение ответственности

| Роль | GitHub | Файлы | Узлы / функциональность | Ключевая метрика КП3 |
|---|---|---|---|---|
| **Тимлид** | `Valluk13` | `state.py`, `common.py`, `agent_graph.py`, `synthesizer.py`, `bot.py`, `Dockerfile`, `docker-compose.yml` | `planner_node`, `synthesizer_node`, сборка графа, Telegram-бот | 3.14 секции, 0.00 дублей, 0 битых цитат, деплой бота |
| **Data Engineer** | `lijekwo` | `arxiv_searcher.py`, `recall_test.py`, `tests/test_search_screener.py` | `arxiv_search_node` + Агент-скринер (arXiv + OpenAlex) | `Recall@6`: `0.120 → 0.200` (+67%), v3: `12% → 19%` |
| **RAG & Vector DB** | `itishnik-dev` | `reliability_rag.py`, `threshold_sweep.py`, `dump_papers.py`, `docs/reliability_rubric.md`, `tests/test_reliability_rag.py` | `reliability_and_rag_node` (2-шаговый рецензент + ChromaDB) | `F1`: `0.906 → 0.962`, отсев мусора `2/3` (67%) |
| **Backend & Security** | `artikClown` | `verifier_api.py`, `guard_tests.py`, `redteam.py`, `tests/test_verifier_security.py` | `security_guard_node`, `writer_verifier_node`, батчевый PDF-guard | Red-Team Catch **`100%` (56/56)**, FPR **`0.0%`** |
| **Eval & QA Lead** | `Kate414-1` | `eval_benchmark.py`, `eval_draft.py`, `judge_ensemble.py`, `mode_d.py`, `judge_sample.py`, `judge_validation.py`, `make_report.py`, `tests/test_judge_ensemble.py` | Ансамбль 3 судей, аудит Mode D, слепая разметка, отчётность | Ансамбль `91.3% vs 86.6%`, +16 п.п. к точности vs человек |

Контракт узлов описан в [`state.py`](state.py): каждый узел получает `AgentState` и возвращает словарь
только с изменёнными полями плюс `latency_sec` и `total_tokens`.

---

## Известные ограничения (подробно — в [`docs/report.md`](docs/report.md))

- Номера страниц — страницы PDF-файла (писатель видит первые 25 страниц, судья — до 60).
- `citation_existence_rate` у режима C равен 100% **по построению** (верификатор публикует только проверенные страницы) и исключается из парного сравнения B↔C.
- Строгая адресная метрика — `page_accuracy_rate`; `claim_support_rate` допускает фолбэк по 3 похожим страницам (в v3 фолбэк дал 11.6% поддержки B и 6.7% C).
- На семантическом правиле (без требования дословной цитаты `QUOTE_MIN=25`) оба RAG-режима насыщаются на 96–99%, поэтому честный вывод PaperTrace — **гарантированная дословная проверяемость страницы**, а не «абсолютная истинность» поверх семантического потолка RAG.
- Валидация человеком (`judge_sample_human.csv`, `n=70`, C+B) выполнена одним независимым разметчиком без ИИ; для расчёта межразметочной человеческой каппы требуется ≥2 независимых человека.
- Потолок поиска `Recall@25 = 0.32` ограничен выдачей arXiv/OpenAlex и периодическими 429 OpenAlex; корпус Red-Team (`n=56`) не включает адаптивные white-box атаки.
