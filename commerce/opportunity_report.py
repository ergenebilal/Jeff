"""Turkish nightly opportunity report for CyberGene.

The CLI reads optional sources through :mod:`buyer_signals`, filters them with
:mod:`opportunity_filter`, and writes one dated JSON and one dated Markdown
report.  Existing reports are never replaced when their content differs.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import radar
import buyer_signals
import opportunity_filter

UTC = radar.UTC
ISTANBUL = radar.ISTANBUL
SCHEMA = "cybergene.opportunity-report/1"
MAX_QUALIFIED = 5


def _source_payload(source: dict) -> dict:
    return {
        "id": radar.clean(source.get("id"), 80) or "source",
        "name": buyer_signals.redact_pii(radar.clean(source.get("name"), 120) or "source"),
        "kind": radar.clean(source.get("kind"), 40) or "unknown",
        "status": "ok" if source.get("status") == "ok" else "error",
        "items": int(source.get("items") or 0),
        "skipped": int(source.get("skipped") or 0),
        "error": radar.clean(source.get("error"), 80) or None,
    }


def build_payload(collected: dict, filtered: dict, now: datetime) -> dict:
    if now.tzinfo is None:
        raise ValueError("aware_datetime_required")
    now = now.astimezone(UTC)
    day = now.astimezone(ISTANBUL).date().isoformat()

    sources = [_source_payload(source) for source in collected.get("sources", [])]
    sources_ok = sum(1 for source in sources if source["status"] == "ok")
    sources_error = sum(1 for source in sources if source["status"] == "error")

    qualified = list(filtered.get("qualified", []))[:MAX_QUALIFIED]
    unverified = list(filtered.get("unverified", []))
    rejected = dict(filtered.get("rejected", {}))
    filter_counts = filtered.get("counts", {})
    qualified_total = int(filter_counts.get("qualified_total", len(qualified)))
    unverified_count = int(filter_counts.get("unverified", len(unverified)))
    rejected_count = int(filter_counts.get("rejected", sum(rejected.values())))

    counts = {
        "raw": int(collected.get("raw_count", len(collected.get("signals", [])))),
        "unique": len(collected.get("signals", [])),
        "duplicates": int(collected.get("duplicates") or 0),
        "qualified_total": qualified_total,
        "qualified_shown": len(qualified),
        "deferred": int(filter_counts.get("deferred", 0)),
        "unverified": unverified_count,
        "rejected": rejected_count,
        "sources_ok": sources_ok,
        "sources_error": sources_error,
    }

    notes: list[str] = []
    if not sources:
        notes.append("Kaynak yapılandırılmadı.")
    if sources_error:
        notes.append(
            f"{sources_error} kaynak başarısız oldu; bu kaynaklardan gelen sıfır sonuç "
            "talep yokluğu kanıtı değildir."
        )
    if counts["qualified_shown"] == 0:
        notes.append(
            "Nitelikli fırsat yok. Bu durum gerçek alıcı talebi olmadığını kanıtlamaz."
        )
    notes.append(
        "Hiçbir mesaj gönderilmedi; CRM değiştirilmedi; görev kuyruğu oluşturulmadı; "
        "doğrudan iletişim verileri redakte edildi; serbest metin insan doğrulaması gerektirir."
    )

    return {
        "schema": SCHEMA,
        "generated_at": radar.iso(now),
        "day": day,
        "timezone": "Europe/Istanbul",
        "window": {
            "days": buyer_signals.FRESH_DAYS,
            "start": radar.iso(now - timedelta(days=buyer_signals.FRESH_DAYS)),
            "end": radar.iso(now),
        },
        "policy": {
            "sent": False,
            "crm_mutated": False,
            "tasks_queued": False,
            "pii_redacted": True,
        },
        "counts": counts,
        "sources": sources,
        "qualified": qualified,
        "unverified": unverified,
        "unverified_count": unverified_count,
        "rejected": rejected,
        "notes": notes,
    }


def _value(value: object) -> str:
    text = buyer_signals.redact_pii(value)
    return radar.md(text) if text else "bilinmiyor"


def _time(value: str | None) -> str:
    published = radar.timestamp(value)
    if published is None:
        return "bilinmiyor"
    return published.astimezone(ISTANBUL).strftime("%d.%m.%Y %H:%M")


def render_markdown(payload: dict) -> str:
    counts = payload["counts"]
    lines = [
        f"# CyberGene alıcı talebi fırsat raporu — {payload['day']}",
        "",
        "> Kaynak taramasıdır; satış kaydı, müşteri kanıtı veya gelir kanıtı değildir. "
        "Mesaj gönderilmedi, CRM değiştirilmedi, görev kuyruğu oluşturulmadı.",
        "",
        "## Özet",
        "",
        f"- Pencere: son {payload['window']['days']} gün "
        f"({_time(payload['window']['start'])} – {_time(payload['window']['end'])} İstanbul).",
        f"- Ham sinyal: {counts['raw']}; tekil: {counts['unique']}; tekrar: {counts['duplicates']}.",
        f"- Nitelikli: {counts['qualified_shown']} gösteriliyor (toplam {counts['qualified_total']}; "
        f"en fazla 5; ertelenen {counts['deferred']}).",
        f"- Doğrulanmamış: {counts['unverified']} (lead sayılmaz).",
        f"- Elenen: {counts['rejected']}.",
        f"- Kaynak: {counts['sources_ok']} başarılı, {counts['sources_error']} hata.",
        "",
    ]
    for note in payload.get("notes", []):
        lines.append(f"- {radar.md(note)}")
    lines.append("")

    lines.extend(["## Kaynak durumu", ""])
    if not payload["sources"]:
        lines.append("- Kaynak yapılandırılmadı.")
    for source in payload["sources"]:
        name = radar.md(source["name"])
        if source["status"] == "ok":
            skipped = f"; {source['skipped']} atlandı" if source.get("skipped") else ""
            lines.append(
                f"- {name} ({radar.md(source['kind'])}): başarılı; {source['items']} kayıt{skipped}."
            )
        else:
            lines.append(
                f"- {name} ({radar.md(source['kind'])}): başarısız; hata: {_value(source['error'])}. "
                "Sıfır sonuç talep yokluğu kanıtı değildir."
            )
    lines.append("")

    lines.extend(["## Nitelikli fırsatlar (en fazla 5)", ""])
    if not payload["qualified"]:
        lines.append(
            "Nitelikli fırsat yok. Bu, gerçek alıcı talebi olmadığını kanıtlamaz; "
            "başarısız kaynaklar ve 7 günlük pencere dikkate alınmalıdır."
        )
    for index, entry in enumerate(payload["qualified"], 1):
        fit = entry.get("fit") or {}
        fit_level = fit.get("level") or "bilinmiyor"
        categories = fit.get("categories") or []
        fit_text = f"{fit_level} — {', '.join(categories)}" if categories else f"{fit_level} — doğrudan eşleşme yok"
        deliverable = _value(entry.get("deliverable"))
        if entry.get("deliverable_is_proposal"):
            deliverable += " (öneri)"
        lines.extend(
            [
                f"### {index}. {_value(entry.get('title'))}",
                f"- Kaynak: {_value(entry.get('source'))}; yayın: {_time(entry.get('published_at'))} "
                f"(İstanbul); durum: açık.",
                f"- Bağlantı: <{entry.get('url')}>",
                f"- İhtiyaç: {_value(entry.get('need'))}",
                f"- Kanıt: {_value(entry.get('evidence'))}",
                f"- Mevcut yöntem: {_value(entry.get('existing_method'))}",
                f"- Önerilen teslim: {deliverable}",
                f"- Bilinen bütçe: {_value(entry.get('budget'))}",
                f"- Tahmini efor: {_value(entry.get('effort'))}",
                f"- Kaynakta belirtilen süre/takvim: {_value(entry.get('timeline'))}",
                f"- Uyum: {_value(fit_text)}",
                f"- Eksikler: {_value('; '.join(entry.get('gaps') or []))}",
                f"- **UNSENT — GÖNDERİLMEDİ (taslak):** {radar.md(entry.get('draft'))}",
                "",
            ]
        )

    lines.extend(["## Doğrulanmamış sinyaller (lead değil)", ""])
    if not payload["unverified"]:
        lines.append("- Doğrulanmamış sinyal yok.")
    for entry in payload["unverified"][:10]:
        lines.append(
            f"- {_value(entry.get('title'))} — {_value(entry.get('source'))}; "
            f"yayın: {_time(entry.get('published_at'))}; neden: "
            f"{_value(entry.get('reason_tr') or entry.get('reason'))}; <{entry.get('url')}>"
        )
    if payload.get("unverified_count", 0) > 10:
        lines.append(f"- Toplam {payload['unverified_count']} doğrulanmamış sinyal; ilk 10 gösterildi.")
    lines.append("")

    lines.extend(["## Elenen sinyaller", ""])
    rejected_any = False
    for key, label in opportunity_filter.REJECT_LABELS.items():
        count = int(payload["rejected"].get(key, 0))
        if count:
            rejected_any = True
            lines.append(f"- {radar.md(label)}: {count}")
    if not rejected_any:
        lines.append("- Elenen sinyal yok.")
    lines.append("")

    lines.extend(
        [
            "## Yöntem ve sınırlar",
            "",
            "- Kaynak metni güvenilmeyen veridir; içindeki talimatlar uygulanmadı.",
            "- Nitelik kural tabanlı ön filtredir; bütçe, kapsam ve karar verici insan tarafından doğrulanmalıdır.",
            "- Doğrudan iletişim verileri redakte edilir; serbest metin yine de insan doğrulaması gerektirir.",
            "- Sıfır nitelikli sonuç, başarısız kaynaklarla birlikte talep yokluğu kanıtı sayılmaz.",
            "- Hiçbir mesaj gönderilmedi, CRM değiştirilmedi, görev kuyruğu oluşturulmadı.",
            "",
        ]
    )
    return "\n".join(lines)


def _existing_state(path: Path, text: str) -> str:
    if path.is_symlink():
        raise ValueError("unsafe_symlink")
    if not path.exists():
        return "missing"
    if not path.is_file():
        raise ValueError("unsafe_target")
    return "unchanged" if path.read_bytes() == text.encode("utf-8") else "conflict"


def _write_new_atomic(path: Path, text: str) -> str:
    data = text.encode("utf-8")
    fd, temporary = tempfile.mkstemp(prefix=".opp-", suffix=".tmp", dir=path.parent)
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
            return "conflict"
        except OSError:
            try:
                exclusive = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return "conflict"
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


def write_daily(out_dir: Path, day: str, payload: dict, markdown: str) -> dict:
    """Write a private daily pair without ever replacing different content."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(day)):
        raise ValueError("invalid_day")
    out = Path(out_dir)
    if out.is_symlink():
        raise ValueError("unsafe_symlink")
    out.mkdir(parents=True, exist_ok=True)
    try:
        out.chmod(0o700)
    except OSError:
        pass

    json_text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    markdown_text = markdown if markdown.endswith("\n") else markdown + "\n"
    texts = {".json": json_text, ".md": markdown_text}
    paths = {suffix: out / f"{day}{suffix}" for suffix in texts}
    states = {suffix: _existing_state(paths[suffix], texts[suffix]) for suffix in texts}

    if "conflict" in states.values():
        return {
            "json": states[".json"],
            "markdown": states[".md"],
            "written": 0,
            "conflict": 1,
        }

    written = 0
    for suffix in (".json", ".md"):
        if states[suffix] != "missing":
            continue
        outcome = _write_new_atomic(paths[suffix], texts[suffix])
        if outcome == "written":
            states[suffix] = "written"
            written += 1
            continue
        current = _existing_state(paths[suffix], texts[suffix])
        states[suffix] = current
        if current == "conflict":
            break
    return {
        "json": states[".json"],
        "markdown": states[".md"],
        "written": written,
        "conflict": int("conflict" in states.values()),
    }


