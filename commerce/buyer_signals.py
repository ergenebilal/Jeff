"""Buyer-demand signal collection for CyberGene.

Read-only by design: an optional radar SQLite database is opened with
``mode=ro``, public buyer RSS/Atom feeds are fetched only when explicitly
allowlisted on the command line through :func:`radar.fetch`, and an optional
local authorised JSON list is read as data.  Nothing is written to a CRM,
nothing is sent, and nothing is queued.
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import radar

UTC = radar.UTC
ISTANBUL = radar.ISTANBUL
FRESH_DAYS = 7
MAX_LOCAL_ITEMS = 200
MAX_FEED_ITEMS = 20
MAX_DB_ITEMS = 2000
MAX_INPUT_BYTES = 2 * 1024 * 1024

Fetcher = Callable[[str, dict], tuple[int, dict, bytes]]

SAFE_ERRORS = {
    "aware_datetime_required",
    "db_missing",
    "host_not_allowlisted",
    "input_too_large",
    "invalid_day",
    "invalid_job_board",
    "invalid_json",
    "invalid_url",
    "items_table_missing",
    "missing_file",
    "response_too_large",
    "sensitive_query_forbidden",
    "unsupported_job_board_format",
    "unsafe_symlink",
    "unsafe_target",
    "xml_dtd_forbidden",
    "unsupported_feed",
    "unsupported_source",
    "invalid_github_response",
    "private_dns_address",
    "redirect_limit",
    "private_address",
    "https_required",
    "public_host_required",
}


def error_code(exc: BaseException) -> str:
    """Return a stable, non-sensitive error code."""
    text = str(exc)
    if text in SAFE_ERRORS or re.fullmatch(r"http_\d{3}", text):
        return text
    return type(exc).__name__


def fold(value: object) -> str:
    """Case-fold Turkish text while keeping both dotted and dotless i usable."""
    text = unicodedata.normalize("NFKC", radar.clean(value, 4000))
    return text.replace("İ", "i").replace("I", "i").casefold()


EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
PHONE_RE = re.compile(
    r"(?<!\d)\(?(?:\+?90[\s.\-()]?)?(?:0?5\d{2}|0?[2-4]\d{2})"
    r"[\s.\-()]?\d{3}[\s.\-()]?\d{2}[\s.\-()]?\d{2}(?!\d)"
)
IBAN_RE = re.compile(r"\bTR\d{2}(?:\s?\d{4}){5}(?:\s?\d{2})?\b", re.IGNORECASE)
ID_RE = re.compile(
    r"\b(?:tckn|tc\s*kimlik|kimlik\s*(?:no|numarası)|vatandaşlık)\s*[:#]?\s*\d{11}\b",
    re.IGNORECASE,
)
CONTACT_KEYS = {"email", "e-mail", "mail", "phone", "tel", "telefon", "gsm", "mobile", "contact"}
SENSITIVE_KEYS = CONTACT_KEYS | {
    "token",
    "access_token",
    "id_token",
    "api_key",
    "apikey",
    "key",
    "auth",
    "secret",
    "sig",
    "signature",
    "session",
}


def redact_pii(value: object) -> str:
    """Remove direct contact and financial identifiers from reportable text."""
    text = str(value or "")
    text = EMAIL_RE.sub("e-posta gizlendi", text)
    text = IBAN_RE.sub("iban gizlendi", text)
    text = ID_RE.sub("kimlik gizlendi", text)
    text = PHONE_RE.sub("telefon gizlendi", text)
    return text


def safe_url(url: str) -> str:
    """Canonical public URL with contact/token query values removed."""
    try:
        canonical = radar.canonical_url(url)
    except (TypeError, ValueError):
        return ""
    parts = urlsplit(canonical)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.casefold() not in SENSITIVE_KEYS
        and not EMAIL_RE.search(value)
        and not PHONE_RE.search(value)
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _reject_sensitive_query(canonical: str) -> None:
    for key, _value in parse_qsl(urlsplit(canonical).query, keep_blank_values=True):
        if key.casefold() in SENSITIVE_KEYS:
            raise ValueError("sensitive_query_forbidden")


BUYER_RE = re.compile(
    r"(?:"
    r"\b(?:ar[ıi]yorum|ar[ıi]yoruz|ar[ıi]yorduk|aramaktay[ıi]z)\b"
    r"|\b(?:ihtiyac[ıi]m(?:[ıi]z)?\s+var|ihtiya[cç]\s+duyuyoruz)\b"
    r"|\b(?:laz[ıi]m|gerekiyor|gerekli)\b"
    r"|\bteklif\w*\s+(?:al\w*|istiyor\w*|topluyor\w*|bekliyor\w*)\b"
    r"|\b(?:fiyat\s+teklifi|proforma|rfp|rfq)\b"
    r"|\b(?:request\s+for\s+(?:proposal|quotation)|looking\s+for|seeking|sourcing)\b"
    r"|\bneed(?:ed|s)?\b"
    r"|\b(?:sat[ıi]n\s+almak|tedarik|hizmet\s+almak)\b"
    r"|\b(?:hiring|işe\s+al[ıi]yoruz|pozisyon\s+a[cç][ıi]k)\b"
    r")",
    re.IGNORECASE,
)
OPEN_RE = re.compile(
    r"(?:"
    r"\b(?:a[cç][ıi]k|aktif|open|active|ongoing|hala|hâlâ|devam\s+ediyor)\b"
    r"|\b(?:ar[ıi]yorum|ar[ıi]yoruz|ar[ıi]yorduk)\b"
    r"|\b(?:ihtiyac[ıi]m(?:[ıi]z)?\s+var)\b"
    r"|\b(?:teklif\w*\s+(?:topluyor\w*|istiyor\w*|al\w*|bekliyor\w*))\b"
    r"|\b(?:ba[sş]vuru\s+a[cç][ıi]k|hemen\s+ba[sş]lamak|kabul\s+ediyoruz)\b"
    r"|\b(?:sat[ıi]n\s+almak|hizmet\s+almak|tedarik\s+etmek)\s+istiyor\w*\b"
    r"|\b(?:hiring|işe\s+al[ıi]yoruz|pozisyon\s+a[cç][ıi]k)\b"
    r"|\b(?:looking\s+for|seeking|need(?:ed|s)?)\b"
    r")",
    re.IGNORECASE,
)
CLOSED_RE = re.compile(
    r"\b(?:kapand[ıi]|kapat[ıi]ld[ıi]|dolduruldu|tamamland[ıi]|sonu[cç]land[ıi]|"
    r"sona\s+erdi|closed|filled|awarded|no\s+longer|expired|süresi\s+doldu)\b",
    re.IGNORECASE,
)
SELLER_RE = re.compile(
    r"\b(?:sat[ıi]l[ıi]k|hizmet\s+veriyoruz|hizmet\s+sunuyoruz|we\s+offer|we\s+provide|"
    r"our\s+(?:product|service|platform)|ürünümüz|hizmetimiz|çözümümüz|platformumuz)\b",
    re.IGNORECASE,
)
PROMO_RE = re.compile(
    r"(?:\b(?:kampanya|indirim|ücretsiz\s+deneme|free\s+trial|webinar|e-kitap|bülten|"
    r"abone\s+ol|sat[ıi]n\s+al|buy\s+now|sign\s+up|kay[ıi]t\s+ol|duyuru|launch|sürüm|"
    r"release|beta|case\s+study|vaka\s+çal[ıi][sş]mas[ıi]|yay[ıi]nland[ıi]|yay[ıi]mland[ıi]|"
    r"announc\w*|introducing|güncelleme)\b|%\s?\d+|\d+\s?%)",
    re.IGNORECASE,
)
BUDGET_RE = re.compile(
    r"(?:₺|\$|€)\s?\d[\d.,]*"
    r"|\b\d[\d.,]*\s?(?:tl|try|usd|eur|₺|€|\$)(?=\s|$|[.,;:!?'’])"
    r"|\bbütçe\w*\s*[:=]?\s*(?:yaklaşık\s*)?\d[\d.,]*\s?(?:tl|try|usd|eur|bin)?",
    re.IGNORECASE,
)
METHOD_RE = re.compile(
    r"\b(excel|google\s+sheets|whatsapp|instagram|manuel|crm|notion|"
    r"trello|erp|shopify|woocommerce|muhasebe\s+program[ıi]|"
    r"telefon(?:la|le|\s+ile)|e-?posta\s+ile)\b",
    re.IGNORECASE,
)
CURRENT_RE = re.compile(
    r"\b(?:şu\s+an|halihazırda|hâlihazırda|mevcut|şimdilik|currently|hali\s+hazırda)\b[^.!?]{0,120}",
    re.IGNORECASE,
)
CURRENT_METHOD_RE = re.compile(
    r"\b(?:kullan\w*|yönet\w*|işlet\w*|manuel)\b",
    re.IGNORECASE,
)
EFFORT_RE = re.compile(
    r"\b(\d{1,3})\s*(gün|hafta|ay|saat|day|week|month|hour)s?\b",
    re.IGNORECASE,
)
EFFORT_CONTEXT_RE = re.compile(
    r"\b(?:efor|effort|tahmini\s+süre|iş\s+günü|adam\s+gün|estimate|estimated|duration)\b",
    re.IGNORECASE,
)
TIMELINE_CONTEXT_RE = re.compile(
    r"\b(?:içinde|deadline|teslim|başlamak|başlama|bitiş|by|within)\b",
    re.IGNORECASE,
)


@dataclass
class Signal:
    url: str
    title: str
    text: str
    source_id: str
    source_name: str
    source_kind: str
    published_at: str | None
    fetched_at: str
    status: str
    kind: str
    need: str
    evidence: str
    budget: str | None = None
    existing_method: str | None = None
    effort: str | None = None
    timeline: str | None = None
    deliverable: str | None = None


def classify(
    title: str,
    text: str,
    *,
    status_hint: object = None,
    source_kind: str = "feed",
) -> tuple[str, str]:
    """Return ``(status, kind)`` for one item.

    Only explicit open/active demand becomes ``open``.  When the status cannot
    be established it stays ``unknown`` and the filter keeps it unverified.
    """
    blob = fold(f"{title} {text}")
    demand = bool(BUYER_RE.search(blob))
    buyer_hits = len(BUYER_RE.findall(blob))
    seller_hits = len(SELLER_RE.findall(blob))
    promo_hits = len(PROMO_RE.findall(blob))

    hint = fold(status_hint).strip() if status_hint is not None else ""
    force_unknown = hint in {"unknown", "unverified", "bilinmiyor", "belirsiz"}
    if hint in {
        "open",
        "acik",
        "açik",
        "acık",
        "açık",
        "aktif",
        "active",
        "published",
        "live",
        "listed",
        "available",
        "1",
        "true",
        "yes",
    }:
        hint = "open"
    elif hint in {
        "closed",
        "kapali",
        "kapalı",
        "filled",
        "kapandı",
        "kapandi",
        "false",
        "0",
        "no",
        "inactive",
    }:
        hint = "closed"
    elif force_unknown:
        hint = "unknown"
    else:
        hint = ""

    if CLOSED_RE.search(blob) or hint == "closed":
        status = "closed"
    elif hint == "open":
        status = "open"
    elif hint == "unknown":
        status = "unknown"
    elif demand and OPEN_RE.search(blob):
        status = "open"
    else:
        status = "unknown"

    if source_kind == "job_board" and demand:
        kind = "buyer"
    elif seller_hits >= 1 and promo_hits >= 2:
        kind = "promotional"
    elif seller_hits > buyer_hits:
        kind = "seller"
    elif promo_hits > buyer_hits and not demand:
        kind = "promotional"
    elif demand and buyer_hits >= promo_hits:
        kind = "buyer"
    elif promo_hits:
        kind = "promotional"
    elif seller_hits:
        kind = "seller"
    else:
        kind = "unknown"
    return status, kind


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+", text) if part.strip()]


def extract_need(title: str, text: str) -> str:
    title = radar.clean(title, 240)
    body = radar.clean(text, 3000)
    if len(title) >= 20 and BUYER_RE.search(fold(title)):
        return radar.clean(title, 300)
    for sentence in _sentences(body):
        if BUYER_RE.search(fold(sentence)) and len(sentence) >= 20:
            return radar.clean(sentence, 300)
    if len(title) < 20 and body:
        return radar.clean(body, 300)
    return radar.clean(title or body, 300)


def extract_evidence(title: str, text: str) -> str:
    body = radar.clean(text, 3000)
    sentences = _sentences(body)
    for sentence in sentences:
        if BUYER_RE.search(fold(sentence)):
            return radar.clean(sentence, 400)
    for sentence in sentences:
        if BUDGET_RE.search(sentence) or EFFORT_RE.search(sentence):
            return radar.clean(sentence, 400)
    if sentences:
        return radar.clean(sentences[0], 400)
    return radar.clean(title, 400)


def extract_budget(text: str) -> str | None:
    for match in BUDGET_RE.finditer(text):
        window = text[max(0, match.start() - 40) : match.end() + 40]
        if re.search(r"\b(?:maaş|salary|ücret|wage)\b", fold(window)):
            continue
        return radar.clean(match.group(0), 100)
    return None


def extract_existing_method(text: str) -> str | None:
    body = radar.clean(text, 3000)
    match = CURRENT_RE.search(body)
    if match:
        value = radar.clean(match.group(0), 160)
        if (
            value
            and not re.search(r"\b(?:yok|değil|bulunmuyor)\b", fold(value))
            and (METHOD_RE.search(value) or CURRENT_METHOD_RE.search(value))
        ):
            return value
    hits: list[str] = []
    for item in METHOD_RE.finditer(body):
        value = radar.clean(item.group(0), 60).casefold()
        if value and value not in hits:
            hits.append(value)
    return ", ".join(hits) if hits else None


def extract_effort(text: str) -> str | None:
    return _duration_with_context(text, EFFORT_CONTEXT_RE)


def extract_timeline(text: str) -> str | None:
    return _duration_with_context(text, TIMELINE_CONTEXT_RE)


def _duration_with_context(text: str, context: re.Pattern[str]) -> str | None:
    for match in EFFORT_RE.finditer(text):
        window = text[max(0, match.start() - 80) : match.end() + 80]
        if context.search(window):
            return f"{match.group(1)} {match.group(2).casefold()}"
    return None


def _published(value: object) -> datetime | None:
    """Parse an aware timestamp; accept a bare date as Istanbul midnight."""
    published = radar.timestamp(value)
    if published is not None:
        return published
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        try:
            return datetime.fromisoformat(value.strip()).replace(tzinfo=ISTANBUL).astimezone(UTC)
        except ValueError:
            return None
    return None


def build_signal(
    item: dict,
    *,
    source_id: str,
    source_name: str,
    source_kind: str,
    now: datetime,
    status_hint: object = None,
) -> Signal | None:
    """Build one redacted signal, or ``None`` when the URL is not usable."""
    if not isinstance(item, dict):
        return None
    if now.tzinfo is None:
        raise ValueError("aware_datetime_required")
    try:
        url = radar.canonical_url(str(item.get("url") or item.get("link") or ""))
    except (TypeError, ValueError):
        return None

    title = radar.clean(item.get("title") or item.get("name"), 240) or "Başlıksız kayıt"
    body = radar.clean(
        item.get("summary") or item.get("text") or item.get("description") or item.get("content") or "",
        4000,
    )
    published = _published(
        item.get("published_at")
        or item.get("published")
        or item.get("date")
        or item.get("created_at")
        or item.get("updated")
    )
    status, kind = classify(title, body, status_hint=status_hint, source_kind=source_kind)

    need = extract_need(title, body)
    evidence = extract_evidence(title, body)
    combined = f"{title} {body}"
    budget = item.get("budget") or extract_budget(combined)
    existing_method = (
        item.get("existing_method")
        or item.get("method")
        or extract_existing_method(combined)
    )
    effort = item.get("effort") or extract_effort(combined)
    timeline = item.get("timeline") or extract_timeline(combined)
    deliverable = item.get("deliverable") or item.get("deliverable_hint")

    return Signal(
        url=url,
        title=redact_pii(title),
        text=redact_pii(body),
        source_id=radar.clean(source_id, 80) or "source",
        source_name=radar.clean(source_name, 120) or "source",
        source_kind=source_kind,
        published_at=radar.iso(published) if published else None,
        fetched_at=radar.iso(now),
        status=status,
        kind=kind,
        need=redact_pii(need),
        evidence=redact_pii(evidence),
        budget=redact_pii(radar.clean(budget, 100)) if budget else None,
        existing_method=redact_pii(radar.clean(existing_method, 160)) if existing_method else None,
        effort=redact_pii(radar.clean(effort, 80)) if effort else None,
        timeline=redact_pii(radar.clean(timeline, 80)) if timeline else None,
        deliverable=redact_pii(radar.clean(deliverable, 160)) if deliverable else None,
    )


def _fingerprint(signal: Signal) -> str | None:
    key = re.sub(r"\W+", "", fold(signal.title))
    return key if len(key) >= 20 else None


def dedupe_signals(signals: Iterable[Signal]) -> tuple[list[Signal], int]:
    """Deduplicate by canonical URL and by a conservative title fingerprint."""
    ordered = sorted(
        signals,
        key=lambda signal: (signal.published_at or "", len(signal.text or "")),
        reverse=True,
    )
    unique_by_url: dict[str, Signal] = {}
    duplicates = 0
    for signal in ordered:
        key = safe_url(signal.url) or signal.url
        if key in unique_by_url:
            duplicates += 1
            continue
        unique_by_url[key] = signal

    result: list[Signal] = []
    seen: dict[str, str] = {}
    for key, signal in unique_by_url.items():
        fingerprint = _fingerprint(signal)
        if fingerprint and fingerprint in seen:
            duplicates += 1
            continue
        if fingerprint:
            seen[fingerprint] = key
        result.append(signal)
    return result, duplicates


def _normalise_host(value: str) -> str:
    host = str(value).strip().casefold().rstrip(".")
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def load_local(path: Path, now: datetime) -> tuple[dict, list[Signal]]:
    source = {
        "id": "local-json",
        "name": "Yerel yetkili JSON",
        "kind": "json",
        "status": "error",
        "items": 0,
        "skipped": 0,
        "error": None,
    }
    try:
        path = Path(path)
        if not path.exists() or not path.is_file():
            raise ValueError("missing_file")
        if path.stat().st_size > MAX_INPUT_BYTES:
            raise ValueError("input_too_large")
        with path.open("rb") as handle:
            raw = handle.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("input_too_large")
        data = json.loads(raw.decode("utf-8-sig"))
        records = data.get("items") if isinstance(data, dict) else data
        if not isinstance(records, list):
            raise ValueError("invalid_json")
        source["skipped"] += max(0, len(records) - MAX_LOCAL_ITEMS)
        signals: list[Signal] = []
        for record in records[:MAX_LOCAL_ITEMS]:
            hint = record.get("status") if isinstance(record, dict) else None
            signal = build_signal(
                record,
                source_id=source["id"],
                source_name=source["name"],
                source_kind="json",
                now=now,
                status_hint=hint,
            )
            if signal is None:
                source["skipped"] += 1
            else:
                signals.append(signal)
        source["status"] = "ok"
        source["items"] = len(signals)
        return source, signals
    except Exception as exc:
        source["error"] = error_code(exc)
        return source, []


def load_radar_db(path: Path, now: datetime) -> tuple[dict, list[Signal]]:
    source = {
        "id": "radar-db",
        "name": "Radar SQLite",
        "kind": "sqlite",
        "status": "error",
        "items": 0,
        "skipped": 0,
        "error": None,
    }
    db: sqlite3.Connection | None = None
    try:
        path = Path(path)
        if not path.exists() or not path.is_file():
            raise ValueError("db_missing")
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "items" not in tables:
            raise ValueError("items_table_missing")

        base = "SELECT i.url,i.title,i.summary,i.published_at,i.source_id"
        if "sources" in tables:
            query = (
                base
                + ",s.name AS source_name FROM items i "
                "LEFT JOIN sources s ON i.source_id=s.id "
                "ORDER BY i.published_at DESC LIMIT ?"
            )
        else:
            query = (
                base
                + ",NULL AS source_name FROM items i "
                "ORDER BY i.published_at DESC LIMIT ?"
            )
        rows = db.execute(query, (MAX_DB_ITEMS,)).fetchall()
        signals: list[Signal] = []
        for row in rows:
            source_id = radar.clean(row["source_id"], 80) or "radar"
            source_name = radar.clean(row["source_name"], 120) or source_id
            signal = build_signal(
                dict(row),
                source_id=source_id,
                source_name=source_name,
                source_kind="radar",
                now=now,
            )
            if signal is None:
                source["skipped"] += 1
            else:
                signals.append(signal)
        source["status"] = "ok"
        source["items"] = len(signals)
        return source, signals
    except Exception as exc:
        source["error"] = error_code(exc)
        return source, []
    finally:
        if db is not None:
            db.close()


def load_feed(
    url: str,
    allowed_hosts: set[str],
    now: datetime,
    fetcher: Fetcher | None = None,
    *,
    source_id: str = "feed",
    limit: int = MAX_FEED_ITEMS,
) -> tuple[dict, list[Signal]]:
    source = {
        "id": source_id,
        "name": "RSS/Atom",
        "kind": "feed",
        "status": "error",
        "items": 0,
        "skipped": 0,
        "error": None,
    }
    try:
        fetcher = fetcher or radar.fetch
        canonical = radar.canonical_url(url)
        _reject_sensitive_query(canonical)
        host = urlsplit(canonical).hostname or ""
        source["name"] = f"RSS: {host}"
        if host not in allowed_hosts:
            raise ValueError("host_not_allowlisted")
        status, _headers, body = fetcher(canonical, {})
        if len(body) > radar.MAX_BODY:
            raise ValueError("response_too_large")
        if status != 200:
            raise ValueError(f"http_{int(status)}")
        entries = radar.parse_items(body, "feed", limit)
        signals: list[Signal] = []
        for entry in entries:
            signal = build_signal(
                entry,
                source_id=source_id,
                source_name=source["name"],
                source_kind="feed",
                now=now,
            )
            if signal is None:
                source["skipped"] += 1
            else:
                signals.append(signal)
        source["status"] = "ok"
        source["items"] = len(signals)
        return source, signals
    except Exception as exc:
        source["error"] = error_code(exc)
        return source, []


def load_job_board(
    url: str,
    allowed_hosts: set[str],
    fmt: str,
    now: datetime,
    fetcher: Fetcher | None = None,
    *,
    source_id: str = "job-board",
    limit: int = MAX_FEED_ITEMS,
) -> tuple[dict, list[Signal]]:
    """Safe adapter for one configured public job board (JSON or feed)."""
    source = {
        "id": source_id,
        "name": "İş panosu",
        "kind": "job_board",
        "status": "error",
        "items": 0,
        "skipped": 0,
        "error": None,
    }
    try:
        fetcher = fetcher or radar.fetch
        if fmt not in {"json", "feed"}:
            raise ValueError("unsupported_job_board_format")
        canonical = radar.canonical_url(url)
        _reject_sensitive_query(canonical)
        host = urlsplit(canonical).hostname or ""
        source["name"] = f"İş panosu: {host}"
        if host not in allowed_hosts:
            raise ValueError("host_not_allowlisted")
        status, _headers, body = fetcher(canonical, {})
        if len(body) > radar.MAX_BODY:
            raise ValueError("response_too_large")
        if status != 200:
            raise ValueError(f"http_{int(status)}")

        entries: list[dict] = []
        hints: list[object] = []
        if fmt == "feed":
            entries = radar.parse_items(body, "feed", limit)
            hints = [None] * len(entries)
        else:
            try:
                data = json.loads(body.decode("utf-8-sig"))
            except (UnicodeDecodeError, ValueError):
                raise ValueError("invalid_job_board") from None
            if isinstance(data, dict):
                records = next(
                    (data[key] for key in ("jobs", "items", "results") if key in data),
                    data,
                )
            else:
                records = data
            if not isinstance(records, list):
                raise ValueError("invalid_job_board")
            for record in records[:limit]:
                if not isinstance(record, dict):
                    source["skipped"] += 1
                    continue
                entries.append(
                    {
                        "url": record.get("url") or record.get("link"),
                        "title": record.get("title") or record.get("name"),
                        "summary": record.get("description")
                        or record.get("summary")
                        or record.get("text")
                        or "",
                        "published_at": record.get("published_at")
                        or record.get("date")
                        or record.get("created_at"),
                    }
                )
                hint = record.get("status")
                if hint is None:
                    active = record.get("active")
                    inactive = active is False or str(active).strip().casefold() in {
                        "false",
                        "0",
                        "no",
                        "closed",
                    }
                    hint = "closed" if inactive else "open"
                hints.append(hint)

        signals: list[Signal] = []
        for entry, hint in zip(entries, hints):
            signal = build_signal(
                entry,
                source_id=source_id,
                source_name=source["name"],
                source_kind="job_board",
                now=now,
                status_hint=hint,
            )
            if signal is None:
                source["skipped"] += 1
            else:
                signals.append(signal)
        source["status"] = "ok"
        source["items"] = len(signals)
        return source, signals
    except Exception as exc:
        source["error"] = error_code(exc)
        return source, []


def collect(
    *,
    db_path: Path | None = None,
    input_path: Path | None = None,
    feeds: Sequence[str] = (),
    allowed_hosts: Sequence[str] = (),
    job_board: str | None = None,
    job_board_format: str = "json",
    now: datetime | None = None,
    fetcher: Fetcher | None = None,
) -> dict:
    """Collect all configured sources without mutating any external system."""
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("aware_datetime_required")
    now = now.astimezone(UTC)
    fetcher = fetcher or radar.fetch
    if isinstance(feeds, str):
        feeds = (feeds,)
    if isinstance(allowed_hosts, str):
        allowed_hosts = (allowed_hosts,)
    hosts = {_normalise_host(host) for host in allowed_hosts if host and str(host).strip()}

    sources: list[dict] = []
    signals: list[Signal] = []

    if db_path is not None:
        source, found = load_radar_db(Path(db_path), now)
        sources.append(source)
        signals.extend(found)
    if input_path is not None:
        source, found = load_local(Path(input_path), now)
        sources.append(source)
        signals.extend(found)
    for index, url in enumerate(feeds, 1):
        source, found = load_feed(
            str(url), hosts, now, fetcher, source_id=f"feed-{index}"
        )
        sources.append(source)
        signals.extend(found)
    if job_board:
        source, found = load_job_board(
            str(job_board), hosts, job_board_format, now, fetcher
        )
        sources.append(source)
        signals.extend(found)

    raw_count = len(signals)
    unique, duplicates = dedupe_signals(signals)
    return {
        "signals": unique,
        "sources": sources,
        "raw_count": raw_count,
        "duplicates": duplicates,
        "now": now,
    }
