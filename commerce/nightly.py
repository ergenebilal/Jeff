#!/usr/bin/env python3
"""Nightly independent commerce run.

Two fixed steps, executed even if the first one fails:

  1. freelancer_feed.py --db DB --out STATE/reports
  2. /usr/bin/node quote/teklif-taslagi.js --input FILE --out STATE/drafts
     for every eligible file in STATE/approved

No network access, no CRM calls, no outgoing messages. Only aggregate counts
are recorded; file contents and paths are never logged or reported.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX test hosts only
    fcntl = None

ROOT = Path(__file__).resolve().parent
NODE_BIN = "/usr/bin/node"
FEED_SCRIPT = "freelancer_feed.py"
QUOTE_SCRIPT = os.path.join("quote", "teklif-taslagi.js")

MAX_INPUT_BYTES = 5 * 1024 * 1024
FEED_TIMEOUT_SECONDS = 1800
DRAFT_TIMEOUT_SECONDS = 300

DIR_MODE = 0o700
FILE_MODE = 0o600


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="nightly")
    parser.add_argument("--state", required=True, help="commerce state root")
    parser.add_argument("--db", required=True, help="radar sqlite database path")
    return parser.parse_args(argv)


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    try:
        os.chmod(path, DIR_MODE)
    except OSError:
        pass


def _acquire_lock(state: Path) -> int | None:
    fd = os.open(state / ".nightly.lock", os.O_RDWR | os.O_CREAT, FILE_MODE)
    if fcntl is None:
        return fd
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _release_lock(fd: int) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def scan_approved(approved_dir: Path) -> tuple[list[Path], int]:
    try:
        entries = sorted(approved_dir.iterdir(), key=lambda item: item.name)
    except FileNotFoundError:
        return [], 0

    files: list[Path] = []
    skipped = 0
    for entry in entries:
        if entry.suffix.lower() != ".json":
            continue
        try:
            info = entry.lstat()
        except OSError:
            skipped += 1
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            skipped += 1
            continue
        if info.st_size > MAX_INPUT_BYTES:
            skipped += 1
            continue
        files.append(entry)
    return files, skipped


def run_feed(root: Path, database: str, state: Path, timeout: int) -> dict:
    result = {"status": "failed", "returncode": None}
    script = root / FEED_SCRIPT
    if not script.is_file():
        result["status"] = "missing"
        return result

    command = [
        sys.executable,
        str(script),
        "--db",
        database,
        "--out",
        str(state / "reports"),
    ]
    try:
        completed = subprocess.run(
            command,
            timeout=timeout,
            capture_output=True,
            text=True,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result["status"] = "timeout"
        return result
    except Exception:
        result["status"] = "error"
        return result

    result["returncode"] = completed.returncode
    result["status"] = "ok" if completed.returncode == 0 else "failed"
    return result


def run_drafts(root: Path, files: list[Path], state: Path, timeout: int) -> dict:
    counts = {"attempted": len(files), "succeeded": 0, "failed": 0, "timed_out": 0}
    if not files:
        return counts

    script = root / QUOTE_SCRIPT
    if not script.is_file():
        counts["failed"] = len(files)
        return counts

    for source in files:
        command = [
            NODE_BIN,
            str(script),
            "--input",
            str(source),
            "--out",
            str(state / "drafts"),
        ]
        try:
            completed = subprocess.run(
                command,
                timeout=timeout,
                capture_output=True,
                text=True,
                check=False,
            )
        except subprocess.TimeoutExpired:
            counts["timed_out"] += 1
            continue
        except Exception:
            counts["failed"] += 1
            continue

        if completed.returncode == 0:
            counts["succeeded"] += 1
        else:
            counts["failed"] += 1
    return counts


def write_status(state: Path, status: dict) -> Path:
    status_dir = state / "status"
    _ensure_private_dir(status_dir)
    target = status_dir / f"nightly-{status['date']}.json"

    fd, temporary = tempfile.mkstemp(prefix=".nightly-", suffix=".tmp", dir=status_dir)
    tmp_path = Path(temporary)
    try:
        try:
            os.fchmod(fd, FILE_MODE)
        except (AttributeError, OSError):
            pass
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with handle:
            json.dump(status, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return target


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    state = Path(args.state)
    _ensure_private_dir(state)

    now = datetime.now(timezone.utc)
    status = {
        "date": now.strftime("%Y-%m-%d"),
        "generated_at": now.isoformat(timespec="seconds"),
        "disabled": False,
        "feed": None,
        "approved": {"total": 0, "skipped": 0},
        "drafts": {"attempted": 0, "succeeded": 0, "failed": 0, "timed_out": 0},
        "failures": 0,
        "ok": False,
    }

    if (state / "DURDUR").exists():
        status["disabled"] = True
        status["ok"] = True
        write_status(state, status)
        return 0

    lock_fd = _acquire_lock(state)
    if lock_fd is None:
        print("nightly: another run is active; skipping", file=sys.stderr)
        return 0

    try:
        _ensure_private_dir(state / "reports")
        _ensure_private_dir(state / "drafts")

        feed = run_feed(ROOT, args.db, state, FEED_TIMEOUT_SECONDS)
        status["feed"] = feed
        failures = 0 if feed["status"] == "ok" else 1

        try:
            files, skipped = scan_approved(state / "approved")
        except OSError:
            files, skipped = [], 0
            status["scan_failed"] = True
            failures += 1

        status["approved"] = {"total": len(files), "skipped": skipped}
        drafts = run_drafts(ROOT, files, state, DRAFT_TIMEOUT_SECONDS)
        status["drafts"] = drafts
        failures += drafts["failed"] + drafts["timed_out"]
        status["failures"] = failures
        status["ok"] = failures == 0

        write_status(state, status)
        print(f"nightly: ok={status['ok']} failures={failures}", file=sys.stderr)
        return 0 if failures == 0 else 1
    finally:
        _release_lock(lock_fd)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        print("nightly: fatal error", file=sys.stderr)
        raise SystemExit(1)
