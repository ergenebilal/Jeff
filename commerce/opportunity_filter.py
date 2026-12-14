"""Qualification of buyer signals into evidence-bound CyberGene opportunities.

The filter is deliberately rule based and conservative: only explicit, open,
fresh buyer demand with a concrete purchasing need becomes a qualified lead.
Unknown status is retained as unverified, never promoted to a lead.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

import radar
from buyer_signals import FRESH_DAYS, Signal, fold, redact_pii, safe_url

UTC = radar.UTC
ISTANBUL = radar.ISTANBUL

FOCUS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "teklif takibi",
        re.compile(
            r"\b(?:teklif\w*|quote\w*|proposal\w*|offer\w*|follow[- ]?up|takip\w*)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "randevu/iptal kurtarma",
        re.compile(
            r"\b(?:randevu\w*|appointment\w*|iptal\w*|cancel\w*|no[- ]?show|gelmeyen)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "mesai dışı talep",
        re.compile(
            r"\b(?:mesai\s+dışı|after[- ]?hours|7/24|gece\w*|whatsapp)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "otomasyon/entegrasyon",
        re.compile(
            r"\b(?:otomasyon\w*|automation\w*|entegrasyon\w*|integration\w*|crm|api\w*|"
            r"workflow\w*|iş\s+akış\w*)\b",
            re.IGNORECASE,
        ),
    ),
)

CONCRETE_RE = re.compile(
    r"\b(?:otomasyon\w*|automation\w*|entegrasyon\w*|integration\w*|crm|yaz[ıi]l[ıi]m\w*|"
    r"software|sistem\w*|system\w*|api|workflow|iş\s+akış\w*|teklif\w*|quote\w*|proposal\w*|"
    r"randevu\w*|appointment\w*|takip\w*|follow[- ]?up|whatsapp|web|site|panel|rapor\w*|"
    r"report\w*|veri|data|süreç\w*|process\w*|pilot|kurulum\w*|setup|danışman\w*|consulting)\b",
    re.IGNORECASE,
)

EXCEL_COMPARISON_DELIVERABLE = "Excel fiyat karşılaştırma tablosu/raporu"
EXCEL_COMPARISON_CATEGORY = "excel fiyat karşılaştırma"

EXCEL_TEXT_RE = re.compile(
    r"\b(?:excel|xlsx|csv|spreadsheet|google\s+sheets?|gsheets?|sheets?|"
    r"elektronik\s+tablo\w*|hesap\s+tablosu)\b",
    re.IGNORECASE,
)

REJECT_LABELS = {
    "kapali": "kapalı",
    "satici_tanitim": "satıcı/tanıtım",
    "talep_yok": "talep kanıtı yok",
    "eski": "7 günden eski",
    "tekrar": "tekrar/canonical URL",
    "somut_degil": "somut ihtiyaç değil",
}

UNVERIFIED_LABELS = {
    "durum_acik_degil": "açık durum doğrulanmadı",
    "tarih_yok": "yayın tarihi yok",
    "tarih_gelecek": "yayın tarihi gelecekte",
}


def assess_fit(signal: Signal) -> tuple[str, list[str]]:
    blob = fold(f"{signal.title} {signal.need} {signal.text}")
    categories = [name for name, pattern in FOCUS_PATTERNS if pattern.search(blob)]
    if (
        signal.deliverable == EXCEL_COMPARISON_DELIVERABLE
        and EXCEL_COMPARISON_CATEGORY not in categories
    ):
        categories.append(EXCEL_COMPARISON_CATEGORY)
    if len(categories) >= 2:
        level = "güçlü"
    elif len(categories) == 1:
        level = "orta"
    else:
        level = "zayıf"
    return level, categories


def is_concrete(signal: Signal) -> bool:
    blob = fold(f"{signal.need} {signal.title} {signal.text}")
    if signal.deliverable == EXCEL_COMPARISON_DELIVERABLE and EXCEL_TEXT_RE.search(blob):
        return True
    return len(blob) >= 24 and bool(CONCRETE_RE.search(blob))


def propose_deliverable(signal: Signal, categories: list[str]) -> tuple[str, bool]:
    if signal.deliverable:
        return signal.deliverable, False
    if "randevu/iptal kurtarma" in categories:
        return "Randevu/iptal kurtarma pilotu", True
    if "teklif takibi" in categories:
        return "Teklif takibi otomasyonu pilotu", True
    if "mesai dışı talep" in categories:
        return "Mesai dışı talep karşılama pilotu", True
    if "otomasyon/entegrasyon" in categories:
        return "Küçük kapsamlı otomasyon/entegrasyon pilotu", True
    return "Keşif görüşmesi ve kapsam teklifi", True


def find_gaps(signal: Signal, fit_level: str) -> list[str]:
    gaps: list[str] = []
    if not signal.budget:
        gaps.append("bütçe kanıtı yok")
    if not signal.existing_method:
        gaps.append("mevcut yöntem bilinmiyor")
    if not signal.effort:
        gaps.append("efor bilgisi kaynakta yok")
    if not signal.timeline:
        gaps.append("kaynakta teslim takvimi yok")
    if not signal.deliverable:
        gaps.append("teslim kapsamı öneri; doğrulanmadı")
    if fit_level == "zayıf":
        gaps.append("CyberGene odağına doğrudan bağ zayıf")
    gaps.append("insan doğrulaması gerekli")
    return gaps


def build_draft(categories: list[str]) -> str:
    focus = ", ".join(categories[:2]) if categories else "küçük kapsamlı otomasyon"
    return (
        f"Merhaba, paylaştığınız ihtiyaçla ilgili yazıyoruz. CyberGene olarak {focus} "
        "konusunda küçük ve ölçülebilir bir pilot kurabiliriz. Kapsamı ve mevcut "
        "akışınızı netleştirmek için kısa bir görüşme uygun olur mu? Fiyat, süre ve "
        "sonuç taahhüdü bu taslakta yoktur."
    )


def _istanbul_time(value: str | None) -> str | None:
    published = radar.timestamp(value)
    if published is None:
        return None
    return published.astimezone(ISTANBUL).strftime("%d.%m.%Y %H:%M")


def _score(signal: Signal, fit_level: str, now: datetime) -> int:
    published = radar.timestamp(signal.published_at)
    age_hours = max(0.0, (now - published).total_seconds() / 3600) if published else FRESH_DAYS * 24
    score = 100 - min(50, int(age_hours / 3))
    score += {"güçlü": 25, "orta": 12, "zayıf": 0}[fit_level]
    score += 10 if signal.budget else 0
    score += 5 if signal.existing_method else 0
    score += 5 if (signal.effort or signal.timeline) else 0
    return score


def _entry(signal: Signal, now: datetime) -> dict:
    fit_level, categories = assess_fit(signal)
    deliverable, proposal = propose_deliverable(signal, categories)
    return {
        "url": safe_url(signal.url),
        "title": redact_pii(signal.title),
        "source": redact_pii(signal.source_name),
        "source_id": signal.source_id,
        "source_kind": signal.source_kind,
        "published_at": signal.published_at,
        "published_istanbul": _istanbul_time(signal.published_at),
        "status": "open",
        "need": redact_pii(signal.need),
        "evidence": redact_pii(signal.evidence),
        "existing_method": redact_pii(signal.existing_method) if signal.existing_method else None,
        "deliverable": redact_pii(deliverable),
        "deliverable_is_proposal": proposal,
        "budget": redact_pii(signal.budget) if signal.budget else None,
        "effort": redact_pii(signal.effort) if signal.effort else None,
        "timeline": redact_pii(signal.timeline) if signal.timeline else None,
        "fit": {"level": fit_level, "categories": categories},
        "gaps": find_gaps(signal, fit_level),
        "draft": build_draft(categories),
        "unsent": True,
        "score": _score(signal, fit_level, now),
    }


def _unverified(signal: Signal, reason: str) -> dict:
    return {
        "url": safe_url(signal.url),
        "title": redact_pii(signal.title),
        "source": redact_pii(signal.source_name),
        "published_at": signal.published_at,
        "reason": reason,
        "reason_tr": UNVERIFIED_LABELS.get(reason, reason),
    }


def qualify(
    signals: list[Signal],
    now: datetime | None = None,
    *,
    max_qualified: int = 5,
    days: int = FRESH_DAYS,
) -> dict:
    """Return qualified, unverified and rejected sets with explicit counts."""
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("aware_datetime_required")
    now = now.astimezone(UTC)
    signal_list = list(signals)
    max_qualified = max(0, min(int(max_qualified), 5))

    rejected = {key: 0 for key in REJECT_LABELS}
    unverified: list[dict] = []
    candidates: list[dict] = []
    seen_urls: set[str] = set()

    for signal in signal_list:
        key = safe_url(signal.url) or signal.url
        if key in seen_urls:
            rejected["tekrar"] += 1
            continue
        seen_urls.add(key)

        if signal.status == "closed":
            rejected["kapali"] += 1
            continue
        if signal.kind in {"seller", "promotional"}:
            rejected["satici_tanitim"] += 1
            continue
        if signal.kind != "buyer":
            rejected["talep_yok"] += 1
            continue
        if signal.status != "open":
            unverified.append(_unverified(signal, "durum_acik_degil"))
            continue

        published = radar.timestamp(signal.published_at)
        if published is None:
            unverified.append(_unverified(signal, "tarih_yok"))
            continue
        age = now - published
        if age > timedelta(days=days):
            rejected["eski"] += 1
            continue
        if age < -timedelta(days=1):
            unverified.append(_unverified(signal, "tarih_gelecek"))
            continue
        if not is_concrete(signal):
            rejected["somut_degil"] += 1
            continue
        candidates.append(_entry(signal, now))

    candidates.sort(key=lambda entry: entry["url"])
    candidates.sort(key=lambda entry: entry["published_at"] or "", reverse=True)
    candidates.sort(key=lambda entry: entry["score"], reverse=True)

    shown = candidates[:max_qualified]
    return {
        "qualified": shown,
        "deferred": max(0, len(candidates) - len(shown)),
        "unverified": unverified[:50],
        "unverified_count": len(unverified),
        "rejected": rejected,
        "rejected_count": sum(rejected.values()),
        "counts": {
            "input": len(signal_list),
            "qualified": len(shown),
            "qualified_total": len(candidates),
            "deferred": max(0, len(candidates) - len(shown)),
            "unverified": len(unverified),
            "rejected": sum(rejected.values()),
        },
    }
