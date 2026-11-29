from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime
from email.parser import BytesParser
from email.policy import default as email_policy
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any

from oee_engine import calculate_shift, parse_dt, read_csv

_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(
    host: Any,
    port: Any,
    family: int = 0,
    type: int = 0,  # noqa: A002
    proto: int = 0,
    flags: int = 0,
) -> list[Any]:
    return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)


# socket.getaddrinfo = _ipv4_getaddrinfo

BASE_DIR = Path(__file__).resolve().parent
UPLOADS_DIR = BASE_DIR / "uploads"
DB_PATH = BASE_DIR / "oee_data.db"

DEFAULT_SOURCES: list[tuple[Path, str]] = [
    (BASE_DIR / "basic" / "S01", "basic/S01"),
    (BASE_DIR / "advanced", "advanced"),
    (BASE_DIR / "jury" / "unseen", "jury/unseen"),
]

VALID_CATEGORIES: list[str] = [
    "поломка",
    "ожидание сырья",
    "переналадка",
    "плановое обслуживание",
    "иное",
]
ALL_CATEGORIES: list[str] = [*VALID_CATEGORIES, "не определено"]

MODEL_ROUTER_ORDER: list[str] = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
]

KEYWORD_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("поломка", ("давлен", "теч", "ошиб")),
    ("ожидание сырья", ("бункер", "гранул", "сырь")),
    ("переналадка", ("форм", "оснастк", "наладк")),
]

DOWNTIME_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "category": {
            "type": "STRING",
            "enum": VALID_CATEGORIES,
            "description": "Точно одна из допустимых категорий простоя.",
        },
        "explanation": {
            "type": "STRING",
            "description": (
                "Связное объяснение на русском языке с обязательным цитированием "
                "точных record_id обеих записей (сообщения контроллера и заметки мастера)."
            ),
        },
    },
    "required": ["category", "explanation"],
}

GEMINI_GENERATE_URL_TMPL = "https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"

# In-memory store keyed by unique shift uid: "<source_folder>::<shift_id>"
SHIFTS_STORE: dict[str, dict[str, Any]] = {}
STORE_LOCK = threading.RLock()


