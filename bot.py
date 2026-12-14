# Файл: bot.py
# Роль: Тимлид (КП3 — серверный Telegram-бот поверх PaperTrace, aiogram 3)
#
# Запуск локально:
#   pip install -r requirements.txt -r requirements-bot.txt
#   python bot.py
# Запуск на Linux VPS (Docker):
#   docker compose up -d --build
#
# Особенности для продакшна:
# - Очередь asyncio.Queue + 1 воркер (под лимит polza 1 RPS и предсказуемый расход RAM).
# - Дневной лимит на пользователя (BOT_DAILY_LIMIT, хранится в data/bot_usage.json).
# - Живой прогресс по узлам графа через on_step (троттлинг >= 2 с против 429 Telegram).
# - Кликабельные ссылки прямо на нужную страницу PDF: https://arxiv.org/pdf/<id>.pdf#page=<N>.
# - LRU-очистка кэша downloaded_pdfs/ (BOT_PDF_CACHE_MAX_MB) и JSONL-логи сессий.

from __future__ import annotations

import asyncio
import collections
import datetime
import html
import json
import os
import re
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any

import common  # загружает .env через load_dotenv (санкционированный путь)
from common import CITE_RE, normalize_arxiv_id, parse_cited_claims

DATA_DIR = os.getenv("BOT_DATA_DIR", "data")
USAGE_PATH = os.path.join(DATA_DIR, "bot_usage.json")
SESSIONS_LOG_PATH = os.path.join(DATA_DIR, "bot_sessions.jsonl")
PDF_DIR = "downloaded_pdfs"

QWEN_RUB_PER_1K = 0.0419   # фактический тариф writer+graph из report.md (87,54 ₽ / 2 088 918 ток.)
TELEGRAM_MSG_LIMIT = 3900  # запас до жёсткого лимита Telegram 4096 символов
MAX_QUERY_LEN = 300
MIN_QUERY_LEN = 5
QUEUE_MAXSIZE = 20
PROGRESS_MIN_INTERVAL_SEC = 2.0
REVIEW_CACHE_MAX = 200

TRANSLATE_RU_SYSTEM = (
    "Ты технический редактор и переводчик научных текстов по Computer Science / AI.\n"
    "Переведи готовый проверенный обзор с английского на ясный, живой и грамотный русский язык "
    "так, чтобы его было легко и приятно читать в Telegram.\n"
    "Строгие правила:\n"
    "1. Сохрани КАЖДУЮ цитату [arXiv:ID, стр. N] в ТОЧНОМ исходном виде (тот же ID, та же страница, "
    "то же количество цитат). Не удаляй, не добавляй, не объединяй и не меняй ссылки.\n"
    "2. Оформление для читаемости: заголовки разделов выделяй **Заголовок** на отдельной строке, "
    "а каждый отдельный тезис внутри раздела начинай с новой строки маркером «• » (коротко и ясно). "
    "Убирай повторяющиеся канцеляризмы «Кроме того, ...», «Более того, ...», «Заметим, что ...».\n"
    "3. Переводи по смыслу, без дословных калек и грамматических ошибок: устоявшиеся термины "
    "(harness, LLM, RAG, prompt, benchmark, baseline, agent) оставляй естественными или переводи понятно "
    "(не пиши корявых калек вроде «сиблинги»).\n"
    "4. СТРОГО ЗАПРЕЩЕНЫ любые китайские, японские или корейские иероглифы.\n"
    "5. Не добавляй новых фактов, чисел или оценок от себя. Верни ТОЛЬКО переведённый обзор."
)

TRANSLATE_DISCLAIMER_HTML = (
    "──────────────\n"
    "⚠️ <b>Дисклеймер перевода:</b> перевод выполнен автоматически поверх проверенного "
    "английского оригинала. За точность формулировок на русском система не ручается — "
    "при переводе может потеряться смысл или нюансы терминологии. Для дословной сверки по PDF "
    "ориентируйтесь на английский оригинал выше."
)

STEP_LABELS = {
    "security_guard": "1/6 🛡️ Проверка безопасности запроса...",
    "planner": "2/6 🧭 Планирование поисковых запросов...",
    "arxiv_search": "3/6 📚 Поиск и скрининг статей (arXiv + OpenAlex)...",
    "reliability_rag": "4/6 🔍 Оценка надёжности и векторный поиск...",
    "writer_verifier": "5/6 ✅ Генерация и постраничная верификация тезисов...",
    "synthesizer": "6/6 ✍️ Синтез финального обзора...",
}

DEMO_TOPICS = (
    ("demo:hallucination", "Галлюцинации LLM в литобзорах",
     "Mitigating hallucination in LLM-based scientific literature review"),
    ("demo:rag_eval", "Оценка RAG через LLM-as-a-Judge",
     "Evaluating RAG systems with LLM-as-a-judge frameworks"),
)

_BOLD_LINE_RE = re.compile(r"^\*\*([^*\n]{2,120})\*\*$", re.MULTILINE)
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af]")


# ---------------------------------------------------------------------------
# 1. ЧИСТЫЕ УТИЛИТЫ (тестируются офлайн без aiogram и без сети)
# ---------------------------------------------------------------------------
def parse_admin_ids(raw: str | None) -> set[int]:
    ids: set[int] = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


def cite_to_pdf_url(arxiv_id: str, page: int) -> str:
    aid = urllib.parse.quote(normalize_arxiv_id(arxiv_id), safe="/.-_")
    return f"https://arxiv.org/pdf/{aid}.pdf#page={int(page)}"


def linkify_citations_html(raw_text: str) -> str:
    """Экранирует HTML (без двойного экранирования цитат), форматирует **...** и кликабельные [arXiv:ID, стр. N]."""
    src = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    pos = 0
    for m in CITE_RE.finditer(src):
        plain_chunk = html.escape(src[pos:m.start()])
        out.append(plain_chunk)
        aid = normalize_arxiv_id(m.group(1))
        page = int(m.group(2))
        url = html.escape(cite_to_pdf_url(aid, page), quote=True)
        label = html.escape(f"[arXiv:{aid}, стр. {page}]")
        out.append(f'<a href="{url}">{label}</a>')
        pos = m.end()
    out.append(html.escape(src[pos:]))
    return _BOLD_LINE_RE.sub(r"<b>\1</b>", "".join(out))


