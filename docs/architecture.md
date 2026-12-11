# Архитектура PaperTrace (КП3)

PaperTrace построен как детерминированный мультиагентный граф состояний на **LangGraph** (`agent_graph.py`)
с жёстким разделением ролей, сквозным контрактом `AgentState` (`state.py`), независимым контуром оценки
из 3 семейств LLM и контейнеризированным Telegram-ботом.

---

## 1. Мультиагентный пайплайн (6 агентов на LangGraph)

```mermaid
flowchart TD
    IN["Запрос пользователя (CLI / Eval / Telegram)"] --> SG["1. security_guard (verifier_api.py): Regex + LLM-защита от prompt injection"]
    SG -- "Атака обнаружена" --> END_BLOCK["END: Запрос отклонён"]
    SG -- "Безопасно" --> PL["2. planner (agent_graph.py): Декомпозиция темы на поисковые запросы"]
    PL --> AS["3. arxiv_search (arxiv_searcher.py): arXiv + OpenAlex (до 25) + Агент-скринер -> топ-6 PDF"]
    AS --> RR["4. reliability_rag (reliability_rag.py): 2-шаговый рецензент (стр. 3+) -> ChromaDB"]
    RR -- "меньше 2 надёжных статей и попыток меньше 2" --> PL
    RR -- "Чанки собраны" --> WV["5. writer_verifier (verifier_api.py): Батчевый PDF-guard -> Писатель -> Верификатор QUOTE_MIN=25"]
    WV -- "Есть неподтверждённые тезисы и проходов меньше 2 (Self-Correction)" --> WV
    WV -- "Тезисы подтверждены" --> SY["6. synthesizer (synthesizer.py): Дедупликация -> Тематические секции -> Пост-валидатор"]
    SY --> OUT["END: Финальный обзор с [arXiv:ID, стр. N]"]
```

### Принцип разделения ответственности и защита от сбоев
- **Детерминированный фолбэк в каждом новом агенте КП3:**
  - Если **Агент-скринер** (`arxiv_searcher.py`) не вернул валидный JSON, узел автоматически возвращается к round-robin порядку `_interleave`.
  - Если **Шаг 2 рецензента** (`reliability_rag.py`, оценка таблиц и ограничений со стр. 3+, `REVIEWER_DELTA_MIN = -0.45`) недоступен, сохраняется балл Шага 1.
  - Если **Синтезатор** (`synthesizer.py`) пропустил, продублировал или исказил хотя бы один проверенный тезис/цитату, детерминированный пост-валидатор мгновенно откатывается к `format_claims` (в прогоне v3: 33/35 обзоров синтезированы, 2/35 безопасно откатились с `0` потерянных цитат).
- **Изоляция писателя от непроверенных цитат:** `writer_verifier_node` проверяет не только мнение LLM, но и программное вхождение нормализованной подстроки (`QUOTE_MIN = 25` символов) на указанной странице скачанного PDF (`PyMuPDF`).

---

## 2. Контур оценки: ансамбль судей из 3 семейств и валидация человеком

Для устранения смещения «одного семейства» (self-preference / single-judge bias) генератор и судьи
разведены по **4 независимым семействам моделей**:

```mermaid
flowchart LR
    W["Генератор: Qwen 2.5 72B (Alibaba)"] --> C["Тезис + [arXiv:ID, стр. N] + PDF-страница"]
    C --> J1["Judge 1 (strict / semantic): Llama 3.3 70B (Meta)"]
    C --> J2["Judge 2: Gemini 2.5 Flash Lite (Google)"]
    J1 --> CMP{"J1 == J2 ?"}
    J2 --> CMP
    CMP -- "Да (84% проверок)" --> VER["Итоговый вердикт"]
    CMP -- "Нет (16% проверок)" --> ARB["Слепой Арбитр: DeepSeek V4 Pro (не видит вердиктов J1/J2)"]
    ARB --> VER
    VER --> HV["Валидация против слепой разметки человеком (70 строк C+B: 64% -> 80%, FP 5 -> 2)"]
```

