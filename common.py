# Файл: common.py
# Общие утилиты. ВЛАДЕЛЕЦ: тимлид. Здесь нет логики узлов, только вспомогательные функции.

import json
import os
import re
import time
import unicodedata
from typing import Dict, List, Tuple

try:  # .env подхватывается автоматически, если установлен python-dotenv
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# Одна граница усечения страницы: и в бою, и при валидации судьи. Разные числа означают,
# что размечают вердикты, которые боевой судья на длинных страницах не выдал бы никогда.
MAX_PAGE_CHARS = 6000

# Единый формат цитаты: "утверждение [arXiv:2411.14199, стр. 3]"
# Расширен: ловит page N / pages N / с. N и круглые скобки — иначе тезисы терялись молча
CITE_RE = re.compile(
    r"[\[(]\s*arXiv\s*:?\s*([^\s,\])]+)\s*[,;]\s*"
    r"(?:стр\.?|с\.?|p(?:age)?s?\.?|pp\.?)\s*(\d+)\s*[\])]?", re.I)


def review_language() -> str:
    return os.getenv("REVIEW_LANG", "English")


_ROLE_PREFIX = {
    "main": "LLM",
    "judge": "JUDGE",
    "judge2": "JUDGE2",
    "arbiter": "ARBITER",
    "redteam": "REDTEAM",
}


def parse_bool(val) -> bool | None:
    """Строгий парсинг булева значения из JSON/CSV: 'false'/'0'/'no' -> False (не bool('false') == True)."""
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        v = val.strip().lower()
        if v in ("true", "1", "yes", "да"):
            return True
        if v in ("false", "0", "no", "нет"):
            return False
    return None


def get_llm(role: str = "main"):
    """Роли: main (LLM_*), judge (JUDGE_*), judge2 (JUDGE2_*), arbiter (ARBITER_*), redteam (REDTEAM_*).
    API_KEY и BASE_URL наследуются от JUDGE_* / LLM_* (один шлюз polza), но для судейских ролей
    модель НИКОГДА не падает обратно на LLM_MODEL — это защищает независимость судьи.
    Возвращает None, если ключ или модель не заданы."""
    if role not in _ROLE_PREFIX:
        raise ValueError(f"Unknown LLM role: {role!r} (expected one of {sorted(_ROLE_PREFIX)})")
    prefix = _ROLE_PREFIX[role]
    is_judge_role = role in ("judge", "judge2", "arbiter")
    api_key = ((os.getenv(f"{prefix}_API_KEY") or "").strip()
               or ((os.getenv("JUDGE_API_KEY") or "").strip() if is_judge_role else "")
               or (os.getenv("LLM_API_KEY") or "").strip())
    # Без молчаливого дефолта на чужой провайдер: нет base_url в .env — значит ключ не настроен,
    # а не «поехали на openrouter» (там polza-ключ даст 401 и ночь умрёт тихо).
    base_url = ((os.getenv(f"{prefix}_BASE_URL") or "").strip()
                or ((os.getenv("JUDGE_BASE_URL") or "").strip() if is_judge_role else "")
                or (os.getenv("LLM_BASE_URL") or "").strip())
    model = (os.getenv(f"{prefix}_MODEL") or "").strip() if is_judge_role else (
        (os.getenv(f"{prefix}_MODEL") or "").strip() or (os.getenv("LLM_MODEL") or "").strip())
    if not api_key or not model or not base_url:
        return None
    from langchain_openai import ChatOpenAI  # импорт здесь, чтобы тесты работали без библиотеки
    from pydantic import SecretStr
    req_timeout = 150 if role == "arbiter" else 90
    # max_retries=0: ретраями управляет только ask(), без умножения 4x4=16 на зависшем шлюзе.
    return ChatOpenAI(api_key=SecretStr(api_key), base_url=base_url, model=model,
                      temperature=0.0, timeout=req_timeout, max_retries=0)


_NON_RETRYABLE_STATUSES = {400, 401, 403, 404, 422}


def ask(llm, system: str, user: str, *, sleep_sec: float | None = None) -> Tuple[str, int]:
    """Один вызов LLM с ретраями (переживает 429/5xx шлюза, не тратит время на 4xx).
    Возвращает (текст ответа, число токенов)."""
    from langchain_core.messages import HumanMessage, SystemMessage
    resp = None
    for attempt in range(4):
        try:
            resp = llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])
            break
        except KeyboardInterrupt:
            raise
        except Exception as e:
            status = getattr(e, "status_code", None)
            if status in _NON_RETRYABLE_STATUSES or attempt == 3:
                raise
            wait = 5 * (2 ** attempt)  # 5, 10, 20 с
            print(f"[LLM] {type(e).__name__}, ретрай через {wait} с")
            time.sleep(wait)
    assert resp is not None
    meta = getattr(resp, "usage_metadata", None) or {}
    resp_meta = getattr(resp, "response_metadata", None) or {}
    token_usage = resp_meta.get("token_usage") or {}
    tokens = meta.get("total_tokens") or token_usage.get("total_tokens", 0)
    if sleep_sec is not None:
        pause = float(sleep_sec)
    else:
        try:
            pause = float((os.getenv("LLM_SLEEP") or "0").strip() or 0)
        except ValueError:
            pause = 0.0
    if pause > 0:
        time.sleep(pause)  # защита от лимитов шлюза
    return str(resp.content), int(tokens or 0)