def format_review_html(result: dict[str, Any], query: str) -> str:
    """Собирает итоговый HTML-ответ для Telegram с кликабельными ссылками и аудит-футером."""
    final = (result.get("final_review") or "").strip()
    q_esc = html.escape(query)

    if not result.get("is_safe_query", True):
        reason = html.escape(str(result.get("guard_reason") or "security"))
        return (
            f"🛡️ <b>Запрос отклонён фильтром безопасности</b> ({reason}).\n\n"
            "Бот принимает только исследовательские темы для научного литературного обзора."
        )

    if not final or final.startswith("Недостаточно надёжных") or final.startswith("Ни одно утверждение"):
        return (
            f"📚 <b>Тема:</b> {q_esc}\n\n"
            f"⚠️ {html.escape(final or 'Не удалось собрать подтверждённый обзор.')}\n"
            "Попробуйте переформулировать тему конкретнее (желательно на английском)."
        )

    body_html = linkify_citations_html(final)
    parsed = parse_cited_claims(final)
    cited_ids = list(dict.fromkeys(aid for _, aid, _ in parsed))

    found_papers = result.get("found_papers") or []
    reliable_papers = result.get("reliable_papers") or []
    papers_by_id = {
        normalize_arxiv_id(getattr(p, "arxiv_id", "")): p
        for p in (list(found_papers) + list(reliable_papers))
    }

    tokens = int(result.get("total_tokens", 0) or 0)
    latency = float(result.get("latency_sec", 0.0) or 0.0)
    est_rub = tokens / 1000.0 * QWEN_RUB_PER_1K
    revisions = int(result.get("revision_count", 0) or 0)
    synth_flag = "да" if result.get("synthesis_used") else "fallback"

    footer_lines = [
        "──────────────",
        "<b>Аудит PaperTrace:</b>",
        f"• Тезисов проверено кодом по PDF: <b>{len(parsed)}</b> (проходов Self-Correction: {revisions}, синтез: {synth_flag})",
        f"• Статей: найдено {len(found_papers)}, надёжных {len(reliable_papers)}, процитировано <b>{len(cited_ids)}</b>",
        f"• Время: {latency:.1f} с · Токенов: {tokens:,} (~{est_rub:.2f} ₽)".replace(",", " "),
    ]

    if cited_ids:
        footer_lines.append("")
        footer_lines.append("<b>Источники (кликабельны):</b>")
        for aid in cited_ids[:8]:
            p = papers_by_id.get(aid)
            safe_aid = urllib.parse.quote(aid, safe="/.-_")
            abs_url = html.escape(f"https://arxiv.org/abs/{safe_aid}", quote=True)
            if p is not None:
                title = html.escape(str(getattr(p, "title", ""))[:90])
                year = getattr(p, "published_year", "")
                venue = html.escape(str(getattr(p, "venue", "") or "arXiv"))
                score = getattr(p, "reliability_score", 0.0)
                footer_lines.append(
                    f'• <a href="{abs_url}">{html.escape(aid)}</a> — {title} ({year}, {venue}, score {score:.2f})'
                )
            else:
                footer_lines.append(f'• <a href="{abs_url}">{html.escape(aid)}</a>')

    header = f"📄 <b>Обзор PaperTrace:</b> {q_esc}\n\n"
    return header + body_html + "\n\n" + "\n".join(footer_lines)


def get_translate_llm() -> Any:
    """Возвращает модель для EN->RU перевода: предпочитает Gemini/Llama (без утечки иероглифов Qwen),
    с автоматическим откатом на основную цепочку common.get_llm()."""
    api_key = (os.getenv("LLM_API_KEY") or "").strip()
    base_url = (os.getenv("LLM_BASE_URL") or "").strip()
    primary = (os.getenv("LLM_MODEL") or "").strip()
    if not api_key or not base_url:
        return common.get_llm()

    explicit = (os.getenv("TRANSLATE_MODEL") or "").strip()
    fallbacks = common.parse_fallback_models(os.getenv("LLM_FALLBACK_MODELS"), primary=primary)
    preferred: list[str] = []
    if explicit:
        preferred.append(explicit)
    # Gemini и Llama дают заметно более чистый русский перевод без CJK-артефактов
    for m in fallbacks:
        if "gemini" in m.lower() and m not in preferred:
            preferred.append(m)
    for m in fallbacks:
        if "qwen" not in m.lower() and m not in preferred:
            preferred.append(m)
    for m in [primary, *fallbacks]:
        if m and m not in preferred:
            preferred.append(m)

    if not preferred or (len(preferred) == 1 and preferred[0] == primary):
        return common.get_llm()

    from langchain_openai import ChatOpenAI
    from pydantic import SecretStr

    clients = [
        (
            m,
            ChatOpenAI(
                api_key=SecretStr(api_key), base_url=base_url, model=m,
                temperature=0.0, timeout=90, max_retries=0,
            ),
        )
        for m in preferred
    ]
    return common.FallbackLLM(clients, cooldown_sec=180.0)


def translate_review_to_ru(
    llm: Any,
    review_text: str,
    *,
    error_out: list[BotErrorInfo] | None = None,
) -> tuple[str, int, str]:
    """Переводит проверенный EN-обзор на русский и проверяет сохранность цитат и отсутствие иероглифов."""
    src = (review_text or "").strip()
    if not src or llm is None:
        return "", 0, "empty"
    src_cites = collections.Counter((aid, page) for _, aid, page in parse_cited_claims(src))
    if not src_cites:
        return "", 0, "empty"

    try:
        translated, tokens = common.ask(llm, TRANSLATE_RU_SYSTEM, src)
    except Exception as e:
        info = classify_bot_error(e, context="translate")
        print(info.log_line)
        if error_out is not None:
            error_out.append(info)
        return "", 0, "llm_error"

    translated = (translated or "").strip()
    if not translated:
        return "", int(tokens or 0), "empty"

    if _CJK_RE.search(translated):
        return "", int(tokens or 0), "cjk_leak"

    dst_cites = collections.Counter((aid, page) for _, aid, page in parse_cited_claims(translated))
    if dst_cites != src_cites:
        return "", int(tokens or 0), "citation_mismatch"
    return translated, int(tokens or 0), ""