class ApiError(Exception):
    """HTTP-aware application error."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _entry_body(item: dict[str, Any], primary_key: str) -> str:
    return str(item.get(primary_key) or item.get("text") or "").strip()


def recalculate_shift_metrics(shift: dict[str, Any]) -> dict[str, Any]:
    """Recalculates category downtime totals and OEE metrics in memory."""
    category_totals: dict[str, float] = {cat: 0.0 for cat in ALL_CATEGORIES}
    for dt in shift.get("downtimes", []):
        cat = dt.get("category") or "не определено"
        if cat not in category_totals:
            cat = "иное"
        category_totals[cat] = round(category_totals[cat] + float(dt.get("duration_min", 0.0)), 2)

    planned_sec = float(shift.get("_planned_sec", shift["planned_min"] * 60.0))
    run_sec = float(shift.get("_run_sec", shift["run_min"] * 60.0))
    stop_sec = sum(float(dt.get("duration_min", 0.0)) * 60.0 for dt in shift.get("downtimes", []))
    unknown_sec = max(0.0, planned_sec - (run_sec + stop_sec))

    ideal_cycle = float(shift.get("ideal_cycle_s", 0.0))
    cavities = float(shift.get("active_cavities", 1.0)) or 1.0
    produced = int(shift.get("produced", 0))
    rejected = int(shift.get("rejected", 0))
    target_good = int(shift.get("target_good", 0))

    good = produced - rejected
    underproduction = max(0, target_good - good)

    availability = (run_sec / planned_sec) if planned_sec > 0 else 0.0
    ideal_run_sec = (produced * ideal_cycle) / cavities if ideal_cycle > 0 else 0.0
    performance = (ideal_run_sec / run_sec) if run_sec > 0 else 0.0
    quality_rate = (good / produced) if produced > 0 else 0.0
    oee = availability * performance * quality_rate

    shift["confirmed_stop_min"] = round(stop_sec / 60.0, 2)
    shift["run_min"] = round(run_sec / 60.0, 2)
    shift["unknown_min"] = round(unknown_sec / 60.0, 2)
    shift["good"] = good
    shift["underproduction"] = underproduction
    shift["availability_pct"] = round(availability * 100.0, 2)
    shift["performance_pct"] = round(performance * 100.0, 2)
    shift["quality_pct"] = round(quality_rate * 100.0, 2)
    shift["oee_pct"] = round(oee * 100.0, 2)
    shift["category_minutes"] = category_totals
    return shift


def serialize_shift(shift: dict[str, Any]) -> dict[str, Any]:
    """Returns a JSON-safe copy without internal underscore-prefixed fields."""
    return {k: v for k, v in shift.items() if not k.startswith("_")}


def build_shift_entry(folder: Path, shift_row: dict[str, str], source_folder: str) -> dict[str, Any]:
    """Builds an enriched shift dictionary using oee_engine.calculate_shift."""
    sid = shift_row["shift_id"]
    calc = calculate_shift(folder, shift_id=sid)

    states_raw = [r for r in read_csv(folder / "states.csv") if r["shift_id"] == sid]
    breaks_raw = [r for r in read_csv(folder / "planned_breaks.csv") if r["shift_id"] == sid]

    states_timeline = []
    run_sec = 0.0
    for st in states_raw:
        dur = (parse_dt(st["end"]) - parse_dt(st["start"])).total_seconds()
        if st["state"] == "RUN":
            run_sec += dur
        states_timeline.append(
            {
                "record_id": st["record_id"],
                "start": st["start"],
                "end": st["end"],
                "state": st["state"],
                "duration_min": round(dur / 60.0, 2),
            }
        )

    planned_sec = float(shift_row["planned_seconds"])
    ideal_cycle = float(shift_row["ideal_cycle_s"])
    cavities = float(shift_row["active_cavities"])
    theoretical_max = round((planned_sec / ideal_cycle) * cavities) if ideal_cycle > 0 else 0

    uid = f"{source_folder}::{sid}"
    entry: dict[str, Any] = {
        **calc,
        "uid": uid,
        "source_folder": source_folder,
        "start": shift_row["start"],
        "end": shift_row["end"],
        "ideal_cycle_s": ideal_cycle,
        "active_cavities": int(cavities),
        "theoretical_max": theoretical_max,
        "states": states_timeline,
        "planned_breaks": breaks_raw,
        "_planned_sec": planned_sec,
        "_run_sec": run_sec,
    }
    return recalculate_shift_metrics(entry)


def _db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = _db_connect()
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS shifts (
                    uid TEXT PRIMARY KEY,
                    shift_id TEXT NOT NULL,
                    source_folder TEXT NOT NULL,
                    sort_order INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
    finally:
        conn.close()


def save_shift_to_db(shift: dict[str, Any]) -> None:
    """Persists a shift (including downtime categories, explanations, and overrides) to SQLite."""
    now_iso = datetime.now().isoformat(timespec="seconds")
    payload_json = json.dumps(shift, ensure_ascii=False)
    conn = _db_connect()
    try:
        with conn:
            row = conn.execute(
                "SELECT sort_order FROM shifts WHERE uid = ?",
                (shift["uid"],),
            ).fetchone()
            if row is not None:
                sort_order = int(row["sort_order"])
            else:
                max_row = conn.execute("SELECT COALESCE(MAX(sort_order), -1) AS m FROM shifts").fetchone()
                sort_order = int(max_row["m"]) + 1

            conn.execute(
                """
                INSERT INTO shifts (uid, shift_id, source_folder, sort_order, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    shift_id = excluded.shift_id,
                    source_folder = excluded.source_folder,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    shift["uid"],
                    shift["shift_id"],
                    shift["source_folder"],
                    sort_order,
                    payload_json,
                    now_iso,
                ),
            )
    finally:
        conn.close()


def load_all_shifts_from_db() -> list[dict[str, Any]]:
    """Loads all persisted shifts from SQLite ordered by insertion order."""
    conn = _db_connect()
    try:
        rows = conn.execute(
            "SELECT payload_json FROM shifts ORDER BY sort_order ASC, uid ASC"
        ).fetchall()
    finally:
        conn.close()

    loaded: list[dict[str, Any]] = []
    for row in rows:
        entry = json.loads(row["payload_json"])
        recalculate_shift_metrics(entry)
        loaded.append(entry)
    return loaded


