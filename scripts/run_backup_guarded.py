#!/usr/bin/env python3
"""Guarded entry point for the daily Jeff backup on Linux (cron).

Refuses to start unless the destination filesystem has room for the next archive: free space must be
at least max(30 GiB, 3 x the newest existing archive). A non-blocking flock prevents two cron runs from
overlapping. Retention is off (--keep 0) because prune() is report-only and never deletes archives.

Exit status: 0 success, 2 not enough free space, 3 another run holds the lock, 4 unsupported platform,
otherwise the exit code of jeff_backup.py.

    # crontab -u hermes -e
    15 3 * * * /usr/bin/python3 /home/hermes/jeff_repo/scripts/run_backup_guarded.py
"""
import shutil
import subprocess
import sys
from pathlib import Path

DEST = Path('/home/hermes/backups')
MIN_FREE_BYTES = 30 * 1024 ** 3
HEADROOM_COPIES = 3


def latest_archive_size(directory):
    archives = sorted(Path(directory).glob('jeff-backup-*.tar.gz'), key=lambda p: p.stat().st_mtime)
    return archives[-1].stat().st_size if archives else 0


def required_free_bytes(directory):
    return max(MIN_FREE_BYTES, HEADROOM_COPIES * latest_archive_size(directory))


def acquire_lock(directory):
    """Exclusive non-blocking lock; None when another run holds it, 'unsupported' off POSIX."""
    try:
        import fcntl
    except ImportError:
        return 'unsupported'
    handle = open(Path(directory) / '.run_backup_guarded.lock', 'a+')
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle, fcntl


def main():
    DEST.mkdir(parents=True, exist_ok=True)
    lock = acquire_lock(DEST)
    if lock == 'unsupported':
        print('ERROR: flock is unavailable; this runner is Linux-only', file=sys.stderr)
        return 4
    if lock is None:
        print('ERROR: another backup run holds ' + str(DEST / '.run_backup_guarded.lock'), file=sys.stderr)
        return 3
    handle, fcntl = lock
    try:
        needed = required_free_bytes(DEST)
        free = shutil.disk_usage(DEST).free
        if free < needed:
            print(f'ERROR: {DEST} has {free / 1024 ** 3:.1f} GiB free, need {needed / 1024 ** 3:.1f} GiB',
                  file=sys.stderr)
            return 2
        script = Path(__file__).resolve().with_name('jeff_backup.py')
        return subprocess.run([sys.executable, str(script), '--dest', str(DEST), '--keep', '0']).returncode
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


if __name__ == '__main__':
    sys.exit(main())