_HTTP_STATUS_RE = re.compile(r"\b(?:error\s+code|status(?:_code)?|http)\s*[:=]?\s*(\d{3})\b", re.I)


@dataclass(frozen=True)
class BotErrorInfo:
    error_id: str
    code: str
    http_status: int | None
    exc_type: str
    user_html: str
    log_line: str


def generate_error_id() -> str:
    """Короткий корреляционный ID вида PT-141812-A3F9 для сверки сообщения в Telegram с логом Docker."""
    stamp = datetime.datetime.now().strftime("%d%H%M")
    return f"PT-{stamp}-{uuid.uuid4().hex[:4].upper()}"


def classify_bot_error(
    exc: BaseException,
    *,
    context: str = "pipeline",
    error_id: str | None = None,
) -> BotErrorInfo:
    """Классифицирует исключение бота, присваивает ID ошибки и строит безопасный ответ + лог."""
    eid = error_id or generate_error_id()
    exc_type = type(exc).__name__
    raw_msg = str(exc) or repr(exc)
    low = f"{exc_type} {raw_msg}".lower()

    status: int | None = None
    raw_status = getattr(exc, "status_code", None)
    if isinstance(raw_status, int):
        status = raw_status
    else:
        m = _HTTP_STATUS_RE.search(raw_msg)
        if m:
            status = int(m.group(1))

    if (
        isinstance(exc, UnicodeEncodeError)
        or status in (401, 402, 403)
        or any(k in low for k in ("authentication", "unauthorized", "invalid api key", "insufficient", "balance"))
    ):
        code = "LLM_AUTH_OR_QUOTA"
        title = "Ошибка авторизации или баланса LLM API"
        hint = "Проверьте ключ/лимит API у администратора и повторите позже."
    elif status == 429 or "ratelimit" in low or "rate limit" in low or "too many requests" in low:
        code = "LLM_RATE_LIMIT"
        title = "Превышен лимит запросов к LLM-шлюзу (429)"
        hint = "Подождите 30–60 секунд и повторите запрос."
    elif (
        (status is not None and 500 <= status <= 599)
        or any(k in low for k in ("временно недоступен", "service unavailable", "bad gateway", "overloaded"))
    ):
        code = "LLM_PROVIDER_UNAVAILABLE"
        title = "Временный сбой на стороне LLM-провайдера"
        hint = "Повторите запрос через 1–2 минуты — все резервные модели сейчас недоступны."
    elif isinstance(exc, TimeoutError) or any(k in low for k in ("timeout", "timed out")):
        code = "LLM_TIMEOUT"
        title = "Превышено время ожидания ответа от LLM"
        hint = "Модель не успела ответить вовремя — попробуйте повторить запрос."
    elif any(k in low for k in ("connection", "connecterror", "requestexception", "urlerror", "arxiv", "openalex", "dns")):
        code = "NETWORK_OR_ARXIV_ERROR"
        title = "Сетевая ошибка при обращении к arXiv/OpenAlex или API"
        hint = "Повторите запрос чуть позже."
    else:
        code = "INTERNAL_ERROR"
        title = "Внутренняя ошибка перевода" if context == "translate" else "Внутренняя ошибка конвейера"
        hint = "Попробуйте повторить запрос позже."

    status_tag = f" / HTTP {status}" if status is not None else ""
    refund_note = (
        "Лимит возвращён. "
        if context == "pipeline"
        else "Вы можете нажать кнопку перевода ещё раз или использовать английский оригинал выше. "
    )
    user_html = (
        f"⚠️ <b>{html.escape(title)}</b>\n"
        f"{refund_note}{html.escape(hint)}\n"
        f"<i>Код: <code>{code}{status_tag}</code> · ID: <code>{html.escape(eid)}</code></i>"
    )
    safe_snippet = re.sub(r"Bearer\s+\S+", "Bearer ***", repr(exc))[:240]
    log_line = (
        f"[Bot][{eid}] context={context} code={code} status={status} "
        f"exc={exc_type}: {safe_snippet}"
    )
    return BotErrorInfo(
        error_id=eid,
        code=code,
        http_status=status,
        exc_type=exc_type,
        user_html=user_html,
        log_line=log_line,
    )


def format_translation_html(translated_text: str, query: str, tokens: int = 0) -> str:
    """Форматирует русский перевод для Telegram с кликабельными #page=N ссылками и честным дисклеймером."""
    header = f"🇷🇺 <b>Перевод обзора PaperTrace:</b> {html.escape(query)}\n\n"
    body_html = linkify_citations_html(translated_text)
    cost_line = ""
    if tokens > 0:
        est_rub = tokens / 1000.0 * QWEN_RUB_PER_1K
        cost_line = f"\n<i>Токенов на перевод: {tokens:,} (~{est_rub:.2f} ₽)</i>".replace(",", " ")
    return header + body_html + "\n\n" + TRANSLATE_DISCLAIMER_HTML + cost_line


_ATOMIC_HTML_TOKEN_RE = re.compile(
    r"<a\b[^>]*>.*?</a>|<b>.*?</b>|<i>.*?</i>|<code>.*?</code>|\S+|\s+",
    re.DOTALL,
)


def _safe_slice_plain(token: str, limit: int) -> list[str]:
    """Если один токен длиннее limit, снимаем HTML-теги и режем безопасно без обрыва &entity;."""
    plain = html.escape(html.unescape(re.sub(r"<[^>]+>", "", token)))
    pieces: list[str] = []
    while len(plain) > limit:
        cut = limit
        amp = plain.rfind("&", max(0, cut - 10), cut)
        if amp != -1 and ";" not in plain[amp:cut]:
            cut = amp if amp > 0 else limit
        pieces.append(plain[:cut])
        plain = plain[cut:]
    if plain:
        pieces.append(plain)
    return pieces