def load_shifts_from_directory(base_dir: Path, source_label: str) -> list[dict[str, Any]]:
    """Recursively finds shifts.csv inside base_dir, loads into SHIFTS_STORE, and persists to SQLite."""
    if not base_dir.exists():
        return []

    loaded: list[dict[str, Any]] = []
    with STORE_LOCK:
        for shifts_csv in sorted(base_dir.rglob("shifts.csv")):
            folder = shifts_csv.parent
            if folder == base_dir:
                effective_label = source_label
            else:
                rel = folder.relative_to(base_dir).as_posix()
                effective_label = f"{source_label}/{rel}"

            for row in read_csv(shifts_csv):
                entry = build_shift_entry(folder, row, effective_label)
                SHIFTS_STORE[entry["uid"]] = entry
                save_shift_to_db(entry)
                loaded.append(entry)
    return loaded


def initialize_store() -> None:
    with STORE_LOCK:
        init_db()
        SHIFTS_STORE.clear()
        persisted = load_all_shifts_from_db()
        if persisted:
            for entry in persisted:
                SHIFTS_STORE[entry["uid"]] = entry
        else:
            for folder, label in DEFAULT_SOURCES:
                load_shifts_from_directory(folder, label)


def find_shift(identifier: str) -> dict[str, Any] | None:
    """Looks up a shift by uid or shift_id."""
    if identifier in SHIFTS_STORE:
        return SHIFTS_STORE[identifier]
    for shift in SHIFTS_STORE.values():
        if shift["shift_id"] == identifier:
            return shift
    return None


def normalize_model_name(raw_model: str) -> str:
    key = (raw_model or "gemini-2.5-flash").strip().lower()
    if key not in MODEL_ROUTER_ORDER:
        raise ApiError(
            400,
            f"Неизвестная модель '{raw_model}'. Доступные: {', '.join(MODEL_ROUTER_ORDER)}",
        )
    return key


def build_model_chain(selected: str) -> list[str]:
    idx = MODEL_ROUTER_ORDER.index(selected)
    return MODEL_ROUTER_ORDER[idx:] + MODEL_ROUTER_ORDER[:idx]


def ensure_record_citations(
    explanation: str,
    messages: list[dict[str, Any]],
    notes: list[dict[str, Any]],
) -> str:
    """Ensures every exact record_id from messages and notes is cited in explanation."""
    expected_ids = [
        str(m.get("record_id", "")).strip() for m in messages if str(m.get("record_id", "")).strip()
    ] + [
        str(n.get("record_id", "")).strip() for n in notes if str(n.get("record_id", "")).strip()
    ]
    missing = [rid for rid in expected_ids if rid not in explanation]
    if not missing:
        return explanation
    suffix = f" (Использованы записи: {', '.join(missing)}.)"
    return (explanation.rstrip() + suffix).strip()


def format_interval(start: str, end: str, interval: str | None = None) -> str:
    if interval:
        return interval

    def _hm(ts: str) -> str:
        if not ts:
            return "?"
        try:
            return parse_dt(ts).strftime("%H:%M")
        except ValueError:
            return ts

    if start and end:
        return f"{_hm(start)}–{_hm(end)}"
    return start or end or "не указан"


def local_keyword_classifier(payload: dict[str, Any]) -> dict[str, Any]:
    """Deterministic keyword fallback classifier."""
    messages: list[dict[str, Any]] = payload.get("messages") or []
    notes: list[dict[str, Any]] = payload.get("notes") or []
    record_id = str(payload.get("record_id", "")).strip()

    text_parts = [_entry_body(m, "message") for m in messages if _entry_body(m, "message")] + [
        _entry_body(n, "comment") for n in notes if _entry_body(n, "comment")
    ]
    combined_norm = " ".join(text_parts).lower().replace("ё", "е")

    chosen_category = "иное"
    matched_kw = ""
    for category, stems in KEYWORD_RULES:
        for stem in stems:
            if stem in combined_norm:
                chosen_category = category
                matched_kw = stem
                break
        if matched_kw:
            break

    msg_bits = []
    for m in messages:
        rid = str(m.get("record_id", "")).strip()
        body = _entry_body(m, "message")
        if rid or body:
            msg_bits.append(
                f"сообщение контроллера {rid} («{body}»)" if rid else f"сообщение контроллера («{body}»)"
            )

    note_bits = []
    for n in notes:
        rid = str(n.get("record_id", "")).strip()
        body = _entry_body(n, "comment")
        if rid or body:
            note_bits.append(
                f"заметка мастера {rid} («{body}»)" if rid else f"заметка мастера («{body}»)"
            )

    interval_str = format_interval(
        str(payload.get("start", "")),
        str(payload.get("end", "")),
        payload.get("interval"),
    )
    evidence_parts = msg_bits + note_bits
    evidence_text = " и ".join(evidence_parts) if evidence_parts else "данные журнала отсутствуют"

    if matched_kw:
        reason = f"определена категория «{chosen_category}» по ключевому признаку (локальный классификатор)"
    else:
        reason = (
            f"ключевые признаки поломок, нехватки сырья или переналадки не обнаружены, "
            f"присвоена категория «{chosen_category}»"
        )

    explanation = (
        f"Для остановки {record_id} (интервал {interval_str}) сопоставлены {evidence_text}; {reason}."
    )
    explanation = ensure_record_citations(explanation, messages, notes)

    return {
        "category": chosen_category,
        "explanation": explanation,
    }