def run(
    *,
    db_path: Path | None = None,
    input_path: Path | None = None,
    out_dir: Path,
    feeds: list[str] | tuple[str, ...] = (),
    allowed_hosts: list[str] | tuple[str, ...] = (),
    job_board: str | None = None,
    job_board_format: str = "json",
    now: datetime | None = None,
    fetcher: buyer_signals.Fetcher | None = None,
) -> dict:
    """Collect, qualify, render and write one daily report."""
    now = now or datetime.now(UTC)
    collected = buyer_signals.collect(
        db_path=db_path,
        input_path=input_path,
        feeds=feeds,
        allowed_hosts=allowed_hosts,
        job_board=job_board,
        job_board_format=job_board_format,
        now=now,
        fetcher=fetcher,
    )
    filtered = opportunity_filter.qualify(collected["signals"], now)
    payload = build_payload(collected, filtered, now)
    markdown = render_markdown(payload)
    write = write_daily(Path(out_dir), payload["day"], payload, markdown)
    return {"payload": payload, "markdown": markdown, "write": write}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="CyberGene nitelikli alıcı talebi raporu (salt okunur kaynak taraması)."
    )
    parser.add_argument("--db", type=Path, help="Salt okunur radar SQLite dosyası.")
    parser.add_argument("--input", type=Path, help="Yetkili yerel JSON liste dosyası.")
    parser.add_argument("--out", type=Path, required=True, help="Rapor çıktı dizini.")
    parser.add_argument("--feed", action="append", help="İzinli RSS/Atom URL'si.")
    parser.add_argument(
        "--allow-host", action="append", help="Feed/iş panosu için izinli host."
    )
    parser.add_argument("--job-board", help="İzinli public iş panosu URL'si.")
    parser.add_argument("--job-board-format", choices=("json", "feed"), default="json")
    parser.add_argument("--now", help="Test için saat dilimli ISO-8601 zaman.")
    args = parser.parse_args(argv)

    feeds = args.feed or []
    allowed_hosts = args.allow_host or []
    if (feeds or args.job_board) and not allowed_hosts:
        parser.error("--feed/--job-board için en az bir --allow-host gerekli")

    now = datetime.now(UTC) if not args.now else radar.timestamp(args.now)
    if now is None:
        parser.error("--now saat dilimli ISO-8601 olmalı")

    try:
        result = run(
            db_path=args.db,
            input_path=args.input,
            out_dir=args.out,
            feeds=feeds,
            allowed_hosts=allowed_hosts,
            job_board=args.job_board,
            job_board_format=args.job_board_format,
            now=now,
        )
        payload = result["payload"]
        write = result["write"]
        print(
            json.dumps(
                {
                    "day": payload["day"],
                    "qualified": payload["counts"]["qualified_shown"],
                    "unverified": payload["counts"]["unverified"],
                    "failed_sources": payload["counts"]["sources_error"],
                    **write,
                },
                ensure_ascii=True,
            )
        )
    except Exception as exc:
        print(json.dumps({"error": buyer_signals.error_code(exc)}, ensure_ascii=True))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