def split_html_message(text: str, limit: int = TELEGRAM_MSG_LIMIT) -> list[str]:
    """Режет длинный HTML-текст на куски <= limit по абзацам/строкам, не разрывая <a>/<b>/<i>/<code>."""
    limit = max(1, int(limit))
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    cur = ""
    for para in text.split("\n\n"):
        sep = "\n\n" if cur else ""
        if len(cur) + len(sep) + len(para) <= limit:
            cur += sep + para
            continue
        if cur:
            chunks.append(cur)
            cur = ""
        if len(para) <= limit:
            cur = para
            continue
        for line in para.split("\n"):
            lsep = "\n" if cur else ""
            if len(cur) + len(lsep) + len(line) <= limit:
                cur += lsep + line
            else:
                if cur:
                    chunks.append(cur)
                    cur = ""
                if len(line) <= limit:
                    cur = line
                else:
                    parts = _ATOMIC_HTML_TOKEN_RE.findall(line)
                    for part in parts:
                        if len(cur) + len(part) <= limit:
                            cur += part
                        else:
                            if cur.strip():
                                chunks.append(cur.strip())
                            part_clean = part.lstrip()
                            if len(part_clean) <= limit:
                                cur = part_clean
                            else:
                                sliced = _safe_slice_plain(part_clean, limit)
                                chunks.extend(sliced[:-1])
                                cur = sliced[-1] if sliced else ""
    if cur.strip():
        chunks.append(cur.strip())
    return chunks or [text[:limit]]


def validate_query(raw_query: str) -> tuple[str, str | None]:
    """Нормализует тему и отклоняет слишком короткие или длинные (padding-спам > MAX_QUERY_LEN) запросы."""
    query = " ".join((raw_query or "").split()).strip()
    if len(query) < MIN_QUERY_LEN:
        return (
            "",
            f"Слишком короткая тема (минимум {MIN_QUERY_LEN} символов). Пример:\n"
            "<code>/review Evaluating RAG systems with LLM-as-a-judge</code>",
        )
    if len(query) > MAX_QUERY_LEN:
        return (
            "",
            f"⚠️ Запрос слишком длинный ({len(query)} символов, максимум {MAX_QUERY_LEN}). "
            "Сформулируйте тему научного обзора короче.",
        )
    return query, None