def build_llm_prompt(payload: dict[str, Any]) -> str:
    messages: list[dict[str, Any]] = payload.get("messages") or []
    notes: list[dict[str, Any]] = payload.get("notes") or []
    record_id = str(payload.get("record_id", "")).strip()

    msg_lines = [
        f"- record_id={m.get('record_id', '')}, time={m.get('time', '')}, message={_entry_body(m, 'message')}"
        for m in messages
    ] or ["- (сообщений контроллера не найдено)"]

    note_lines = [
        (
            f"- record_id={n.get('record_id', '')}, start={n.get('start', '')}, "
            f"end={n.get('end', '')}, comment={_entry_body(n, 'comment')}"
        )
        for n in notes
    ] or ["- (заметок мастера не найдено)"]

    duration_min = payload.get("duration_min")
    dur_info = f"{duration_min} мин" if duration_min is not None else "не указана"
    start = str(payload.get("start", ""))
    end = str(payload.get("end", ""))
    interval_label = payload.get("interval") or (f"{start} — {end}" if (start or end) else "не указан")

    return (
        "Ты инженер-аналитик производства литья пластмасс (ТПА — термопластавтомат).\n"
        "Проанализируй остановку оборудования и определи её причину.\n\n"
        f"Остановка: record_id={record_id}, интервал={interval_label}, длительность={dur_info}\n"
        "Сообщения контроллера (messages.csv):\n"
        + "\n".join(msg_lines)
        + "\n\nЗаметки мастера (notes.csv):\n"
        + "\n".join(note_lines)
        + "\n\nТребования:\n"
        f"1. Выбери category строго из списка: {', '.join(VALID_CATEGORIES)}.\n"
        "2. Напиши связное объяснение на русском языке (2–3 предложения). "
        "Обязательно процитируй точные record_id обеих записей (например: S01-A0 и S01-N0). "
        "Если сообщение станка и заметка мастера противоречат друг другу, явно укажи на расхождение "
        "и приоритетно опирайся на пояснение мастера либо предложи уточнить причину."
    )


def create_ssl_context() -> ssl.SSLContext:
    ca_candidates = [
        os.environ.get("SSL_CERT_FILE", ""),
        "/data/user/0/com.agy/files/usr/etc/tls/cert.pem",
        "/etc/ssl/certs/ca-certificates.crt",
    ]
    for path in ca_candidates:
        if path and Path(path).is_file():
            return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()


def _resolve_gemini_api_key(explicit_key: Any) -> str:
    return str(explicit_key or os.environ.get("GEMINI_API_KEY", "")).strip()


def extract_gemini_text(response_json: dict[str, Any]) -> str:
    """Extracts structured JSON text from Gemini generateContent REST response."""
    for candidate in response_json.get("candidates") or []:
        parts = (candidate.get("content") or {}).get("parts") or []
        non_thought_texts = [
            p["text"] for p in parts if isinstance(p.get("text"), str) and not p.get("thought")
        ]
        if non_thought_texts:
            return "\n".join(non_thought_texts).strip()
        all_texts = [p["text"] for p in parts if isinstance(p.get("text"), str)]
        if all_texts:
            return "\n".join(all_texts).strip()
    return ""


