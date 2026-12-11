from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware


app = FastAPI(title="LuyenPhanXa Chinese Learning Tools", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

HANZII_URL = "https://api2.hanzii.net/api/search/all/vi/word/"
HANZII_LOGIN_URL = "https://api.hanzii.net/api/account/login"
HANZII_CATEGORY_URL = "https://api.hanzii.net/api/category/"
HANZII_NOTEBOOK_CREATE_URL = "https://api.hanzii.net/api/notebooks/create"
HANZII_TOPICS_URL = "https://hanzii.net/db/topics/vi.json"
HANZII_RADICAL_DICT_URL = "https://hanzii.net/db/radicalDict.json"
SYNC_CATEGORY_ID = 623201
COMPOUND_MIN_SEARCH_POPULARITY = 50
COMPOUND_MAX_RANK = 50000
COMPOUND_MAX_CANDIDATES = 3000
COMPOUND_MIN_LENGTH = 2
COMPOUND_MAX_LENGTH = 4
COMPOUND_RULE_VERSION = "hanzii-popular-compounds-2-4-v2"


def _resolve_sync_dir() -> Path:
    configured = os.getenv("LUYEN_PHAN_XA_SYNC_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    local = Path(__file__).resolve().parent / "Sync"
    if local.is_dir():
        return local
    shared = Path(r"D:\ChineseLearning\Sync")
    if shared.is_dir():
        return shared
    return local


SYNC_DIR = _resolve_sync_dir()
TOPIC_LABELS: dict[str, str] = {}
RADICAL_BY_KANJI: dict[str, list[str]] | None = None
RADICAL_CACHE_LOCK = asyncio.Lock()
HANZII_KEY = r"kbJUUv4Hm2v9c+bwo5n<z5sdWinAdbYoxrMeZyechU$a<%/\VKN-cA3<9L>>hsDjW2gz7zfDV~/eMjahDwN?Ak=gca>Wg9=5ZHRN"
HANZII_AES_KEY = hashlib.sha256(HANZII_KEY.encode("utf-8")).digest()
SENTENCE_RE = re.compile(r"(?<=[\u3002\uff01\uff1f!?;\uff1b])")
CHINESE_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")

try:
    import jieba
except Exception:
    jieba = None


def _values(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    return str(value or "").strip()


def _is_cjk_character(value: str) -> bool:
    code = ord(value) if value else 0
    return 0x3400 <= code <= 0x4DBF or 0x4E00 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF


def _cjk_characters(value: Any) -> list[str]:
    return [character for character in _text(value) if _is_cjk_character(character)]


async def _hanzii_radical_breakdown(term: str) -> dict[str, Any]:
    global RADICAL_BY_KANJI
    normalized = "".join(_cjk_characters(term))
    if not normalized:
        return {"word": "", "characters": []}

    if RADICAL_BY_KANJI is None:
        async with RADICAL_CACHE_LOCK:
            if RADICAL_BY_KANJI is None:
                async with httpx.AsyncClient(
                    timeout=20,
                    headers=_hanzii_common_headers(),
                    trust_env=False,
                ) as client:
                    response = await client.get(HANZII_RADICAL_DICT_URL)
                    response.raise_for_status()
                    payload = response.json()
                raw = payload.get("byKanji") if isinstance(payload, dict) else {}
                if not isinstance(raw, dict):
                    raise HTTPException(status_code=502, detail="Hanzii không trả về dữ liệu bộ phận chữ.")
                RADICAL_BY_KANJI = {
                    str(character): [
                        _text(component)
                        for component in components
                        if _text(component)
                    ]
                    for character, components in raw.items()
                    if isinstance(components, list)
                }

    characters = []
    for character in normalized:
        parts = (RADICAL_BY_KANJI or {}).get(character) or [character]
        characters.append({"character": character, "radicals": list(dict.fromkeys(parts))})
    return {"word": normalized, "characters": characters}


def _first(obj: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in obj and obj[name] not in (None, ""):
            return obj[name]
    return ""


def _find_token(value: Any) -> str:
    if isinstance(value, dict):
        for name in ("token", "access_token", "accessToken", "jwt", "api_token"):
            candidate = value.get(name)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        for child in value.values():
            token = _find_token(child)
            if token:
                return token
    elif isinstance(value, list):
        for child in value:
            token = _find_token(child)
            if token:
                return token
    return ""


def _hanzii_common_headers() -> dict[str, str]:
    return {
        "Accept": "application/json",
        "User-Agent": "LuyenPhanXa/ChineseLearning/1.0",
    }


def _hanzii_auth_headers(token: str, bearer: bool = False) -> dict[str, str]:
    headers = _hanzii_common_headers()
    headers["Authorization"] = f"Bearer {token}" if bearer else token
    headers["x-access-token"] = token
    headers["token"] = token
    return headers


def _extract_hanzii_message(body: str) -> str:
    if not body:
        return ""
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        payload = body

    def find_message(value: Any) -> str:
        if isinstance(value, dict):
            for key in ("message", "msg", "error"):
                candidate = value.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
            for child in value.values():
                found = find_message(child)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = find_message(child)
                if found:
                    return found
        return ""

    message = find_message(payload) or (payload if isinstance(payload, str) else "")
    message = str(message).strip()
    return message if len(message) <= 220 else message[:220] + "..."


def _hanzii_error(status_code: int, fallback: str, body: str = "") -> HTTPException:
    if status_code == 401:
        detail = "Phiên Hanzii hết hạn hoặc email/mật khẩu không đúng."
    elif status_code == 403:
        detail = "Hanzii từ chối tài khoản hoặc categoryId này."
    elif status_code == 404:
        detail = "Không tìm thấy categoryId trên Hanzii."
    elif status_code == 429:
        detail = "Hanzii đang giới hạn tần suất. Hãy thử lại sau."
    else:
        detail = f"{fallback} Mã lỗi {status_code}."
    body_message = _extract_hanzii_message(body)
    if body_message and body_message.casefold() not in detail.casefold():
        detail = f"{detail} Hanzii: {body_message}"
    response_status = status_code if status_code in (400, 401, 403, 404, 429) else 502
    return HTTPException(status_code=response_status, detail=detail)


def _category_notebooks(payload: Any) -> list[dict[str, Any]]:
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        result = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        result = payload if isinstance(payload, dict) else {}
    notebooks = result.get("notebooks") or result.get("items") or result.get("words") or []
    if isinstance(notebooks, dict):
        notebooks = [notebooks]
    return [item for item in notebooks if isinstance(item, dict)]


def _sync_meta_file(category_id: int = SYNC_CATEGORY_ID) -> Path:
    return SYNC_DIR / f"hanzii-category-{category_id}-meta.json"


def _topic_file() -> Path:
    return SYNC_DIR / "hanzii-topics-vi.json"


def _read_topic_catalog() -> list[dict[str, Any]]:
    path = _topic_file()
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


def _save_topic_catalog(topics: list[dict[str, Any]]) -> None:
    SYNC_DIR.mkdir(parents=True, exist_ok=True)
    _topic_file().write_text(
        json.dumps(topics, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _apply_topic_catalog(topics: list[dict[str, Any]]) -> None:
    TOPIC_LABELS.clear()
    for item in topics:
        topic_id = _text(item.get("id"))
        name = _text(item.get("name"))
        if topic_id and name:
            TOPIC_LABELS[topic_id] = name


_apply_topic_catalog(_read_topic_catalog())


async def _ensure_topic_catalog(force: bool = False) -> list[dict[str, Any]]:
    cached = _read_topic_catalog()
    if cached and not force:
        _apply_topic_catalog(cached)
        return cached
    try:
        async with httpx.AsyncClient(
            timeout=20,
            headers={"Accept": "application/json", "User-Agent": "LuyenPhanXa/ChineseLearning/1.0"},
            trust_env=False,
        ) as client:
            response = await client.get(HANZII_TOPICS_URL)
            response.raise_for_status()
            payload = response.json()
        topics = [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []
        if topics:
            _save_topic_catalog(topics)
            _apply_topic_catalog(topics)
            return topics
    except (httpx.HTTPError, ValueError, OSError):
        pass
    _apply_topic_catalog(cached)
    return cached


def _word_key(value: Any) -> str:
    return re.sub(r"\s+", "", _text(value)).casefold()


def _format_hsk(value: Any) -> str:
    raw = _text(value)
    if not raw or raw.casefold() in {"0", "none", "null", "chưa phân loại", "bổ sung"}:
        return "Chưa phân loại"
    return raw if raw.lower().startswith("hsk") else f"HSK {raw}"


def _topic_label(topic_id: Any) -> str:
    topic = _text(topic_id)
    if not topic:
        return "Hanzii chưa phân loại"
    parts = [part.strip() for part in re.split(r"[,;|]+", topic) if part.strip()]
    return " · ".join(TOPIC_LABELS.get(part, f"Hanzii #{part}") for part in parts)


def _read_sync_meta(category_id: int = SYNC_CATEGORY_ID) -> dict[str, dict[str, Any]]:
    path = _sync_meta_file(category_id)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        str(key): value
        for key, value in payload.items()
        if isinstance(value, dict)
    }


def _save_sync_meta(category_id: int, metadata: dict[str, dict[str, Any]]) -> None:
    SYNC_DIR.mkdir(parents=True, exist_ok=True)
    _sync_meta_file(category_id).write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _sync_rows(
    payload: Any,
    metadata: dict[str, dict[str, Any]] | None = None,
) -> list[list[str]]:
    rows: list[list[str]] = []
    seen: set[str] = set()
    metadata = metadata or {}
    for item in _category_notebooks(payload):
        if item.get("deleted") is True:
            continue
        word = _text(_first(item, "n_word", "word", "term"))
        key = _word_key(word)
        if not word or key in seen:
            continue
        seen.add(key)
        enriched = metadata.get(key) or {}
        pinyin = _text(_first(item, "pinyin", "pinyinNoTone"))
        meaning = _text(_first(item, "mean", "meaning", "vietnamese"))
        hsk = _format_hsk(
            enriched.get("hskLevel")
            or _first(item, "hskLevel", "hsk", "level")
        )
        topic_id = _text(
            enriched.get("topicId")
            or _first(item, "topic", "topicId", "topic_id")
        )
        topic = _topic_label(topic_id) if topic_id else (_text(enriched.get("topicLabel")) or _topic_label(topic_id))
        word_type = _text(enriched.get("wordType")) or _word_type(word)
        source = _text(enriched.get("source")) or "Hanzii"
        popularity = enriched.get("popularity")
        popularity_search = _popularity_search(popularity)
        rank = _popularity_rank(enriched.get("rank"))
        rows.append([
            topic,
            word,
            pinyin,
            meaning,
            hsk,
            word_type,
            topic_id,
            source,
            str(popularity_search) if popularity_search is not None else "",
            str(rank) if rank is not None else "",
        ])
    return rows


def _hsk_pages(rows: list[list[str]]) -> list[dict[str, Any]]:
    counts: dict[int, int] = {}
    for row in rows:
        match = re.search(r"(?:HSK\s*)?(\d)", str(row[4] if len(row) > 4 else ""), re.IGNORECASE)
        if match:
            level = int(match.group(1))
            counts[level] = counts.get(level, 0) + 1
    pages = [
        {"level": level, "label": f"HSK {level}", "count": counts.get(level, 0)}
        for level in range(1, 7)
    ]
    pages.append({"level": "7-9", "label": "HSK 7-9", "count": counts.get(7, 0)})
    return pages


def _sync_analysis(rows: list[list[str]]) -> dict[str, Any]:
    types = {"Từ đơn": 0, "Từ ghép": 0, "Khác": 0}
    hsk: dict[str, int] = {}
    topics: dict[str, int] = {}
    enriched = 0
    unknown = 0
    hsk_classified = 0
    topic_classified = 0
    both_classified = 0
    for row in rows:
        word_type = str(row[5] if len(row) > 5 else "Khác") or "Khác"
        types[word_type] = types.get(word_type, 0) + 1
        hsk_label = _format_hsk(row[4] if len(row) > 4 else "")
        hsk[hsk_label] = hsk.get(hsk_label, 0) + 1
        topic = str(row[0] if row else "Hanzii chưa phân loại") or "Hanzii chưa phân loại"
        topics[topic] = topics.get(topic, 0) + 1
        has_hsk = hsk_label != "Chưa phân loại"
        has_topic = len(row) > 6 and bool(str(row[6]).strip())
        hsk_classified += int(has_hsk)
        topic_classified += int(has_topic)
        both_classified += int(has_hsk and has_topic)
        if has_hsk or has_topic:
            enriched += 1
        else:
            unknown += 1
    return {
        "total": len(rows),
        "enriched": enriched,
        "unknown": unknown,
        "hskClassified": hsk_classified,
        "topicClassified": topic_classified,
        "bothClassified": both_classified,
        "neitherClassified": unknown,
        "types": types,
        "compoundWords": [
            str(row[1])
            for row in rows
            if len(row) > 5 and row[5] == "Từ ghép"
        ],
        "hsk": dict(sorted(hsk.items())),
        "topics": dict(sorted(topics.items(), key=lambda item: (-item[1], item[0]))),
    }


def _sync_response(category_id: int, rows: list[list[str]], message: str) -> dict[str, Any]:
    return {
        "result": {"message": message},
        "message": message,
        "categoryId": category_id,
        "rows": rows,
        "hskPages": _hsk_pages(rows),
        "summary": {"totalWords": len(rows), "syncWords": len(rows)},
        "analysis": _sync_analysis(rows),
    }


def _sync_file(category_id: int = SYNC_CATEGORY_ID) -> Path:
    return SYNC_DIR / f"hanzii-category-{category_id}.json"


def _read_sync_cache(category_id: int = SYNC_CATEGORY_ID) -> tuple[Any, list[list[str]]]:
    path = _sync_file(category_id)
    if not path.is_file():
        return {}, []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, []
    return payload, _sync_rows(payload, _read_sync_meta(category_id))


def _save_sync_cache(category_id: int, payload: Any) -> None:
    SYNC_DIR.mkdir(parents=True, exist_ok=True)
    _sync_file(category_id).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _credentials(payload: dict[str, Any]) -> tuple[str, str]:
    email = _text(payload.get("email"))
    password = str(payload.get("password") or "")
    if not email or not password:
        raise HTTPException(status_code=400, detail="Hãy nhập email và mật khẩu Hanzii.")
    return email, password


def _requested_category(payload: dict[str, Any]) -> int:
    try:
        category_id = int(payload.get("categoryId") or SYNC_CATEGORY_ID)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Category ID không hợp lệ.") from exc
    if category_id != SYNC_CATEGORY_ID:
        raise HTTPException(status_code=400, detail=f"App chỉ dùng category {SYNC_CATEGORY_ID}.")
    return category_id


async def _hanzii_login(email: str, password: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=30, headers=_hanzii_common_headers(), trust_env=False) as client:
            response = await client.post(
                HANZII_LOGIN_URL,
                json={"email": email, "password": password},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Không kết nối được Hanzii: {exc}") from exc
    if not response.is_success:
        raise _hanzii_error(response.status_code, "Đăng nhập Hanzii thất bại.", response.text)
    try:
        body = response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Hanzii trả về dữ liệu đăng nhập không đọc được.") from exc
    token = _find_token(body)
    if not token:
        raise HTTPException(status_code=502, detail="Hanzii không trả về token đăng nhập.")
    return token


async def _hanzii_authenticated_json(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    try:
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            response = await client.request(
                method,
                url,
                headers=_hanzii_auth_headers(token),
                json=payload,
            )
            if response.status_code == 401 and not token.lower().startswith("bearer "):
                response = await client.request(
                    method,
                    url,
                    headers=_hanzii_auth_headers(token, bearer=True),
                    json=payload,
                )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Không kết nối được Hanzii: {exc}") from exc
    if not response.is_success:
        raise _hanzii_error(response.status_code, "Hanzii từ chối yêu cầu.", response.text)
    try:
        return response.json()
    except ValueError:
        return {"raw": response.text}


def _measure(item: dict[str, Any]) -> dict[str, str]:
    measure = item.get("measure")
    if isinstance(measure, dict):
        return {
            "measure": _text(measure.get("measure")),
            "pinyin": _text(measure.get("pinyin")),
        }
    return {"measure": _text(measure), "pinyin": ""}


def _chinese_char_count(value: str) -> int:
    return sum(len(part) for part in CHINESE_RE.findall(value))


def _word_type(value: str) -> str:
    count = _chinese_char_count(value)
    if count == 1:
        return "Từ đơn"
    if count > 1:
        return "Từ ghép"
    return "Khác"


def _number(value: Any) -> int | None:
    try:
        if value in (None, ""):
            return None
        return int(float(str(value).replace(",", "").strip()))
    except (TypeError, ValueError):
        return None


def _popularity_search(value: Any) -> int | None:
    if isinstance(value, dict):
        return _number(_first(value, "search", "searchCount", "search_count"))
    return _number(value)


def _popularity_rank(value: Any) -> int | None:
    return _number(value)


def _popular_enough(item: dict[str, Any]) -> bool:
    search_count = _popularity_search(item.get("popularity"))
    rank = _popularity_rank(item.get("rank"))
    if search_count is not None and rank is not None:
        return search_count >= COMPOUND_MIN_SEARCH_POPULARITY and rank <= COMPOUND_MAX_RANK
    return (
        (search_count is not None and search_count >= COMPOUND_MIN_SEARCH_POPULARITY)
        or (rank is not None and rank <= COMPOUND_MAX_RANK)
    )


def _example(item: dict[str, Any]) -> dict[str, str]:
    return {
        "chinese": _text(_first(item, "chinese", "sentence", "zh", "e")),
        "pinyin": _text(_first(item, "pinyin", "pinyinNoTone", "p", "p_cn")),
        "vietnamese": _text(_first(item, "vietnamese", "meanVietnamese", "vi", "m")),
    }


def _word(item: dict[str, Any]) -> dict[str, Any]:
    meanings: list[str] = []
    for value in _values(item.get("searchAllMeans") or item.get("search_all_means")):
        if isinstance(value, str):
            meanings.append(value.strip())
    for content in _values(item.get("content")):
        if not isinstance(content, dict):
            continue
        for mean in _values(content.get("means")):
            if isinstance(mean, str):
                meanings.append(mean.strip())
            elif isinstance(mean, dict):
                meanings.append(_text(_first(mean, "mean", "vietnamese", "meanVietnamese")))
    meanings = list(dict.fromkeys(x for x in meanings if x))[:12]

    examples: list[dict[str, str]] = []
    for content in _values(item.get("content")):
        if not isinstance(content, dict):
            continue
        for mean in _values(content.get("means")):
            if isinstance(mean, dict):
                examples.extend(
                    _example(example)
                    for example in _values(mean.get("examples"))
                    if isinstance(example, dict)
                )

    word_text = _text(_first(item, "word", "term"))
    compound = _text(_first(item, "compound", "Compound"))
    return {
        "id": item.get("id"),
        "word": word_text,
        "pinyin": _text(item.get("pinyin")),
        "hanviet": _text(_first(item, "hanViet", "hanviet", "cn_vi")),
        "phonetic": _text(item.get("phonetic")),
        "type": _text(item.get("type")),
        "kind": _text(item.get("kind")),
        "hskLevel": _text(_first(item, "hskLevel", "hsk", "lv_hsk_new")),
        "topicId": _text(_first(item, "topic", "topicId", "topic_id")),
        "wordType": _word_type(word_text),
        "popularity": item.get("popularity"),
        "rank": item.get("rank"),
        "measure": _measure(item),
        "meanings": meanings,
        "compound": [x for x in re.split(r"[;,\s]+", compound) if x][:18],
        "examples": [x for x in examples if x["chinese"]][:10],
    }


def _fallback_tokenize(text: str) -> list[str]:
    if jieba is not None:
        return [item.strip() for item in jieba.lcut(text, cut_all=False) if item.strip()]

    result: list[str] = []
    for char in text:
        if char.isspace():
            continue
        result.append(char)
    return result


class HanlpBridge:
    """Use the same HanLP line protocol as ChineseLearning.Web."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._request_id = 0
        self.script = self._find_script()
        self.python = self._find_python()

    @staticmethod
    def _find_script() -> str | None:
        candidates = [
            os.getenv("HANLP_SCRIPT", ""),
            r"D:\ChineseLearning\ChineseLearning.Web\PySegment\hanlp_segment.py",
            r"D:\ChineseLearning\dist\ChineseLearning-web\PySegment\hanlp_segment.py",
        ]
        return next((path for path in candidates if path and Path(path).is_file()), None)

    @staticmethod
    def _find_python() -> str:
        candidates = [
            os.getenv("HANLP_PYTHON", ""),
            r"D:\ChineseLearning\.runtime\python310\python.exe",
            sys.executable,
        ]
        return next((path for path in candidates if path and Path(path).is_file()), sys.executable)

    def _start(self) -> subprocess.Popen[bytes] | None:
        if not self.script:
            return None

        environment = os.environ.copy()
        environment["PYTHONIOENCODING"] = "utf-8"
        environment["PYTHONUTF8"] = "1"
        command = [self.python, self.script, "--server"]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            env=environment,
        )
        return self._process

    def _stop(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        try:
            process.terminate()
            process.wait(timeout=2)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    def segment_many(self, texts: list[str]) -> list[list[str]]:
        if not texts:
            return []

        with self._lock:
            process = self._process if self._process and self._process.poll() is None else self._start()
            if process is None or process.stdin is None or process.stdout is None:
                return [_fallback_tokenize(text) for text in texts]

            self._request_id += 1
            payload = {
                "id": self._request_id,
                "texts": texts,
            }
            try:
                process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                process.stdin.flush()
                result_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=1)

                def read_line() -> None:
                    try:
                        result_queue.put(process.stdout.readline())
                    except Exception:
                        result_queue.put(None)

                threading.Thread(target=read_line, daemon=True).start()
                raw_line = result_queue.get(timeout=180)
                if not raw_line:
                    raise RuntimeError("HanLP worker stopped")
                response = json.loads(raw_line.decode("utf-8"))
                if response.get("error"):
                    raise RuntimeError(str(response["error"]))
                rows = response.get("segments") or []
                return [
                    [str(term).strip() for term in (row.get("terms") or []) if str(term).strip()]
                    if isinstance(row, dict)
                    else _fallback_tokenize(text)
                    for text, row in zip(texts, rows)
                ] + [_fallback_tokenize(text) for text in texts[len(rows):]]
            except Exception:
                self._stop()
                return [_fallback_tokenize(text) for text in texts]

    def close(self) -> None:
        with self._lock:
            self._stop()


_segmenter = HanlpBridge()


def _segment(text: str) -> dict[str, Any]:
    normalized = _text(text)
    if not normalized:
        return {"text": "", "sentences": [], "terms": []}

    sentences = [part.strip() for part in SENTENCE_RE.split(normalized) if part.strip()]
    segmented = _segmenter.segment_many(sentences)
    rows = [
        {"text": sentence, "terms": terms}
        for sentence, terms in zip(sentences, segmented)
    ]
    terms = [term for row in rows for term in row["terms"]]
    return {"text": normalized, "sentences": rows, "terms": terms}


def _decrypt_hanzii(value: str) -> str:
    payload = base64.b64decode(value)
    if len(payload) <= 16:
        raise ValueError("Hanzii returned an invalid encrypted payload")
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    decryptor = Cipher(
        algorithms.AES(HANZII_AES_KEY),
        modes.CBC(payload[:16]),
    ).decryptor()
    plain = decryptor.update(payload[16:]) + decryptor.finalize()
    pad = plain[-1]
    if 1 <= pad <= 16 and plain.endswith(bytes([pad]) * pad):
        plain = plain[:-pad]
    return plain.decode("utf-8")


async def _hanzii_search_with_client(
    client: httpx.AsyncClient,
    keyword: str,
) -> dict[str, Any]:
    response = await client.get(
        HANZII_URL,
        params={"key": keyword, "page": 1, "limit": 8},
    )
    if response.status_code == 404:
        return {"found": False, "query": keyword, "results": []}
    response.raise_for_status()
    envelope = response.json()
    encrypted = envelope.get("data") or envelope.get("Data")
    raw: dict[str, Any] = {}
    if encrypted:
        raw = json.loads(_decrypt_hanzii(encrypted))
    values = raw.get("result") or raw.get("results") or []
    if isinstance(values, dict):
        values = [values]
    return {
        "found": bool(raw.get("found", values)),
        "query": raw.get("query", keyword),
        "results": [_word(item) for item in values if isinstance(item, dict)],
    }


async def _hanzii_search(keyword: str) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(
            timeout=20,
            headers=_hanzii_common_headers(),
            trust_env=False,
        ) as client:
            return await _hanzii_search_with_client(client, keyword)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Hanzii lookup failed: {exc}") from exc


def _exact_hanzii_result(keyword: str, results: list[dict[str, Any]]) -> dict[str, Any] | None:
    key = _word_key(keyword)
    for result in results:
        if _word_key(result.get("word")) == key:
            return result
    return None


async def _enrich_sync_metadata(
    category_id: int,
    payload: Any,
    force: bool = False,
) -> dict[str, dict[str, Any]]:
    metadata = _read_sync_meta(category_id)
    words: list[str] = []
    seen: set[str] = set()
    for item in _category_notebooks(payload):
        if item.get("deleted") is True:
            continue
        word = _text(_first(item, "n_word", "word", "term"))
        key = _word_key(word)
        if word and key not in seen:
            seen.add(key)
            words.append(word)

    pending = [
        word
        for word in words
        if (
            force
            or metadata.get(_word_key(word), {}).get("status") != "ok"
            or (
                _popularity_search(metadata.get(_word_key(word), {}).get("popularity")) is None
                and _popularity_rank(metadata.get(_word_key(word), {}).get("rank")) is None
            )
        )
    ]
    if not pending:
        return metadata

    semaphore = asyncio.Semaphore(4)
    async with httpx.AsyncClient(
        timeout=20,
        headers=_hanzii_common_headers(),
        trust_env=False,
    ) as client:
        async def enrich(word: str) -> tuple[str, dict[str, Any]]:
            key = _word_key(word)
            async with semaphore:
                try:
                    result = await _hanzii_search_with_client(client, word)
                    exact = _exact_hanzii_result(word, result.get("results") or [])
                    if not exact:
                        return key, {
                            "status": "not_found",
                            "word": word,
                            "wordType": _word_type(word),
                            "source": "Hanzii",
                        }
                    topic_id = _text(exact.get("topicId"))
                    return key, {
                        "status": "ok",
                        "word": word,
                        "hskLevel": _text(exact.get("hskLevel")),
                        "topicId": topic_id,
                        "topicLabel": _topic_label(topic_id),
                        "wordType": _text(exact.get("wordType")) or _word_type(word),
                        "popularity": exact.get("popularity"),
                        "rank": exact.get("rank"),
                        "source": "Hanzii",
                    }
                except Exception as exc:
                    return key, {
                        "status": "error",
                        "word": word,
                        "wordType": _word_type(word),
                        "source": "Hanzii",
                        "error": str(exc)[:240],
                    }

        results = await asyncio.gather(*(enrich(word) for word in pending))
    metadata.update(dict(results))
    _save_sync_meta(category_id, metadata)
    return metadata


def _compound_file(category_id: int = SYNC_CATEGORY_ID) -> Path:
    return SYNC_DIR / f"hanzii-compounds-{category_id}.json"


def _read_compound_cache(category_id: int = SYNC_CATEGORY_ID) -> dict[str, Any]:
    path = _compound_file(category_id)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_compound_cache(category_id: int, payload: dict[str, Any]) -> None:
    SYNC_DIR.mkdir(parents=True, exist_ok=True)
    _compound_file(category_id).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _memory_words(payload: Any) -> tuple[list[str], set[str]]:
    words: list[str] = []
    seen: set[str] = set()
    characters: set[str] = set()
    for item in _category_notebooks(payload):
        if item.get("deleted") is True:
            continue
        word = _text(_first(item, "n_word", "word", "term"))
        key = _word_key(word)
        if not word or key in seen:
            continue
        seen.add(key)
        words.append(word)
        for part in CHINESE_RE.findall(word):
            characters.update(part)
    return words, characters


def _is_valid_compound_word(value: Any) -> bool:
    word = _text(value)
    character_count = _chinese_char_count(word)
    if (
        character_count < COMPOUND_MIN_LENGTH
        or character_count > COMPOUND_MAX_LENGTH
        or not CHINESE_RE.fullmatch(word)
    ):
        return False
    return True


def _is_memory_compound(value: Any, memory_characters: set[str]) -> bool:
    word = _text(value)
    if not _is_valid_compound_word(word):
        return False
    return set(word).issubset(memory_characters)


def _compound_row(item: dict[str, Any]) -> list[str]:
    topic_id = _text(item.get("topicId"))
    meanings = "; ".join(
        _text(value)
        for value in _values(item.get("meanings"))
        if _text(value)
    )
    popularity_search = _popularity_search(item.get("popularity"))
    rank = _popularity_rank(item.get("rank"))
    return [
        _topic_label(topic_id),
        _text(item.get("word")),
        _text(item.get("pinyin")),
        meanings,
        _format_hsk(item.get("hskLevel")),
        _text(item.get("wordType")) or _word_type(_text(item.get("word"))),
        topic_id,
        "Hanzii compound",
        str(popularity_search) if popularity_search is not None else "",
        str(rank) if rank is not None else "",
    ]


def _compound_response(
    category_id: int,
    cache: dict[str, Any],
    message: str,
) -> dict[str, Any]:
    rows: list[list[str]] = []
    for raw_row in cache.get("rows", []):
        if not isinstance(raw_row, list) or len(raw_row) < 2 or not _is_valid_compound_word(raw_row[1]):
            continue
        row = [str(value or "") for value in raw_row]
        if len(row) > 6 and row[6].strip():
            row[0] = _topic_label(row[6])
        rows.append(row)
    stats = cache.get("stats") if isinstance(cache.get("stats"), dict) else {}
    return {
        "categoryId": category_id,
        "rows": rows,
        "stats": stats,
        "ruleVersion": cache.get("ruleVersion", ""),
        "popularity": {
            "minSearch": COMPOUND_MIN_SEARCH_POPULARITY,
            "maxRank": COMPOUND_MAX_RANK,
            "minLength": COMPOUND_MIN_LENGTH,
            "maxLength": COMPOUND_MAX_LENGTH,
            "rule": "compound length 2-4; when both metrics exist, search >= minSearch AND rank <= maxRank",
        },
        "message": message,
    }


async def _generate_compound_bank(
    category_id: int,
    category: Any,
    force: bool = False,
    max_candidates: int = COMPOUND_MAX_CANDIDATES,
) -> dict[str, Any]:
    words, memory_characters = _memory_words(category)
    old_cache = _read_compound_cache(category_id)
    cache_reusable = (
        not force
        and old_cache.get("ruleVersion") == COMPOUND_RULE_VERSION
    )
    cached_source_keys = {
        str(value)
        for value in (old_cache.get("sourceKeys", []) if cache_reusable else [])
        if str(value).strip()
    }
    source_keys = {_word_key(word) for word in words}

    candidate_hits: dict[str, dict[str, Any]] = {}
    if cache_reusable:
        for key, value in (old_cache.get("candidateHits") or {}).items():
            if isinstance(value, dict):
                candidate = _text(value.get("word"))
                hits = _number(value.get("hits")) or 0
            else:
                candidate = _text(value)
                hits = 0
            if candidate:
                candidate_hits[str(key)] = {"word": candidate, "hits": hits}

    processed = set() if not cache_reusable else {
        str(value)
        for value in old_cache.get("processedCandidates", [])
        if str(value).strip()
    }
    accepted_by_key: dict[str, list[str]] = {}
    if cache_reusable:
        for row in old_cache.get("rows", []):
            if not isinstance(row, list) or len(row) < 2:
                continue
            word = _text(row[1])
            if _is_memory_compound(word, memory_characters):
                accepted_by_key[_word_key(word)] = [str(value or "") for value in row]
                processed.add(_word_key(word))

    for word in words:
        if _is_memory_compound(word, memory_characters):
            key = _word_key(word)
            entry = candidate_hits.setdefault(key, {"word": word, "hits": 0})
            entry["hits"] = (_number(entry.get("hits")) or 0) + 2

    seed_words = words if force or not cache_reusable else [
        word for word in words if _word_key(word) not in cached_source_keys
    ]
    seed_errors = 0
    if seed_words:
        semaphore = asyncio.Semaphore(6)
        async with httpx.AsyncClient(
            timeout=20,
            headers=_hanzii_common_headers(),
            trust_env=False,
        ) as client:
            async def discover(seed: str) -> list[str]:
                nonlocal seed_errors
                async with semaphore:
                    try:
                        result = await _hanzii_search_with_client(client, seed)
                        exact = _exact_hanzii_result(seed, result.get("results") or [])
                        if not exact:
                            return []
                        return [
                            _text(candidate)
                            for candidate in exact.get("compound", [])
                            if _text(candidate)
                        ]
                    except Exception:
                        seed_errors += 1
                        return []

            discovered = await asyncio.gather(*(discover(word) for word in seed_words))
        for candidates in discovered:
            for candidate in candidates:
                key = _word_key(candidate)
                if not key:
                    continue
                entry = candidate_hits.setdefault(key, {"word": candidate, "hits": 0})
                entry["hits"] = (_number(entry.get("hits")) or 0) + 1

    eligible = {
        key: value
        for key, value in candidate_hits.items()
        if _is_memory_compound(value.get("word"), memory_characters)
    }
    pending_keys = [key for key in eligible if key not in processed]
    pending_keys.sort(
        key=lambda key: (
            -(_number(eligible[key].get("hits")) or 0),
            len(_text(eligible[key].get("word"))),
            _text(eligible[key].get("word")),
        )
    )
    max_candidates = max(100, min(int(max_candidates), COMPOUND_MAX_CANDIDATES))
    selected_keys = pending_keys[:max_candidates]
    rejected_popularity = 0
    rejected_not_found = 0
    verify_errors = 0
    verified: list[tuple[str, dict[str, Any] | None, str]] = []
    if selected_keys:
        semaphore = asyncio.Semaphore(6)
        async with httpx.AsyncClient(
            timeout=20,
            headers=_hanzii_common_headers(),
            trust_env=False,
        ) as client:
            async def verify(key: str) -> tuple[str, dict[str, Any] | None, str]:
                async with semaphore:
                    try:
                        candidate = _text(eligible[key].get("word"))
                        result = await _hanzii_search_with_client(client, candidate)
                        exact = _exact_hanzii_result(candidate, result.get("results") or [])
                        if not exact:
                            return key, None, "not_found"
                        if not _popular_enough(exact):
                            return key, None, "low_popularity"
                        return key, exact, "accepted"
                    except Exception:
                        return key, None, "error"

            verified = await asyncio.gather(*(verify(key) for key in selected_keys))

    for key, exact, status in verified:
        processed.add(key)
        if status == "accepted" and exact:
            accepted_by_key[key] = _compound_row(exact)
        elif status == "low_popularity":
            rejected_popularity += 1
        elif status == "not_found":
            rejected_not_found += 1
        else:
            verify_errors += 1

    rows = sorted(
        accepted_by_key.values(),
        key=lambda row: (_word_key(row[1]), row[1]),
    )
    stats = {
        "sourceWords": len(words),
        "sourceCharacters": len(memory_characters),
        "discoveredCandidates": len(candidate_hits),
        "eligibleCandidates": len(eligible),
        "checkedThisRun": len(selected_keys),
        "accepted": len(rows),
        "newAccepted": sum(1 for key, _exact, status in verified if status == "accepted"),
        "rejectedPopularity": rejected_popularity,
        "rejectedNotFound": rejected_not_found,
        "errors": seed_errors + verify_errors,
        "pending": max(0, len(pending_keys) - len(selected_keys)),
        "minSearchPopularity": COMPOUND_MIN_SEARCH_POPULARITY,
        "maxRank": COMPOUND_MAX_RANK,
        "minLength": COMPOUND_MIN_LENGTH,
        "maxLength": COMPOUND_MAX_LENGTH,
    }
    cache = {
        "categoryId": category_id,
        "ruleVersion": COMPOUND_RULE_VERSION,
        "sourceKeys": sorted(source_keys),
        "candidateHits": candidate_hits,
        "processedCandidates": sorted(processed),
        "rows": rows,
        "stats": stats,
    }
    _save_compound_cache(category_id, cache)
    return cache


@app.get("/")
async def root() -> dict[str, str]:
    return {"service": "LuyenPhanXa Chinese Learning Tools", "status": "online"}


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/status")
async def api_status() -> dict[str, Any]:
    return {
        "status": "ok",
        "segmenter": "hanlp" if _segmenter.script else "fallback",
        "hanzii": True,
        "syncCategoryId": SYNC_CATEGORY_ID,
        "syncCache": _sync_file().is_file(),
        "topicCount": len(TOPIC_LABELS),
    }


@app.get("/api/sync/current")
async def sync_current(
    category_id: int = Query(default=SYNC_CATEGORY_ID, alias="categoryId"),
) -> dict[str, Any]:
    if category_id != SYNC_CATEGORY_ID:
        raise HTTPException(status_code=400, detail=f"App chỉ dùng category {SYNC_CATEGORY_ID}.")
    await _ensure_topic_catalog()
    payload, _rows = _read_sync_cache(category_id)
    # Refresh stale/failed Hanzii metadata before building the response.  The
    # frontend applies the popularity gate only to compound rows; single-character
    # rows remain available even when Hanzii has no popularity metadata for them.
    metadata = await _enrich_sync_metadata(category_id, payload)
    rows = _sync_rows(payload, metadata)
    response = _sync_response(category_id, rows, f"Đã tải {len(rows)} từ Sync đang lưu trên máy.")
    response["compoundBank"] = _compound_response(
        category_id,
        _read_compound_cache(category_id),
        "Kho từ ghép đã lưu trên máy.",
    )
    return response


@app.post("/api/sync")
async def sync_hanzii(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    category_id = _requested_category(payload)
    await _ensure_topic_catalog()
    email, password = _credentials(payload)
    token = await _hanzii_login(email, password)
    category = await _hanzii_authenticated_json(
        "GET",
        HANZII_CATEGORY_URL + str(category_id),
        token,
    )
    _save_sync_cache(category_id, category)
    metadata = await _enrich_sync_metadata(category_id, category)
    rows = _sync_rows(category, metadata)
    response = _sync_response(
        category_id,
        rows,
        f"Đã sync và kiểm tra {len(rows)} từ category {category_id} theo HSK/chủ đề Hanzii.",
    )
    compound_cache = await _generate_compound_bank(category_id, category)
    response["compoundBank"] = _compound_response(
        category_id,
        compound_cache,
        "Đã cập nhật kho từ ghép từ bộ nhớ Hanzii.",
    )
    return response


@app.post("/api/sync/analyze")
async def analyze_sync_vocabulary(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    category_id = _requested_category(payload)
    await _ensure_topic_catalog()
    category, _rows = _read_sync_cache(category_id)
    if not category:
        raise HTTPException(status_code=404, detail="Chưa có cache Sync để phân loại.")
    metadata = await _enrich_sync_metadata(
        category_id,
        category,
        force=bool(payload.get("force")),
    )
    rows = _sync_rows(category, metadata)
    return _sync_response(
        category_id,
        rows,
        f"Đã phân loại {len(rows)} từ theo HSK/chủ đề Hanzii.",
    )


@app.post("/api/notebook/add")
async def add_notebook_word(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    category_id = _requested_category(payload)
    await _ensure_topic_catalog()
    email, password = _credentials(payload)
    word = payload.get("word")
    if not isinstance(word, dict):
        raise HTTPException(status_code=400, detail="Chưa chọn từ Hanzii để thêm.")
    word_text = _text(_first(word, "word", "term"))
    if not word_text:
        raise HTTPException(status_code=400, detail="Từ cần thêm đang trống.")
    try:
        word_id = int(word.get("id") or 0)
    except (TypeError, ValueError):
        word_id = 0
    if word_id <= 0:
        raise HTTPException(status_code=400, detail="Từ này không có word_id Hanzii để thêm vào notebook.")
    meanings = word.get("meanings") or []
    if isinstance(meanings, list):
        meaning = "; ".join(_text(item) for item in meanings if _text(item))
    else:
        meaning = _text(meanings)
    token = await _hanzii_login(email, password)
    already_exists = False
    try:
        await _hanzii_authenticated_json(
            "POST",
            HANZII_NOTEBOOK_CREATE_URL,
            token,
            {
                "note": "",
                "category_id": category_id,
                "n_word": word_text,
                "word_id": word_id,
                "type": "word",
                "pinyin": _text(word.get("pinyin")),
                "mean": meaning,
            },
        )
    except HTTPException as exc:
        detail = str(exc.detail or "").casefold()
        if exc.status_code == 400 and any(marker in detail for marker in ("note exists", "already exists", "đã tồn tại")):
            already_exists = True
        else:
            raise
    category = await _hanzii_authenticated_json(
        "GET",
        HANZII_CATEGORY_URL + str(category_id),
        token,
    )
    _save_sync_cache(category_id, category)
    metadata = await _enrich_sync_metadata(category_id, category)
    rows = _sync_rows(category, metadata)
    message = (
        f"Từ {word_text} đã có trong category {category_id}."
        if already_exists
        else f"Đã thêm {word_text} vào category {category_id}."
    )
    response = _sync_response(category_id, rows, message)
    response["alreadyExists"] = already_exists
    response["addedWord"] = next((row for row in rows if row[1] == word_text), None)
    compound_cache = await _generate_compound_bank(category_id, category)
    response["compoundBank"] = _compound_response(
        category_id,
        compound_cache,
        "Đã cập nhật kho từ ghép sau khi thêm từ.",
    )
    return response


@app.get("/api/sync/compounds/current")
async def compound_current(
    category_id: int = Query(default=SYNC_CATEGORY_ID, alias="categoryId"),
) -> dict[str, Any]:
    if category_id != SYNC_CATEGORY_ID:
        raise HTTPException(status_code=400, detail=f"App chỉ dùng category {SYNC_CATEGORY_ID}.")
    await _ensure_topic_catalog()
    return _compound_response(
        category_id,
        _read_compound_cache(category_id),
        "Kho từ ghép đã lưu trên máy.",
    )


@app.post("/api/sync/compounds/generate")
async def generate_compounds(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    category_id = _requested_category(payload)
    await _ensure_topic_catalog()
    category, _rows = _read_sync_cache(category_id)
    if not category:
        raise HTTPException(status_code=404, detail="Chưa có cache Sync để tạo từ ghép.")
    requested_limit = _number(payload.get("maxCandidates")) or COMPOUND_MAX_CANDIDATES
    cache = await _generate_compound_bank(
        category_id,
        category,
        force=bool(payload.get("force")),
        max_candidates=requested_limit,
    )
    return _compound_response(
        category_id,
        cache,
        "Đã tạo kho từ ghép bằng dữ liệu Hanzii và bộ nhớ hiện tại.",
    )


@app.get("/api/hanzii/topics")
async def hanzii_topics(
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    topics = await _ensure_topic_catalog(force=refresh)
    return {
        "language": "vi",
        "source": HANZII_TOPICS_URL,
        "topics": topics,
        "count": len(topics),
        "message": "Đã tải danh sách chủ đề Hanzii.",
    }


@app.post("/api/segment")
async def segment(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    return _segment(_text(payload.get("text", "")))


@app.get("/api/hanzii/search")
async def hanzii_search(term: str = Query(default="")) -> dict[str, Any]:
    keyword = term.strip()
    if not keyword:
        return {"found": False, "query": "", "results": []}
    return await _hanzii_search(keyword)


@app.get("/api/radicals")
async def radicals(term: str = Query(default="")) -> dict[str, Any]:
    return await _hanzii_radical_breakdown(term)


@app.get("/api/dictionary")
async def dictionary(term: str = Query(default="")) -> dict[str, Any]:
    return await hanzii_search(term)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
    )