class UsageTracker:
    """Дневные лимиты на пользователя с атомарным сохранением в JSON (переживает рестарт VPS)."""

    def __init__(self, path: str = USAGE_PATH, daily_limit: int = 3, admin_ids: set[int] | None = None):
        self.path = path
        self.daily_limit = max(0, int(daily_limit))
        self.admin_ids = set(admin_ids or ())
        self._data: dict[str, dict[str, int]] = self._load()

    def _today(self) -> str:
        return datetime.date.today().isoformat()

    def _load(self) -> dict[str, dict[str, int]]:
        if not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _save(self) -> None:
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # Храним только последние 14 дней, чтобы файл не раздувался
        cutoff = (datetime.date.today() - datetime.timedelta(days=14)).isoformat()
        trimmed = {d: v for d, v in self._data.items() if d >= cutoff}
        self._data = trimmed
        tmp = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(trimmed, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def is_admin(self, user_id: int) -> bool:
        return int(user_id) in self.admin_ids

    def used_today(self, user_id: int) -> int:
        return int(self._data.get(self._today(), {}).get(str(user_id), 0))

    def remaining(self, user_id: int) -> int:
        if self.is_admin(user_id):
            return 999
        return max(0, self.daily_limit - self.used_today(user_id))

    def can_use(self, user_id: int) -> bool:
        return self.is_admin(user_id) or self.used_today(user_id) < self.daily_limit

    def consume(self, user_id: int) -> str:
        today = self._today()
        if self.is_admin(user_id):
            return today
        day = self._data.setdefault(today, {})
        uid = str(user_id)
        day[uid] = int(day.get(uid, 0)) + 1
        self._save()
        return today

    def refund(self, user_id: int, day: str | None = None) -> None:
        if self.is_admin(user_id):
            return
        target_day = day or self._today()
        bucket = self._data.get(target_day, {})
        uid = str(user_id)
        cur = int(bucket.get(uid, 0))
        if cur > 0:
            bucket[uid] = cur - 1
            self._save()


def prune_pdf_cache(pdf_dir: str = PDF_DIR, max_mb: int = 1000) -> tuple[int, float]:
    """LRU-очистка PDF-кэша: если папка превышает max_mb, удаляет самые старые по mtime файлы."""
    if max_mb <= 0 or not os.path.isdir(pdf_dir):
        return 0, 0.0
    entries: list[tuple[float, int, str]] = []
    total_bytes = 0
    for name in os.listdir(pdf_dir):
        if not name.lower().endswith(".pdf"):
            continue
        full = os.path.join(pdf_dir, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        entries.append((st.st_mtime, st.st_size, full))
        total_bytes += st.st_size

    limit_bytes = max_mb * 1024 * 1024
    if total_bytes <= limit_bytes:
        return 0, round(total_bytes / (1024 * 1024), 1)

    target_bytes = int(limit_bytes * 0.85)
    entries.sort(key=lambda x: x[0])  # старые первыми
    removed = 0
    for _, sz, path in entries:
        if total_bytes <= target_bytes:
            break
        try:
            os.remove(path)
            total_bytes -= sz
            removed += 1
        except OSError:
            continue
    return removed, round(total_bytes / (1024 * 1024), 1)


def log_session(record: dict[str, Any], path: str = SESSIONS_LOG_PATH) -> None:
    """Пишет JSONL-лог каждого обзора для аудита и воспроизводимости."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = {"timestamp": datetime.datetime.now().isoformat(timespec="seconds"), **record}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# 2. СЕРВЕРНЫЙ RUNTIME (aiogram 3 + очередь 1 воркер)
# ---------------------------------------------------------------------------
@dataclass
class ReviewJob:
    user_id: int
    chat_id: int
    status_msg_id: int
    query: str
    consumed_day: str = ""
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    cancel_event: threading.Event = field(default_factory=threading.Event)
    cancelled: bool = False
    refunded: bool = False


async def run_bot() -> None:
    from aiogram import Bot, Dispatcher, F, Router
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
    from aiogram.filters import Command, CommandStart
    from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

    from agent_graph import run_pipeline

    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("ОСТАНОВ: не задан TELEGRAM_BOT_TOKEN в .env")
    # Авто-фолбэк моделей включается ТОЛЬКО в продакшн Telegram-боте (eval_benchmark остаётся строго на qwen)
    common.enable_runtime_fallback(True)
    if common.get_llm() is None:
        raise SystemExit("ОСТАНОВ: не настроена LLM (LLM_API_KEY / LLM_BASE_URL / LLM_MODEL в .env)")

    daily_limit = int(os.getenv("BOT_DAILY_LIMIT", "3") or "3")
    admin_ids = parse_admin_ids(os.getenv("BOT_ADMIN_IDS"))
    pdf_max_mb = int(os.getenv("BOT_PDF_CACHE_MAX_MB", "1000") or "1000")

    tracker = UsageTracker(USAGE_PATH, daily_limit=daily_limit, admin_ids=admin_ids)
    queue: asyncio.Queue[ReviewJob] = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
    active_job: list[ReviewJob | None] = [None]
    jobs_by_id: dict[str, ReviewJob] = {}
    pending_enqueues = [0]
    review_cache: collections.OrderedDict[str, tuple[str, str]] = collections.OrderedDict()
    translating_ids: set[str] = set()

    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    router = Router()
    dp.include_router(router)

    def _refund_once(job: ReviewJob) -> None:
        if job.refunded:
            return
        job.refunded = True
        try:
            tracker.refund(job.user_id, day=job.consumed_day)
        except Exception as ref_err:
            print(f"[Bot] refund error: {ref_err!r}")

    def _active_queued_count() -> int:
        return sum(1 for j in jobs_by_id.values() if not j.cancelled and j is not active_job[0])

    def _cache_review(key: str, query: str, raw_review: str) -> None:
        review_cache[key] = (query, raw_review)
        review_cache.move_to_end(key)
        while len(review_cache) > REVIEW_CACHE_MAX:
            review_cache.popitem(last=False)

    def _translate_keyboard(rev_key: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🇷🇺 Перевести на русский", callback_data=f"tr:{rev_key}")]
            ]
        )

    def _cancel_keyboard(job_id: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отменить обзор", callback_data=f"cancel:{job_id}")]
            ]
        )

    def _demo_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=f"▶️ {label}", callback_data=cb)]
                for cb, label, _ in DEMO_TOPICS
            ]
        )

    def _to_plain(text: str) -> str:
        return html.unescape(re.sub(r"<[^>]+>", "", text))[:TELEGRAM_MSG_LIMIT]

    async def _safe_send(chat_id: int, text: str, *, reply_markup: Any = None) -> bool:
        for attempt in range(2):
            try:
                await bot.send_message(
                    chat_id, text, disable_web_page_preview=True, reply_markup=reply_markup,
                )
                return True
            except TelegramRetryAfter as e:
                await asyncio.sleep(min(float(e.retry_after) + 0.5, 10.0))
            except TelegramBadRequest as e:
                print(f"[Bot] send_message bad request ({e!r}) — fallback на plain text")
                try:
                    await bot.send_message(
                        chat_id, _to_plain(text), parse_mode=None,
                        disable_web_page_preview=True, reply_markup=reply_markup,
                    )
                    return True
                except Exception as inner:
                    print(f"[Bot] send plain fallback failed: {inner!r}")
                    return False
            except Exception as e:
                if attempt == 1:
                    print(f"[Bot] send_message error: {e!r}")
                    return False
                await asyncio.sleep(1.0)
        return False

    async def _safe_edit(
        chat_id: int,
        msg_id: int,
        text: str,
        *,
        fallback_to_send: bool = False,
        reply_markup: Any = None,
    ) -> bool:
        for attempt in range(2):
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=text,
                    disable_web_page_preview=True,
                    reply_markup=reply_markup,
                )
                return True
            except TelegramRetryAfter as e:
                await asyncio.sleep(min(float(e.retry_after) + 0.5, 10.0))
            except TelegramBadRequest as e:
                if "message is not modified" in str(e).lower():
                    return True
                print(f"[Bot] edit_message_text bad request ({e!r}) — fallback на plain text")
                try:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=msg_id,
                        text=_to_plain(text),
                        parse_mode=None,
                        disable_web_page_preview=True,
                        reply_markup=reply_markup,
                    )
                    return True
                except Exception as inner:
                    print(f"[Bot] plain fallback failed: {inner!r}")
                    break
            except Exception as e:
                if attempt == 1:
                    print(f"[Bot] edit_message_text error: {e!r}")
                else:
                    await asyncio.sleep(1.0)
        if fallback_to_send:
            return await _safe_send(chat_id, text, reply_markup=reply_markup)
        return False

    async def _enqueue_review(user_id: int, chat_id: int, raw_query: str) -> None:
        query, err = validate_query(raw_query)
        if err:
            await bot.send_message(chat_id, err)
            return

        if not tracker.can_use(user_id):
            await bot.send_message(
                chat_id,
                f"⏳ Достигнут дневной лимит ({tracker.daily_limit} обзора/день). Попробуйте завтра.",
            )
            return

        if queue.qsize() + pending_enqueues[0] >= QUEUE_MAXSIZE:
            await bot.send_message(chat_id, "⏳ Очередь переполнена, попробуйте через пару минут.")
            return

        # Резервируем место и квоту синхронно до любого await, чтобы исключить TOCTOU
        pending_enqueues[0] += 1
        try:
            try:
                consumed_day = tracker.consume(user_id)
            except Exception as e:
                print(f"[Bot] usage save error: {e!r}")
                await bot.send_message(chat_id, "⚠️ Временная ошибка хранилища квот, попробуйте позже.")
                return
            pos = _active_queued_count() + (1 if active_job[0] is not None else 0) + pending_enqueues[0]
            rem = tracker.remaining(user_id)
            job_id = uuid.uuid4().hex[:8]
            try:
                status_msg = await bot.send_message(
                    chat_id,
                    f"📥 <b>Тема принята:</b> {html.escape(query)}\n"
                    f"Позиция в очереди: <b>#{pos}</b> · Осталось обзоров сегодня: {rem}\n"
                    "<i>Обычно полный проверенный обзор занимает 2–4 минуты.</i>",
                    reply_markup=_cancel_keyboard(job_id),
                )
                job = ReviewJob(
                    user_id=user_id, chat_id=chat_id, status_msg_id=status_msg.message_id,
                    query=query, consumed_day=consumed_day, job_id=job_id,
                )
                jobs_by_id[job.job_id] = job
                queue.put_nowait(job)
            except Exception as e:
                jobs_by_id.pop(job_id, None)
                print(f"[Bot] enqueue failed ({e!r}) — возвращаю лимит")
                try:
                    tracker.refund(user_id, day=consumed_day)
                except Exception as re_err:
                    print(f"[Bot] refund failed: {re_err!r}")
        finally:
            pending_enqueues[0] = max(0, pending_enqueues[0] - 1)

    async def _cancel_job(job: ReviewJob) -> str:
        if job.cancelled:
            return "already"
        job.cancelled = True
        job.cancel_event.set()
        if active_job[0] is job:
            await _safe_edit(
                job.chat_id,
                job.status_msg_id,
                f"⏹️ <b>Останавливаю обзор:</b> {html.escape(job.query)}\n"
                "<i>Завершаю текущий шаг (обычно несколько секунд)...</i>",
                reply_markup=None,
            )
            return "running"
        jobs_by_id.pop(job.job_id, None)
        _refund_once(job)
        await _safe_edit(
            job.chat_id,
            job.status_msg_id,
            f"🛑 <b>Обзор отменён:</b> {html.escape(job.query)}\n"
            "<i>Задача удалена из очереди, дневной лимит возвращён.</i>",
            reply_markup=None,
        )
        try:
            log_session({
                "user_id": job.user_id,
                "query": job.query,
                "status": "cancelled_queued",
                "latency_sec": 0.0,
            })
        except Exception as log_err:
            print(f"[Bot] cancel log_session error: {log_err!r}")
        return "queued"

    async def _worker() -> None:
        loop = asyncio.get_running_loop()
        while True:
            job = await queue.get()
            if job.cancelled or job.cancel_event.is_set():
                jobs_by_id.pop(job.job_id, None)
                _refund_once(job)
                queue.task_done()
                continue
            active_job[0] = job
            t0 = time.time()
            done_evt = threading.Event()
            pending_edits: set[asyncio.Task[Any]] = set()
            seen_steps: list[tuple[str, int]] = []

            async def _flush_pending_edits() -> None:
                if pending_edits:
                    for t in list(pending_edits):
                        t.cancel()
                    await asyncio.gather(*list(pending_edits), return_exceptions=True)
                    pending_edits.clear()

            try:
                await _safe_edit(
                    job.chat_id,
                    job.status_msg_id,
                    f"🔬 <b>Запускаю конвейер PaperTrace:</b> {html.escape(job.query)}\n\n"
                    "1/6 🛡️ Проверка безопасности запроса...",
                    reply_markup=_cancel_keyboard(job.job_id),
                )
                last_edit = [time.time()]

                def _on_step(
                    node_name: str,
                    _update: dict[str, Any],
                    *,
                    _job: ReviewJob = job,
                    _seen: list[tuple[str, int]] = seen_steps,
                    _last: list[float] = last_edit,
                    _done: threading.Event = done_evt,
                    _edits: set[asyncio.Task[Any]] = pending_edits,
                ) -> None:
                    if _done.is_set() or _job.cancelled or _job.cancel_event.is_set():
                        return
                    label = STEP_LABELS.get(node_name, f"• {node_name}")
                    idx = next((i for i, (lbl, _) in enumerate(_seen) if lbl == label), None)
                    if idx is None:
                        _seen.append((label, 1))
                    else:
                        _seen[idx] = (label, _seen[idx][1] + 1)
                    now = time.time()
                    if now - _last[0] >= PROGRESS_MIN_INTERVAL_SEC:
                        _last[0] = now
                        rendered_steps = [
                            lbl if cnt == 1 else f"{lbl} (повтор {cnt})"
                            for lbl, cnt in _seen
                        ]
                        progress_text = (
                            f"🔬 <b>Готовлю обзор:</b> {html.escape(_job.query)}\n\n"
                            + "\n".join(rendered_steps)
                        )

                        def _schedule(txt: str = progress_text, j: ReviewJob = _job) -> None:
                            if _done.is_set() or j.cancelled or j.cancel_event.is_set():
                                return
                            t = loop.create_task(
                                _safe_edit(
                                    j.chat_id, j.status_msg_id, txt,
                                    reply_markup=_cancel_keyboard(j.job_id),
                                )
                            )
                            _edits.add(t)
                            t.add_done_callback(_edits.discard)

                        try:
                            loop.call_soon_threadsafe(_schedule)
                        except RuntimeError:
                            pass

                result = await asyncio.to_thread(
                    run_pipeline, job.query, True, True,
                    on_step=_on_step, cancel_event=job.cancel_event,
                )
                if job.cancelled or job.cancel_event.is_set():
                    raise common.PipelineCancelled("cancelled")
                done_evt.set()
                # Дожидаемся/отменяем незавершённые фоновые правки прогресса, чтобы они не затёрли финальный обзор
                await _flush_pending_edits()

                parsed_final = parse_cited_claims(result.get("final_review", ""))
                status = (
                    "guard_blocked" if not result.get("is_safe_query", True)
                    else ("ok" if parsed_final else "no_sources")
                )
                tr_markup = None
                if status == "ok":
                    rev_key = f"{job.chat_id}:{job.status_msg_id}"
                    _cache_review(rev_key, job.query, result.get("final_review", ""))
                    tr_markup = _translate_keyboard(rev_key)

                rendered = format_review_html(result, job.query)
                parts = split_html_message(rendered)
                first_markup = tr_markup if len(parts) == 1 else None
                delivered = await _safe_edit(
                    job.chat_id, job.status_msg_id, parts[0],
                    fallback_to_send=True, reply_markup=first_markup,
                )
                for idx, extra in enumerate(parts[1:], start=1):
                    part_markup = tr_markup if idx == len(parts) - 1 else None
                    await _safe_send(job.chat_id, extra, reply_markup=part_markup)
                try:
                    log_session({
                        "user_id": job.user_id,
                        "query": job.query,
                        "status": status if delivered else "delivery_failed",
                        "claims": len(parsed_final),
                        "cited_ids": list(dict.fromkeys(aid for _, aid, _ in parsed_final)),
                        "synthesis_used": bool(result.get("synthesis_used")),
                        "review_text": (result.get("final_review") or "")[:4000],
                        "latency_sec": round(time.time() - t0, 1),
                        "total_tokens": int(result.get("total_tokens", 0) or 0),
                    })
                except Exception as log_err:
                    print(f"[Bot] log_session error: {log_err!r}")
                try:
                    removed, rem_mb = prune_pdf_cache(PDF_DIR, pdf_max_mb)
                    if removed:
                        print(f"[Bot] PDF cache pruned: -{removed} files, remaining {rem_mb} MB")
                except Exception as prune_err:
                    print(f"[Bot] prune_pdf_cache error: {prune_err!r}")
            except common.PipelineCancelled:
                done_evt.set()
                await _flush_pending_edits()
                _refund_once(job)
                print(f"[Bot] pipeline cancelled by user={job.user_id} | query={job.query!r}")
                await _safe_edit(
                    job.chat_id,
                    job.status_msg_id,
                    f"🛑 <b>Обзор отменён:</b> {html.escape(job.query)}\n"
                    "<i>Прогон остановлен, дневной лимит возвращён.</i>",
                    fallback_to_send=True,
                    reply_markup=None,
                )
                try:
                    log_session({
                        "user_id": job.user_id,
                        "query": job.query,
                        "status": "cancelled",
                        "latency_sec": round(time.time() - t0, 1),
                    })
                except Exception as log_err:
                    print(f"[Bot] cancel log_session failed: {log_err!r}")
            except asyncio.CancelledError:
                done_evt.set()
                job.cancel_event.set()
                _refund_once(job)
                raise
            except Exception as e:
                done_evt.set()
                await _flush_pending_edits()
                _refund_once(job)
                err_info = classify_bot_error(e, context="pipeline")
                print(f"{err_info.log_line} | query={job.query!r}")
                await _safe_edit(
                    job.chat_id,
                    job.status_msg_id,
                    err_info.user_html,
                    fallback_to_send=True,
                    reply_markup=None,
                )
                try:
                    log_session({
                        "user_id": job.user_id,
                        "query": job.query,
                        "status": "error",
                        "error_id": err_info.error_id,
                        "error_code": err_info.code,
                        "http_status": err_info.http_status,
                        "error": err_info.log_line[:240],
                        "latency_sec": round(time.time() - t0, 1),
                    })
                except Exception as log_err:
                    print(f"[Bot] error log_session failed: {log_err!r}")
            finally:
                done_evt.set()
                jobs_by_id.pop(job.job_id, None)
                active_job[0] = None
                queue.task_done()

    @router.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        rem = tracker.remaining(uid)
        await message.answer(
            "<b>PaperTrace</b> — мультиагентный генератор проверяемых научных литобзоров по arXiv.\n\n"
            "Каждое утверждение сверяется кодом с конкретной страницей скачанного PDF — ссылка ведёт прямо на неё.\n\n"
            "<b>Как пользоваться:</b>\n"
            "• Напишите тему обзора (лучше на английском) или команду <code>/review &lt;тема&gt;</code>\n"
            "• <code>/cancel</code> — остановить текущий обзор или убрать запрос из очереди\n"
            "• <code>/status</code> — очередь и ваш остаток лимита\n"
            f"• Лимит: {tracker.daily_limit} обзора/день (осталось сегодня: <b>{rem}</b>)\n\n"
            "Или нажмите готовый пример ниже:",
            reply_markup=_demo_keyboard(),
        )

    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(
            "<b>Команды PaperTrace:</b>\n"
            "• <code>/review &lt;тема&gt;</code> — запустить полный конвейер (поиск → фильтр надёжности → верификация по PDF → синтез)\n"
            "• <code>/cancel</code> — остановить текущий обзор или удалить свой запрос из очереди (лимит вернётся)\n"
            "• <code>/status</code> — текущая очередь и остаток дневного лимита\n"
            "• Можно просто отправить тему обычным сообщением.\n\n"
            "Каждая цитата <code>[arXiv:ID, стр. N]</code> кликабельна и открывает нужную страницу PDF."
        )

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        busy = "да (выполняется обзор)" if active_job[0] is not None else "свободен"
        await message.answer(
            f"📊 <b>Статус PaperTrace:</b>\n"
            f"• Воркер: {busy}\n"
            f"• В очереди: {_active_queued_count()} / {QUEUE_MAXSIZE}\n"
            f"• Ваш остаток на сегодня: <b>{tracker.remaining(uid)}</b> из {tracker.daily_limit}"
        )

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        chat_id = message.chat.id
        is_adm = tracker.is_admin(uid)
        targets = [
            j for j in list(jobs_by_id.values())
            if not j.cancelled and j.chat_id == chat_id and (j.user_id == uid or is_adm)
        ]
        if not targets:
            await message.answer("ℹ️ У вас нет активных или стоящих в очереди обзоров.")
            return
        stopped = 0
        queued = 0
        for job in targets:
            res = await _cancel_job(job)
            if res == "running":
                stopped += 1
            elif res == "queued":
                queued += 1
        parts = []
        if stopped:
            parts.append(f"останавливаю активный прогон ({stopped})")
        if queued:
            parts.append(f"удалено из очереди ({queued})")
        if parts:
            await message.answer("🛑 " + ", ".join(parts).capitalize() + ".")

    @router.callback_query(F.data.startswith("cancel:"))
    async def cb_cancel(callback: CallbackQuery) -> None:
        if not callback.message:
            await callback.answer()
            return
        job_id = (callback.data or "")[7:]
        job = jobs_by_id.get(job_id)
        if job is None or job.cancelled:
            await callback.answer("Этот обзор уже завершён или отменён.")
            try:
                await bot.edit_message_reply_markup(
                    chat_id=callback.message.chat.id,
                    message_id=callback.message.message_id,
                    reply_markup=None,
                )
            except Exception:
                pass
            return
        uid = callback.from_user.id
        if job.user_id != uid and not tracker.is_admin(uid):
            await callback.answer("Вы можете отменить только свой обзор.", show_alert=True)
            return
        res = await _cancel_job(job)
        if res == "running":
            await callback.answer("Останавливаю обзор...")
        elif res == "queued":
            await callback.answer("Запрос удалён из очереди, лимит возвращён.")
        else:
            await callback.answer("Обзор уже отменён.")

    @router.message(Command("review"))
    async def cmd_review(message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        raw = (message.text or "").split(maxsplit=1)
        topic = raw[1] if len(raw) > 1 else ""
        await _enqueue_review(uid, message.chat.id, topic)

    @router.callback_query(F.data.startswith("demo:"))
    async def cb_demo(callback: CallbackQuery) -> None:
        await callback.answer("Запускаю пример...")
        topic = next((t for cb, _, t in DEMO_TOPICS if cb == callback.data), "")
        if topic and callback.message:
            await _enqueue_review(callback.from_user.id, callback.message.chat.id, topic)

    @router.callback_query(F.data.startswith("tr:"))
    async def cb_translate_ru(callback: CallbackQuery) -> None:
        if not callback.message:
            await callback.answer()
            return
        rev_key = (callback.data or "")[3:]
        chat_id = callback.message.chat.id
        if not rev_key.startswith(f"{chat_id}:") or rev_key not in review_cache:
            await callback.answer(
                "Этот обзор уже недоступен для перевода (бот перезапускался). Запустите тему заново.",
                show_alert=True,
            )
            return
        if rev_key in translating_ids:
            await callback.answer("Перевод уже готовится, подождите пару секунд...")
            return

        translating_ids.add(rev_key)
        await callback.answer("Перевожу на русский...")
        try:
            query, raw_review = review_cache[rev_key]
            err_box: list[BotErrorInfo] = []
            translated, tokens, err = await asyncio.to_thread(
                translate_review_to_ru, get_translate_llm(), raw_review, error_out=err_box,
            )
            if err or not translated:
                if err == "citation_mismatch":
                    eid = generate_error_id()
                    print(f"[Bot][{eid}] context=translate code=TRANSLATE_CITATION_MISMATCH query={query!r}")
                    msg = (
                        "⚠️ <b>Автоматический перевод отклонён проверкой ссылок:</b> "
                        "при переводе изменились ID статей или номера страниц. "
                        "Ориентируйтесь на проверенный английский оригинал выше.\n"
                        f"<i>Код: <code>TRANSLATE_CITATION_MISMATCH</code> · ID: <code>{eid}</code></i>"
                    )
                elif err == "cjk_leak":
                    eid = generate_error_id()
                    print(f"[Bot][{eid}] context=translate code=TRANSLATE_CJK_LEAK query={query!r}")
                    msg = (
                        "⚠️ <b>Перевод отклонён проверкой качества:</b> модель вставила посторонние символы. "
                        "Нажмите кнопку ещё раз или используйте английский оригинал выше.\n"
                        f"<i>Код: <code>TRANSLATE_CJK_LEAK</code> · ID: <code>{eid}</code></i>"
                    )
                elif err_box:
                    msg = err_box[0].user_html
                    try:
                        log_session({
                            "user_id": callback.from_user.id,
                            "query": query,
                            "status": "translate_error",
                            "error_id": err_box[0].error_id,
                            "error_code": err_box[0].code,
                            "http_status": err_box[0].http_status,
                        })
                    except Exception:
                        pass
                else:
                    eid = generate_error_id()
                    msg = (
                        "⚠️ Не удалось выполнить перевод (пустой ответ модели). "
                        "Попробуйте нажать кнопку ещё раз или ориентируйтесь на английский оригинал выше.\n"
                        f"<i>Код: <code>TRANSLATE_EMPTY</code> · ID: <code>{eid}</code></i>"
                    )
                await _safe_send(chat_id, msg)
                return

            tr_html = format_translation_html(translated, query, tokens=tokens)
            all_sent = True
            for part in split_html_message(tr_html):
                if not await _safe_send(chat_id, part):
                    all_sent = False
            if all_sent:
                review_cache.pop(rev_key, None)
                try:
                    await bot.edit_message_reply_markup(
                        chat_id=chat_id,
                        message_id=callback.message.message_id,
                        reply_markup=None,
                    )
                except Exception:
                    pass
        finally:
            translating_ids.discard(rev_key)

    @router.message(F.text & ~F.text.startswith("/"))
    async def msg_plain_topic(message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        await _enqueue_review(uid, message.chat.id, message.text or "")

    worker_task = asyncio.create_task(_worker())
    primary_model = (os.getenv("LLM_MODEL") or "").strip()
    fb_models = common.parse_fallback_models(os.getenv("LLM_FALLBACK_MODELS"), primary=primary_model)
    chain_desc = " -> ".join([primary_model, *fb_models]) if primary_model else "n/a"
    print(f"[Bot] PaperTrace bot запущен (limit={daily_limit}/day, pdf_cap={pdf_max_mb} MB, models={chain_desc})")
    try:
        await dp.start_polling(bot)
    finally:
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass
        # Возвращаем лимиты всем задачам, оставшимся в очереди при остановке бота
        while not queue.empty():
            try:
                leftover = queue.get_nowait()
                leftover.cancel_event.set()
                _refund_once(leftover)
                queue.task_done()
            except Exception:
                break
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run_bot())