class GeminiHttpError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _extract_google_error_message(err_body: str) -> str:
    try:
        parsed = json.loads(err_body)
        msg = (parsed.get("error") or {}).get("message")
        if isinstance(msg, str) and msg.strip():
            return " ".join(msg.split())[:200]
    except Exception:  # noqa: BLE001
        pass
    return " ".join(err_body.split())[:200]


def is_switchable_error(exc: Exception) -> bool:
    if isinstance(exc, GeminiHttpError):
        if exc.code in (400, 401, 403, 404, 429, 500, 502, 503, 504):
            return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in ("429", "rate", "limit", "quota", "resource_exhausted", "timeout", "503", "unavailable", "not found")
    )


def _post_gemini_endpoint(url: str, body: bytes, api_key: str) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-goog-api-key": api_key,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30, context=create_ssl_context()) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        err_body = err.read().decode("utf-8", errors="replace")
        raise GeminiHttpError(err.code, _extract_google_error_message(err_body)) from err


def call_gemini_rest(model_id: str, prompt: str, api_key: str) -> dict[str, Any]:
    body = json.dumps(
        {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": prompt}],
                }
            ],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
                "responseSchema": DOWNTIME_RESPONSE_SCHEMA,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")

    encoded_model = urllib.parse.quote(model_id, safe="")
    url = GEMINI_GENERATE_URL_TMPL.format(model_id=encoded_model)
    resp_data = _post_gemini_endpoint(url, body, api_key)

    raw_text = extract_gemini_text(resp_data)
    if not raw_text:
        raise ValueError("Пустой ответ от модели")

    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE | re.DOTALL).strip()
    parsed = json.loads(cleaned)
    cat = str(parsed.get("category", "")).strip().lower()
    if cat not in VALID_CATEGORIES:
        raise ValueError(f"Недопустимая категория в ответе ИИ: {cat!r}")
    explanation = str(parsed.get("explanation", "")).strip()
    if not explanation:
        raise ValueError("Пустое поле explanation в ответе ИИ")
    return {"category": cat, "explanation": explanation}


def run_model_router(payload: dict[str, Any]) -> dict[str, Any]:
    selected = normalize_model_name(str(payload.get("model") or "gemini-2.5-flash"))
    chain = build_model_chain(selected)
    api_key = _resolve_gemini_api_key(payload.get("api_key"))
    prompt = build_llm_prompt(payload)
    messages = payload.get("messages") or []
    notes = payload.get("notes") or []

    attempts: list[dict[str, str]] = []
    if not api_key:
        attempts.append(
            {
                "model": selected,
                "model_id": selected,
                "status": "skipped",
                "reason": "API-ключ не задан",
            }
        )
    else:
        for model_id in chain:
            try:
                result = call_gemini_rest(model_id, prompt, api_key)
                explanation = ensure_record_citations(result["explanation"], messages, notes)
                attempts.append({"model": model_id, "model_id": model_id, "status": "success", "reason": ""})
                return {
                    "category": result["category"],
                    "explanation": explanation,
                    "selected_model": selected,
                    "model_used": model_id,
                    "model_id_used": model_id,
                    "source": "llm",
                    "fallback_used": model_id != selected,
                    "attempts": attempts,
                }
            except Exception as exc:  # noqa: BLE001
                err_text = str(exc).strip() or exc.__class__.__name__
                attempts.append(
                    {
                        "model": model_id,
                        "model_id": model_id,
                        "status": "error",
                        "reason": f"{exc.__class__.__name__}: {err_text}"[:240]
                        if not isinstance(exc, GeminiHttpError)
                        else err_text[:240],
                    }
                )
                continue

    fb = local_keyword_classifier(payload)
    return {
        "category": fb["category"],
        "explanation": fb["explanation"],
        "selected_model": selected,
        "model_used": "local-keyword-classifier",
        "model_id_used": "local-keyword-classifier",
        "source": "fallback_keywords",
        "fallback_used": True,
        "attempts": attempts,
    }


def apply_downtime_update(
    shift: dict[str, Any],
    record_id: str,
    category: str,
    explanation: str | None = None,
    manual: bool = False,
) -> dict[str, Any]:
    target = next((dt for dt in shift.get("downtimes", []) if dt["record_id"] == record_id), None)
    if target is None:
        raise ApiError(
            404,
            f"Остановка '{record_id}' не найдена в смене '{shift['shift_id']}'",
        )
    preserve_manual = (not manual) and bool(target.get("manual_override"))
    if not preserve_manual:
        target["category"] = category
    if explanation is not None:
        target["explanation"] = explanation
    if manual:
        target["manual_override"] = True
    updated = recalculate_shift_metrics(shift)
    save_shift_to_db(updated)
    return updated