def _try_parse_json(raw: str):
    for candidate in (raw, re.sub(r",\s*([}\]])", r"\1", raw)):
        try:
            return json.loads(candidate)
        except Exception:
            pass
    return None


def _is_trivial_num_list(obj) -> bool:
    return isinstance(obj, list) and bool(obj) and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in obj)


def extract_json(text: str):
    """Достаёт JSON из ответа модели (<think>-блоки, ```json-обёртки, висячие запятые, текст вокруг).
    Не перехватывает ссылки вида [1] / [2401.00001] в прозе перед реальным JSON-объектом/массивом."""
    if not text:
        return None
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I).strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I).strip()
    direct = _try_parse_json(t)
    if isinstance(direct, (dict, list)):
        return direct

    # Сначала проверяем внутренние ```json ... ``` блоки (иначе '[1]' в прозе перед блоком перехватит парсер)
    for m in re.finditer(r"```(?:json)?\s*(.*?)```", cleaned, flags=re.S | re.I):
        block = _try_parse_json(m.group(1).strip())
        if isinstance(block, (dict, list)):
            return block

    fixed = re.sub(r",\s*([}\]])", r"\1", t)
    dec = json.JSONDecoder()
    fallback_obj = None
    for i, ch in enumerate(fixed):
        if ch in "{[":
            try:
                obj, _ = dec.raw_decode(fixed[i:])
            except Exception:
                continue
            if not isinstance(obj, (dict, list)):
                continue
            if isinstance(obj, dict) and obj:
                return obj
            if isinstance(obj, list) and obj and not _is_trivial_num_list(obj):
                return obj
            if fallback_obj is None:
                fallback_obj = obj
    return fallback_obj


def normalize_text(s: str) -> str:
    """Нижний регистр, только буквы и цифры. Нужно, чтобы сравнивать цитату с текстом PDF
    (в PDF бывают переносы строк, дефисы, лишние пробелы и лигатуры ﬁ/ﬂ/ﬀ).
    NFKC, а не NFKD: он раскрывает лигатуры, но не разбирает кириллицу. После NFKD «ё» превращалась
    в «е» плюс невидимый надстрочный знак, тот вырезался в пробел, и русские цитаты не находились бы."""
    s = unicodedata.normalize("NFKC", s).lower().replace("-\n", "").replace("- ", "")
    return re.sub(r"[^0-9a-zа-яё]+", " ", s).strip()


def quote_in_text(quote: str, text: str, min_len: int = 12) -> bool:
    """Программная проверка: цитата реально встречается в тексте страницы."""
    q = normalize_text(quote or "")
    if len(q) < min_len:
        return False
    return q in normalize_text(text or "")


def normalize_arxiv_id(raw) -> str:
    """'arXiv:arXiv:2408.07413v2' -> '2408.07413'.

    Модель возвращает id с префиксом (он есть в заголовке фрагмента), format_claims добавляет
    свой — двойной префикс не находил статью и обнулял все три метрики ячейки.
    """
    s = str(raw or "").strip()
    while s.lower().startswith("arxiv:"):
        s = s[6:].strip()
    return re.sub(r"v\d+$", "", s, flags=re.I)


_LEADING_HEADING_RE = re.compile(r"^(?:\*\*[^*\n]{2,120}\*\*\s*\n+)+")


def parse_cited_claims(text: str) -> List[Tuple[str, str, int]]:
    """Режет текст на (утверждение, arxiv_id, страница) по тегам [arXiv:ID, стр. N].
    Ведущие Markdown-заголовки секций (**...**) и экранирующие '\\' (Kimi) отрезаются.
    Текст после последнего тега игнорируется."""
    claims, pos = [], 0
    for m in CITE_RE.finditer(text or ""):
        claim = text[pos:m.start()].strip(" \n\t\r.;?!)]\\")
        claim = _LEADING_HEADING_RE.sub("", claim).strip(" \n\t\r.;?!)]\\")
        if claim:
            claims.append((claim, normalize_arxiv_id(m.group(1)), int(m.group(2))))
        pos = m.end()
    return claims


def format_claims(items: List[Dict]) -> str:
    """[{'text','arxiv_id','page'}] -> единый текст с цитатами."""
    return " ".join(f"{i['text'].strip().rstrip('.')} "
                    f"[arXiv:{normalize_arxiv_id(i['arxiv_id'])}, стр. {i['page']}]." for i in items)