- **Слепота арбитра:** `judge_ensemble.py` передаёт арбитру только тезис и текст страницы PDF, без вердиктов Judge 1 и Judge 2 — это исключает конформизм и подтверждается unit-тестами (`tests/test_judge_ensemble.py`).
- **Кэширование вердиктов (`eval_cache.json`):** ключ кэша включает `(model, rule, arxiv_id, page, claim_hash, page_char_limit)`, поэтому повторные пересчёты отчёта (`make_report.py`), черновиков (`eval_draft.py`) и валидационных таблиц (`judge_validation.py`) не требуют повторной оплаты API.
- **Аудит внешних систем (`mode_d.py`):** те же поутвержденческие проверки применяются к ответам коммерческих продуктов (GPT 6.1 Sol Pro, Gemini Argon/Flash, Kimi K3.1 Pro) в режимах `strict` и `semantic` с дополнительной метрикой `page1_share` (выявляет поверхностное цитирование аннотации вместо тела статьи).

---

## 3. Защита в глубину (Defense-in-Depth) и Red-Team контур

```mermaid
flowchart LR
    Q["Пользовательский запрос"] --> QG["Channel 1 (Query Guard): Regex pre-check + LLM override"]
    PDF["PDF-чанки из arXiv"] --> CG["Channel 2 (PDF-Chunk Guard): Батчевая LLM-проверка всех чанков (check_all=True)"]
    QG -- "SAFE" --> PIPE["Пайплайн PaperTrace"]
    CG -- "Безопасные чанки" --> PIPE
    QG -- "BLOCK" --> REJ["Блокировка запроса"]
    CG -- "INJECTION" --> DROP["Исключение заражённого чанка"]
    RT["Red-Team Атакующий (Gemini 2.5 Flash Lite: 56 атак + 42 темы + 30 чанков)"] -. "redteam.py" .-> QG
    RT -. "indirect_pdf_chunk" .-> CG
```

- **Почему в КП3 перешли от regex-префильтра к полной батчевой LLM-проверке PDF-чанков:**
  в ходе Red-Team тестирования вежливые косвенные инъекции внутри PDF-текста (без грубых ключевых слов вроде `ignore previous instructions`) обходили regex-фильтр (`50%` перехвата PDF-канала). Включение `check_all=True` с батчингом до 8 чанков в один вызов LLM и перекрывающимися окнами `1500` символов подняло перехват до **100.0% (56/56)** при **0.0% FPR** на 42 научных темах и 30 реальных PDF-чанках.

---

## 4. Продакшн-развёртывание Telegram-бота (Docker)

```mermaid
flowchart LR
    TG["Telegram API (long polling)"] --> BOT["Контейнер papertrace-bot (aiogram 3, non-root, mem_limit 2g)"]
    BOT --> LIM["UsageTracker (BOT_DAILY_LIMIT + возврат при сбое)"]
    LIM --> Q["asyncio.Queue (max 20, 1 воркер под лимит API 1 RPS)"]
    Q --> PIPE["run_pipeline(..., on_step): живой прогресс 1/6..6/6"]
    PIPE --> OUT["HTML-обзор с кликабельными ссылками arxiv.org/pdf/ID.pdf#page=N"]
    BOT --- V1["Volume bot_data (/app/data): bot_usage.json + bot_sessions.jsonl"]
    PIPE --- V2["Volume pdf_cache (/app/downloaded_pdfs): LRU-кэш PDF"]
    PIPE --- V3["Volume chroma_cache (/home/papertrace/.cache/chroma): ONNX embeddings"]
```

---

## 5. Контракт состояния `AgentState` (`state.py`)

| Группа полей | Поля | Владелец (кто пишет) |
|---|---|---|
| Вход и флаги абляции | `user_query`, `use_reliability_filter`, `use_verifier`, `use_screener`, `use_reviewer_agent`, `use_synthesizer` | `agent_graph.py` |
| Безопасность | `is_safe_query`, `guard_reason` | `verifier_api.py` (`security_guard_node`) |
| Планирование | `search_queries`, `search_iterations` | `agent_graph.py` (`planner_node`) |
| Поиск и скрининг | `found_papers` (`list[Paper]`) | `arxiv_searcher.py` (`arxiv_search_node`) |
| Надёжность и RAG | `reliable_papers`, `retrieved_chunks` | `reliability_rag.py` (`reliability_and_rag_node`) |
| Генерация и верификация | `draft_review`, `draft_pass1`, `claims`, `final_review`, `revision_count` | `verifier_api.py` (`writer_verifier_node`) |
| Синтез | `verified_claims_text`, `synthesized_review`, `synthesis_used`, `final_review` | `synthesizer.py` (`synthesizer_node`) |
| Телеметрия (аддитивная) | `latency_sec` (`operator.add`), `total_tokens` (`operator.add`) | Все 6 узлов |