def parse_multipart_file(content_type: str, body: bytes) -> tuple[str, bytes]:
    """Extracts uploaded 'file' field from multipart/form-data using stdlib email parser."""
    if "multipart/form-data" not in content_type.lower():
        raise ApiError(400, "Ожидается multipart/form-data с полем file")

    raw_msg = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1") + body
    msg = BytesParser(policy=email_policy).parsebytes(raw_msg)
    if not msg.is_multipart():
        raise ApiError(400, "Некорректный формат multipart-запроса")

    for part in msg.iter_parts():
        if part.get_param("name", header="content-disposition") == "file":
            filename = part.get_filename() or "jury_archive.zip"
            file_bytes = part.get_payload(decode=True) or b""
            return filename, file_bytes

    raise ApiError(400, "В форме отсутствует файл с именем поля 'file'")


def handle_upload_zip(content_type: str, body: bytes) -> dict[str, Any]:
    filename, raw_bytes = parse_multipart_file(content_type, body)
    if not filename.lower().endswith(".zip"):
        raise ApiError(400, "Ожидается файл в формате .zip")
    if not raw_bytes:
        raise ApiError(400, "Загруженный ZIP-архив пуст")

    safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", Path(filename).stem).strip("._") or "archive"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    extract_root = (UPLOADS_DIR / f"{stamp}_{safe_stem}").resolve()
    extract_root.mkdir(parents=True, exist_ok=True)

    try:
        with zipfile.ZipFile(BytesIO(raw_bytes)) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                member_path = Path(member.filename)
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise ApiError(400, f"Небезопасный путь в архиве: {member.filename}")
                if any(part == "__MACOSX" for part in member_path.parts):
                    continue
                dest = (extract_root / member_path).resolve()
                if not str(dest).startswith(str(extract_root)):
                    raise ApiError(400, f"Недопустимый путь в архиве: {member.filename}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, dest.open("wb") as out:
                    shutil.copyfileobj(src, out)
    except zipfile.BadZipFile as exc:
        shutil.rmtree(extract_root, ignore_errors=True)
        raise ApiError(400, "Повреждённый или некорректный ZIP-архив") from exc

    loaded = load_shifts_from_directory(extract_root, f"zip:{filename}")
    if not loaded:
        shutil.rmtree(extract_root, ignore_errors=True)
        raise ApiError(400, "В ZIP-архиве не найден файл shifts.csv")

    with STORE_LOCK:
        all_shifts = [serialize_shift(s) for s in SHIFTS_STORE.values()]

    return {
        "status": "ok",
        "filename": filename,
        "loaded_count": len(loaded),
        "loaded_uids": [s["uid"] for s in loaded],
        "shifts": all_shifts,
    }


def handle_analyze_downtime(payload: dict[str, Any]) -> dict[str, Any]:
    record_id = str(payload.get("record_id", "")).strip()
    if not record_id:
        raise ApiError(400, "Поле record_id обязательно")

    result = run_model_router(payload)

    effective_category = result["category"]
    manual_preserved = False
    updated_shift = None
    auto_apply = payload.get("auto_apply", True)
    lookup_key = payload.get("uid") or payload.get("shift_id")
    if auto_apply and lookup_key:
        with STORE_LOCK:
            shift = find_shift(str(lookup_key))
            if shift is not None:
                dt_obj = next((dt for dt in shift.get("downtimes", []) if dt["record_id"] == record_id), None)
                if dt_obj is not None:
                    manual_preserved = bool(dt_obj.get("manual_override"))
                    apply_downtime_update(
                        shift,
                        record_id=record_id,
                        category=result["category"],
                        explanation=result["explanation"],
                        manual=False,
                    )
                    effective_category = dt_obj["category"]
                    updated_shift = serialize_shift(shift)

    return {
        "record_id": record_id,
        "category": effective_category,
        "ai_category": result["category"],
        "manual_override_preserved": manual_preserved,
        "explanation": result["explanation"],
        "selected_model": result["selected_model"],
        "model_used": result["model_used"],
        "model_id_used": result["model_id_used"],
        "source": result["source"],
        "fallback_used": result["fallback_used"],
        "attempts": result["attempts"],
        "shift": updated_shift,
    }


def handle_update_category(payload: dict[str, Any]) -> dict[str, Any]:
    shift_id = str(payload.get("shift_id", "")).strip()
    record_id = str(payload.get("record_id", "")).strip()
    category = str(payload.get("category", "")).strip()
    explanation = payload.get("explanation")

    if not shift_id or not record_id:
        raise ApiError(400, "Поля shift_id и record_id обязательны")
    if category not in ALL_CATEGORIES:
        raise ApiError(
            400,
            f"Недопустимая категория '{category}'. Допустимые: {', '.join(VALID_CATEGORIES)}",
        )

    with STORE_LOCK:
        shift = find_shift(shift_id)
        if shift is None:
            raise ApiError(404, f"Смена '{shift_id}' не найдена")

        updated = apply_downtime_update(
            shift,
            record_id=record_id,
            category=category,
            explanation=explanation,
            manual=True,
        )
        serialized = serialize_shift(updated)

    return {
        "status": "ok",
        "uid": serialized["uid"],
        "shift_id": serialized["shift_id"],
        "record_id": record_id,
        "category": category,
        "category_minutes": serialized["category_minutes"],
        "confirmed_stop_min": serialized["confirmed_stop_min"],
        "availability_pct": serialized["availability_pct"],
        "performance_pct": serialized["performance_pct"],
        "quality_pct": serialized["quality_pct"],
        "oee_pct": serialized["oee_pct"],
        "shift": serialized,
    }


class OEEHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw)

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ApiError(400, "Некорректный заголовок Content-Length") from exc
        if length < 0:
            raise ApiError(400, "Некорректный размер тела запроса")
        return self.rfile.read(length) if length > 0 else b""

    def _read_json_body(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "Некорректный JSON в теле запроса") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "Ожидается JSON-объект")
        return data

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            if path == "/" or path == "/index.html":
                index_path = BASE_DIR / "index.html"
                if not index_path.exists():
                    raise ApiError(404, "index.html не найден")
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", index_path.read_bytes())
                return

            if path == "/api/shifts":
                with STORE_LOCK:
                    shifts = [serialize_shift(s) for s in SHIFTS_STORE.values()]
                sources = list(dict.fromkeys(s["source_folder"] for s in shifts))
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "shifts": shifts,
                        "sources": sources,
                        "categories": VALID_CATEGORIES,
                        "models": MODEL_ROUTER_ORDER,
                    },
                )
                return

            if path.startswith("/api/shifts/"):
                identifier = urllib.parse.unquote(path[len("/api/shifts/"):])
                with STORE_LOCK:
                    shift = find_shift(identifier)
                    if shift is None:
                        raise ApiError(404, f"Смена '{identifier}' не найдена")
                    data = serialize_shift(shift)
                self._send_json(HTTPStatus.OK, data)
                return

            raise ApiError(404, "Маршрут не найден")
        except ApiError as err:
            self._send_json(err.status_code, {"detail": err.detail})
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"detail": str(exc)})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            if path == "/api/upload-zip":
                body = self._read_body()
                content_type = self.headers.get("Content-Type", "")
                result = handle_upload_zip(content_type, body)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/analyze-downtime":
                payload = self._read_json_body()
                result = handle_analyze_downtime(payload)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/update-category":
                payload = self._read_json_body()
                result = handle_update_category(payload)
                self._send_json(HTTPStatus.OK, result)
                return

            raise ApiError(404, "Маршрут не найден")
        except ApiError as err:
            self._send_json(err.status_code, {"detail": err.detail})
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"detail": str(exc)})

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep console output clean and readable
        print(f"[{self.log_date_time_string()}] {format % args}")


def run_server(host: str | None = None, port: int | None = None) -> None:
    initialize_store()
    listen_host = host or os.environ.get("HOST") or ("0.0.0.0" if os.environ.get("RENDER") else "127.0.0.1")
    listen_port = port or int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer((listen_host, listen_port), OEEHandler)
    print(f"OEE server running on http://{listen_host}:{listen_port} (loaded shifts: {len(SHIFTS_STORE)})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down OEE server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
