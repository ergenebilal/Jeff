"""Freelancer public-opportunity feed for CyberGene.

One fixed public GET to Freelancer's active-projects API, with no login and no
credentials.  Only public, open, non-hireme projects with explicit
Excel/price-comparison intent survive.  The nightly report is read-only: no
message is sent, no CRM is touched and no quote is authorised.  A companion
JSON exposes unsent scope-draft candidates for human review.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import buyer_signals
import opportunity_filter
import opportunity_report
import radar

UTC = radar.UTC
ISTANBUL = radar.ISTANBUL

SOURCE_ID = "job-board"
SOURCE_NAME = "Freelancer açık projeler"
API_URL = (
    "https://www.freelancer.com/api/projects/0.1/projects/active/"
    "?query=excel%20price%20comparison&limit=20&compact=true"
)
CANONICAL_API_URL = radar.canonical_url(API_URL)
ALLOWED_HOST = "www.freelancer.com"
PROJECT_BASE = "https://www.freelancer.com/projects/"
MAX_PROJECTS = 20
MAX_QUALIFIED = 5
MAX_DESCRIPTION = 1200
SCOPE_SCHEMA = "cybergene.freelancer-scope-drafts/1"

Fetcher = Callable[[str, dict], tuple[int, dict, bytes]]

FREELANCER_ERRORS = {
    "invalid_freelancer_response",
    "response_too_large",
    "unexpected_source_url",
    "unsafe_symlink",
    "unsafe_target",
}

EXCEL_RE = re.compile(
    r"\b(?:excel|xlsx|xls|spreadsheet|google\s+sheets?|workbook|pivot\s+table|"
    r"vlookup|macro|vba)\b",
    re.IGNORECASE,
)
# A real price-comparison request states the comparison explicitly.  A lone
# "price" mention (a budget, a bid cap, a rate) is not a comparison, so the
# comparison word and the price word must sit together with only fillers
# between them.  This rejects "don't bid if your price is higher than 1000",
# a plain spreadsheet bug tracker, and "compare logos ... price negotiable".
_COMPARISON_WORD = (
    r"(?:compare|compares|compared|comparing|comparison|comparisons|"
    r"contrast|benchmark|versus|vs)"
)
_PRICE_WORD = (
    r"(?:(?:supplier|vendor)[\s_-]+(?:prices?|rates?|quotes?|quotations?|costs?|bids?)|"
    r"price[\s_-]+lists?|prices?|pricing|costs?|quotes?|quotations?|rates?|bids?)"
)
_PROXIMITY_FILLER = (
    r"(?:the|a|an|our|your|their|its|his|her|my|all|these|those|both|two|three|"
    r"four|five|few|many|multiple|several|various|different|each|every|"
    r"competitor|competitors|current|quoted|unit|existing|new|of|from|for|in|on|"
    r"by|with|across|between|per|to|\d+)"
)
PRICE_COMPARISON_RE = re.compile(
    rf"\b{_COMPARISON_WORD}\b(?:[\s_-]+{_PROXIMITY_FILLER}){{0,4}}[\s_-]+{_PRICE_WORD}\b"
    rf"|\b{_PRICE_WORD}\b(?:[\s_-]+{_PROXIMITY_FILLER}){{0,4}}[\s_-]+{_COMPARISON_WORD}\b",
    re.IGNORECASE,
)
SPAM_RE = re.compile(
    r"\b(?:casino|gambling|betting|adult|nsfw|porn|onlyfans|escort|loan|payday|"
    r"forex\s+signals|crypto\s+giveaway|free\s+money|make\s+money\s+fast|"
    r"guaranteed\s+profit|mlm|pyramid|hack(?:ing)?|scrape\s+(?:emails?|contacts?|"
    r"leads?)|bulk\s+email|lead\s+list)\b",
    re.IGNORECASE,
)
REGULATED_RE = re.compile(
    r"\b(?:health|medical|patient|clinic|dental|dentist|therapy|therapist|"
    r"pharma(?:ceutical)?|diagnos\w*|hipaa|ehr|emr|psycholog\w*|insurance|"
    r"banking|mortgage|credit\s+score|tax\s+return|legal\s+advice|prescription|"
    r"clinical|hospital|surgery|dosage|medication)\b",
    re.IGNORECASE,
)
PRIVATE_RE = re.compile(
    r"\b(?:private|confidential|nda|invite[- ]only|non[- ]?public)\b",
    re.IGNORECASE,
)
CLOSED_STATUSES = {
    "cancelled",
    "canceled",
    "closed",
    "complete",
    "completed",
    "deleted",
    "expired",
    "frozen",
    "rejected",
}


def error_code(exc: BaseException) -> str:
    """Return a stable, non-sensitive error code."""
    text = str(exc)
    if text in FREELANCER_ERRORS or re.fullmatch(r"http_\d{3}", text):
        return text
    return buyer_signals.error_code(exc)


def valid_seo_path(value: object) -> str | None:
    """Accept only a short relative Freelancer SEO path."""
    if not isinstance(value, str):
        return None
    path = value.strip()
    if not 1 <= len(path) <= 200 or path.startswith("/") or path.endswith("/"):
        return None
    if "//" in path or "\\" in path:
        return None
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._~-]*(?:/[A-Za-z0-9][A-Za-z0-9._~-]*){0,3}",
        path,
    ):
        return None
    if any(part in (".", "..") for part in path.split("/")):
        return None
    return path


def project_url(value: object) -> str | None:
    seo_path = valid_seo_path(value)
    if seo_path is None:
        return None
    try:
        return radar.canonical_url(PROJECT_BASE + seo_path)
    except (TypeError, ValueError):
        return None


def _submitted(value: object, now: datetime) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        numeric = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    try:
        result = datetime.fromtimestamp(numeric, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    if result.year < 2000 or result > now + timedelta(days=1):
        return None
    return result


def _amount(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        numeric = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return numeric


def _number(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _currency_code(currency: object) -> str | None:
    if not isinstance(currency, dict):
        return None
    code = currency.get("code")
    if not isinstance(code, str):
        return None
    code = code.strip().upper()
    return code if re.fullmatch(r"[A-Z]{3}", code) else None


def budget_text(budget: object, currency: object) -> str | None:
    """Format a real API budget; never invent an amount or a currency."""
    if not isinstance(budget, dict):
        return None
    low = _amount(budget.get("minimum"))
    high = _amount(budget.get("maximum"))
    if low == 0:
        low = None
    if high == 0:
        high = None
    if low is None and high is None:
        return None
    if low is not None and high is not None and high < low:
        low, high = high, low
    code = _currency_code(currency)
    prefix = f"{code} " if code else ""
    if low is not None and high is not None and low != high:
        return f"{prefix}{_number(low)}\u2013{_number(high)}"
    amount = low if low is not None else high
    if amount is None:
        return None
    return f"{prefix}{_number(amount)}"


def parse_project(raw: object, now: datetime) -> dict | None:
    """Validate one public project, or return ``None`` when it is unusable."""
    if not isinstance(raw, dict):
        return None
    if str(raw.get("status") or "").strip().casefold() != "active":
        return None
    if raw.get("deleted") or raw.get("nonpublic") or raw.get("hireme"):
        return None
    frontend = raw.get("frontend_project_status")
    if isinstance(frontend, str) and frontend.strip().casefold() in CLOSED_STATUSES:
        return None

    submitted = _submitted(raw.get("time_submitted"), now)
    if submitted is None:
        return None
    bid_days = _amount(raw.get("bidperiod"))
    if bid_days is not None and 0 < bid_days <= 365:
        if submitted + timedelta(days=bid_days) < now:
            return None

    seo_url = raw.get("seo_url")
    url = project_url(seo_url)
    if url is None:
        return None

    title = radar.clean(raw.get("title"), 240)
    if not title:
        return None
    description = radar.clean(
        raw.get("preview_description") or raw.get("description") or "", MAX_DESCRIPTION
    )
    blob = buyer_signals.fold(f"{title} {description}")
    if not EXCEL_RE.search(blob) or not PRICE_COMPARISON_RE.search(blob):
        return None
    if SPAM_RE.search(blob) or REGULATED_RE.search(blob) or PRIVATE_RE.search(blob):
        return None

    project_type = raw.get("type")
    if isinstance(project_type, str):
        project_type = project_type.strip().casefold()
        project_type = project_type if project_type in {"fixed", "hourly"} else None
    else:
        project_type = None

    return {
        "url": url,
        "title": buyer_signals.redact_pii(title),
        "description": buyer_signals.redact_pii(description),
        "published_at": radar.iso(submitted),
        "budget": budget_text(raw.get("budget"), raw.get("currency")),
        "project_type": project_type,
        "currency": _currency_code(raw.get("currency")),
    }


def parse_payload(body: bytes, now: datetime) -> tuple[list[dict], int]:
    """Parse the fixed response envelope and count excluded projects."""
    if isinstance(body, str):
        body = body.encode("utf-8")
    if len(body) > radar.MAX_BODY:
        raise ValueError("response_too_large")
    try:
        data = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("invalid_freelancer_response") from None
    if not isinstance(data, dict) or data.get("status") != "success":
        raise ValueError("invalid_freelancer_response")
    result = data.get("result")
    projects = result.get("projects") if isinstance(result, dict) else None
    if not isinstance(projects, list):
        raise ValueError("invalid_freelancer_response")

    skipped = max(0, len(projects) - MAX_PROJECTS)
    records: list[dict] = []
    for raw in projects[:MAX_PROJECTS]:
        record = parse_project(raw, now)
        if record is None:
            skipped += 1
        else:
            records.append(record)
    return records, skipped


def make_fetcher(
    now: datetime, captured: dict, fetcher: Fetcher | None = None
) -> Fetcher:
    """Adapt the one allowed Freelancer response to the job-board interface."""
    base = fetcher or radar.fetch

    def wrapped(url: str, headers: dict) -> tuple[int, dict, bytes]:
        try:
            canonical = radar.canonical_url(url)
            if canonical != CANONICAL_API_URL:
                raise ValueError("unexpected_source_url")
            status, response_headers, body = base(API_URL, {})
            if status != 200:
                return status, response_headers, body
            raw = body if isinstance(body, bytes) else str(body).encode("utf-8")
            records, skipped = parse_payload(raw, now)
        except Exception as exc:
            captured["error"] = error_code(exc)
            raise
        captured["records"] = {record["url"]: record for record in records}
        captured["skipped"] = skipped
        jobs = [
            {
                "url": record["url"],
                "title": record["title"],
                "description": record["description"] or record["title"],
                "published_at": record["published_at"],
                "status": "open",
            }
            for record in records
        ]
        adapted = json.dumps({"jobs": jobs}, ensure_ascii=False).encode("utf-8")
        return status, response_headers, adapted

    return wrapped


def _enrich(signal: buyer_signals.Signal, record: dict) -> None:
    """Anchor one validated public project as an explicit buyer request."""
    signal.status = "open"
    signal.kind = "buyer"
    signal.budget = record["budget"]
    base = record["description"] or record["title"]
    signal.need = buyer_signals.redact_pii(
        radar.clean(base or signal.title, 300)
    )
    signal.evidence = buyer_signals.redact_pii(
        radar.clean(record["description"] or record["title"], 400)
    )
    signal.deliverable = "Excel fiyat karşılaştırma tablosu/raporu"


def _write_new_atomic(path: Path, text: str) -> str:
    data = text.encode("utf-8")
    fd, temporary = tempfile.mkstemp(prefix=".fl-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        try:
            os.link(temporary, path)
        except FileExistsError:
            return "exists"
        except OSError:
            try:
                exclusive = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return "exists"
            with os.fdopen(exclusive, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return "written"
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def build_scope_payload(
    payload: dict, records: dict[str, dict], skipped: int, now: datetime
) -> dict:
    """Companion hand-off data: public, qualified, unsent scope candidates."""
    source = next(
        (item for item in payload.get("sources", []) if item.get("kind") == "job_board"),
        None,
    )
    opportunities: list[dict] = []
    for entry in payload.get("qualified", []):
        record = records.get(entry.get("url"))
        if record is None:
            continue
        opportunities.append(
            {
                "url": entry.get("url"),
                "title": entry.get("title"),
                "published_at": entry.get("published_at"),
                "published_istanbul": entry.get("published_istanbul"),
                "budget": entry.get("budget"),
                "project_type": record.get("project_type"),
                "currency": record.get("currency"),
                "need": entry.get("need"),
                "fit": entry.get("fit"),
                "gaps": entry.get("gaps"),
                "scope_status": "unsent_scope_candidate",
                "unsent": True,
                "message_sent": False,
                "quote_authorized": False,
                "draft": entry.get("draft"),
            }
        )
    return {
        "schema": SCOPE_SCHEMA,
        "generated_at": radar.iso(now),
        "day": payload.get("day"),
        "source": {
            "url": API_URL,
            "host": ALLOWED_HOST,
            "status": source.get("status") if source else "error",
            "error": source.get("error") if source else "missing_source",
        },
        "counts": {
            "eligible_public": len(records),
            "excluded": skipped,
            "qualified_feed": len(opportunities),
            "qualified_shown": len(opportunities),
        },
        "policy": {
            "sent": False,
            "crm_mutated": False,
            "messages_sent": False,
            "authorized_quote": False,
            "contact_data_included": False,
            "draft_state": "unsent_scope_candidate",
        },
        "opportunities": opportunities,
    }


def write_scope_payload(out_dir: Path, day: str, payload: dict) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    try:
        out.chmod(0o700)
    except OSError:
        pass
    name = f"{day}.freelancer-drafts.json"
    path = out / name
    if path.is_symlink():
        raise ValueError("unsafe_symlink")
    if path.exists() and not path.is_file():
        raise ValueError("unsafe_target")
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    state = _write_new_atomic(path, text)
    if state == "exists":
        state = "unchanged" if path.read_bytes() == text.encode("utf-8") else "conflict"
    return {"file": name, "state": state}


def run(
    db_path: Path | None = None,
    out_dir: Path = Path("."),
    now: datetime | None = None,
    fetcher: Fetcher | None = None,
) -> dict:
    """Collect once, qualify, and write the daily report plus scope JSON."""
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("aware_datetime_required")
    now = now.astimezone(UTC)

    captured: dict = {"records": {}, "skipped": 0, "error": None}
    wrapped = make_fetcher(now, captured, fetcher)
    collected = buyer_signals.collect(
        db_path=Path(db_path) if db_path is not None else None,
        job_board=API_URL,
        allowed_hosts=[ALLOWED_HOST],
        job_board_format="json",
        now=now,
        fetcher=wrapped,
    )
    feed_source = next(
        (item for item in collected.get("sources", []) if item.get("kind") == "job_board"),
        None,
    )
    if feed_source is not None:
        feed_source["skipped"] = int(feed_source.get("skipped") or 0) + int(
            captured["skipped"]
        )
        if feed_source.get("error") and captured.get("error"):
            feed_source["error"] = captured["error"]

    # A failed API call must not publish an empty report for the day: the daily
    # files are never overwritten, so a synthetic zero would block the retry.
    if feed_source is None or feed_source.get("status") != "ok":
        return {
            "day": now.astimezone(ISTANBUL).date().isoformat(),
            "qualified": 0,
            "unverified": 0,
            "failed_sources": 1 if feed_source is not None else 0,
            "source": "error",
            "error": (feed_source or {}).get("error")
            or captured.get("error")
            or "invalid_freelancer_response",
            "excluded": captured["skipped"],
            "written": 0,
            "conflict": 0,
            "drafts": "skipped",
            "drafts_file": None,
        }

    # Only Freelancer projects that survived validation are leads.  Optional
    # SQLite context keeps its source status but never contributes items.
    records: dict[str, dict] = captured["records"]
    signals = [
        signal for signal in collected.get("signals", []) if signal.url in records
    ]
    for signal in signals:
        _enrich(signal, records[signal.url])
    collected["signals"] = signals
    collected["raw_count"] = len(signals)

    filtered = opportunity_filter.qualify(
        collected["signals"], now, max_qualified=MAX_QUALIFIED
    )
    payload = opportunity_report.build_payload(collected, filtered, now)
    if captured["skipped"]:
        payload["notes"].append(
            f"Freelancer kaynak filtresi {captured['skipped']} projeyi eledi; "
            "bunlar nitelikli fırsat sayılmadı."
        )
    markdown = opportunity_report.render_markdown(payload)
    result = opportunity_report.write_daily(Path(out_dir), payload["day"], payload, markdown)
    scope = build_scope_payload(payload, records, captured["skipped"], now)
    extra = write_scope_payload(Path(out_dir), payload["day"], scope)

    return {
        "day": payload["day"],
        "qualified": payload["counts"]["qualified_shown"],
        "unverified": payload["counts"]["unverified"],
        "failed_sources": payload["counts"]["sources_error"],
        "source": "ok" if feed_source["status"] == "ok" else "error",
        "excluded": captured["skipped"],
        "written": result["written"],
        "conflict": result["conflict"],
        "drafts": extra["state"],
        "drafts_file": extra["file"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Freelancer public opportunities to Turkish CyberGene report."
    )
    parser.add_argument("--db", type=Path, help="Optional read-only radar SQLite file.")
    parser.add_argument("--out", type=Path, required=True, help="Output directory.")
    parser.add_argument("--now", help="Test-only aware ISO-8601 timestamp.")
    args = parser.parse_args(argv)

    now = datetime.now(UTC) if not args.now else radar.timestamp(args.now)
    if now is None:
        parser.error("--now must be an aware ISO-8601 timestamp")

    try:
        result = run(args.db, args.out, now=now)
    except Exception as exc:
        print(json.dumps({"error": error_code(exc)}, ensure_ascii=False))
        return 1

    if result.get("source") != "ok":
        print(json.dumps(result, ensure_ascii=False))
        return 1
    # An existing, identical file is a safe no-op; different content is a
    # conflict the operator has to resolve rather than a silent success.
    if result.get("conflict") or result.get("drafts") == "conflict":
        print(
            json.dumps({**result, "error": "output_conflict"}, ensure_ascii=False)
        )
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
