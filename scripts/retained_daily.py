#!/usr/bin/env python3
"""Daily verified backup with evidence-based retention (Linux, stdlib only).

Runs the sibling ``run_backup_guarded.py`` (which keeps its own lock and free-space floor), requires
``jeff_backup.read_verification_receipt`` to return ``(True, message)``, then re-reads the fresh
``.verified-backup.json`` written by that verification and matches it against the newest strict
``jeff-backup-YYYYMMDD-HHMMSS.tar.gz`` archive. The native receipt fields ``version`` (1), ``ok``,
``archive``, ``archive_bytes``, ``archive_mtime_ns``, ``archive_sha256`` and ``method`` must agree
with the archive on disk, and the whole native dictionary is copied verbatim into an immutable
``.<archive>.verified.json`` receipt with mode 0600.

On a genuinely new archive the newest three verified dailies are kept and older verified dailies are
deleted only with all of the following: a valid ``.offsite-copy-ok`` marker, three verified
survivors, and unchanged device/inode/size/mtime for every survivor, every candidate and the
offsite-protected archive, re-checked before each unlink.

Protected from deletion: the newest three verified archives, ``jeff-backup-20261130-030004.tar.gz``,
``jeff-backup-20261213-222111.tar.gz``, whatever ``.offsite-copy-ok`` names, every archive older than
``jeff-backup-20261214-090858.tar.gz``, and every archive without a valid receipt. Symlinks, hard
links, foreign files and receipt files are never removed or followed.

Usage:
    retained_daily.py cron daily      # backup once, then retain
    retained_daily.py --init          # snapshot the current verified archive, no prune
    retained_daily.py --dry-run       # read-only preview of planned deletions

Exit status: 0 success, 2 not enough free space, 3 another run holds the lock, 4 invalid or missing
evidence (nothing pruned), 5 raced change detected (pruning stopped), 64 usage error. Any other code
is the exit status of run_backup_guarded.py.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat as statmod
import subprocess
import sys
from pathlib import Path

DEST = Path('/home/hermes/backups')
HOME = DEST.parent
BACKUP_SCRIPT = 'run_backup_guarded.py'
LOCK_NAME = '.retained_daily.lock'
FRESH_RECEIPT_NAME = '.verified-backup.json'
OFFSITE_MARKER = '.offsite-copy-ok'

ARCHIVE_PATTERN = r'jeff-backup-(\d{8})-(\d{6})\.tar\.gz'
ARCHIVE_RE = re.compile(r'^' + ARCHIVE_PATTERN + r'$')
ARCHIVE_SEARCH = re.compile(ARCHIVE_PATTERN)

RECEIPT_METHODS = frozenset({
    'archive_core_crc_and_consistent_database_snapshots',
    'restored_database_integrity_and_archive_core',
})
RECEIPT_MODE = 0o600
MAX_RECEIPT_BYTES = 256 * 1024

ALWAYS_KEEP = frozenset({
    'jeff-backup-20261130-030004.tar.gz',
    'jeff-backup-20261213-222111.tar.gz',
})
RETENTION_CUTOFF = 'jeff-backup-20261214-090858.tar.gz'
RETAIN_COUNT = 3
MIN_FREE_BYTES = 30 * 1024 ** 3
HEADROOM_COPIES = 3
CHUNK = 1024 * 1024

EXIT_OK = 0
EXIT_NO_SPACE = 2
EXIT_LOCKED = 3
EXIT_EVIDENCE = 4
EXIT_RACE = 5
EXIT_USAGE = 64


class RetentionError(Exception):
    """Base class for fail-closed retention problems."""


class EvidenceError(RetentionError):
    """A receipt, archive or marker does not support the decision."""


class RaceError(RetentionError):
    """An archive changed between validation and deletion."""


class UsageError(Exception):
    """Unparsable command line."""


class HelpRequested(Exception):
    """--help seen."""


# --------------------------------------------------------------------------- helpers

def native_int(value):
    """The value when it is a real non-negative int, never bool or numeric text."""
    return value if type(value) is int and value >= 0 else None


def native_digest(value):
    """The value when it is the lowercase hex digest hashlib produces."""
    return value if isinstance(value, str) and re.fullmatch(r'[a-f0-9]{64}', value) else None


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(CHUNK), b''):
            digest.update(block)
    return digest.hexdigest()


def stat_signature(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def archive_stat(directory, name):
    """Return lstat for a plain, singly-linked regular archive; None otherwise."""
    path = Path(directory) / name
    try:
        st = path.lstat()
    except OSError:
        return None
    if statmod.S_ISLNK(st.st_mode) or not statmod.S_ISREG(st.st_mode):
        return None
    if st.st_nlink != 1:
        return None
    return st


def receipt_stat(path):
    """lstat for a private, singly-linked regular receipt; None otherwise."""
    try:
        st = Path(path).lstat()
    except OSError:
        return None
    if statmod.S_ISLNK(st.st_mode) or not statmod.S_ISREG(st.st_mode):
        return None
    if st.st_nlink != 1 or st.st_mode & 0o077:
        return None
    return st


def read_private_json(path):
    """Parse a private receipt without ever following a symlink; None on any doubt."""
    path = Path(path)
    st = receipt_stat(path)
    if st is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    except OSError:
        return None
    try:
        opened = os.fstat(fd)
        if (not statmod.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or opened.st_mode & 0o077
                or stat_signature(opened) != stat_signature(st)):
            return None
        chunks = []
        total = 0
        while True:
            block = os.read(fd, CHUNK)
            if not block:
                break
            total += len(block)
            if total > MAX_RECEIPT_BYTES:
                return None
            chunks.append(block)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        return json.loads(b''.join(chunks).decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None


def receipt_path(directory, name):
    return Path(directory) / ('.' + name + '.verified.json')


def receipt_key(receipt):
    """Comparison key of a native receipt, or None when it violates the schema."""
    if not isinstance(receipt, dict):
        return None
    version = receipt.get('version')
    if type(version) is not int or version != 1:
        return None
    if receipt.get('ok') is not True:
        return None
    if receipt.get('method') not in RECEIPT_METHODS:
        return None
    archive = receipt.get('archive')
    if not isinstance(archive, str) or not ARCHIVE_RE.match(archive):
        return None
    size = native_int(receipt.get('archive_bytes'))
    mtime = native_int(receipt.get('archive_mtime_ns'))
    digest = native_digest(receipt.get('archive_sha256'))
    if size is None or mtime is None or digest is None:
        return None
    return (archive, size, mtime, digest, receipt['method'], True, 1)


def normalized_receipt(receipt, name, st):
    """The untouched native receipt when it matches ``name`` and its lstat; None otherwise."""
    key = receipt_key(receipt)
    if key is None:
        return None
    if key[0] != name or key[1] != st.st_size or key[2] != st.st_mtime_ns:
        return None
    return receipt


def _write_bytes(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, RECEIPT_MODE)
    try:
        try:
            os.fchmod(fd, RECEIPT_MODE)
        except OSError:
            pass
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def write_new_atomic(target, text):
    """Create ``target`` atomically and never overwrite an existing file.

    Raises FileExistsError when ``target`` is already present.
    """
    data = text.encode('utf-8')
    tmp = target.parent / ('.' + target.name + '.tmp.' + os.urandom(4).hex())
    try:
        _write_bytes(tmp, data)
        try:
            os.link(tmp, target)
        except FileExistsError:
            raise
        except OSError:
            _write_bytes(target, data)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# --------------------------------------------------------------------------- state

def discover_archives(directory):
    """Strict-format archive names, newest first."""
    try:
        entries = list(Path(directory).iterdir())
    except OSError as exc:
        raise EvidenceError('cannot list {}: {}'.format(directory, exc)) from exc
    return sorted(
        (entry.name for entry in entries if ARCHIVE_RE.match(entry.name)),
        reverse=True,
    )


def receipt_for(directory, name):
    st = archive_stat(directory, name)
    if st is None:
        return None
    return normalized_receipt(read_private_json(receipt_path(directory, name)), name, st)


def verified_names(directory):
    return [name for name in discover_archives(directory) if receipt_for(directory, name)]


def newest_archive_size(directory):
    latest = 0
    newest_mtime = None
    for name in discover_archives(directory):
        st = archive_stat(directory, name)
        if st is None:
            continue
        if newest_mtime is None or st.st_mtime >= newest_mtime:
            newest_mtime = st.st_mtime
            latest = st.st_size
    return latest


def latest_archive(directory):
    """Name of the newest strict plain archive by mtime_ns, or None."""
    latest = None
    for name in discover_archives(directory):
        st = archive_stat(directory, name)
        if st is None:
            continue
        if latest is None or st.st_mtime_ns > latest[1]:
            latest = (name, st.st_mtime_ns)
    return None if latest is None else latest[0]


def read_offsite_archive(directory):
    """Archive named by the private JSON ``.offsite-copy-ok``; EvidenceError when invalid.

    The protected archive is deliberately hardlinked, so ``archive_stat`` cannot be used here:
    its strict single-link rule would reject a valid marker. Existence is checked with lstat
    instead, which still refuses symlinks and non-regular files.
    """
    path = Path(directory) / OFFSITE_MARKER
    try:
        st = path.lstat()
    except OSError as exc:
        raise EvidenceError('{} is missing: {}'.format(OFFSITE_MARKER, exc)) from exc
    if statmod.S_ISLNK(st.st_mode) or not statmod.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise EvidenceError('{} is not a plain file'.format(OFFSITE_MARKER))
    if st.st_size > 4096:
        raise EvidenceError('{} is implausibly large'.format(OFFSITE_MARKER))
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    except OSError as exc:
        raise EvidenceError('cannot read {}: {}'.format(OFFSITE_MARKER, exc)) from exc
    try:
        if stat_signature(os.fstat(fd)) != stat_signature(st):
            raise EvidenceError('{} changed while opening'.format(OFFSITE_MARKER))
        raw = os.read(fd, 4097)
    except OSError as exc:
        raise EvidenceError('cannot read {}: {}'.format(OFFSITE_MARKER, exc)) from exc
    finally:
        os.close(fd)
    if len(raw) > 4096:
        raise EvidenceError('{} is implausibly large'.format(OFFSITE_MARKER))
    try:
        marker = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise EvidenceError('{} is not valid JSON: {}'.format(OFFSITE_MARKER, exc)) from exc
    if not isinstance(marker, dict):
        raise EvidenceError('{} is not a JSON object'.format(OFFSITE_MARKER))
    version = marker.get('version')
    if type(version) is not int or version != 1:
        raise EvidenceError('{} has an unsupported version'.format(OFFSITE_MARKER))
    if marker.get('client_hash_verified') is not True:
        raise EvidenceError('{} does not confirm the client hash'.format(OFFSITE_MARKER))
    name = marker.get('archive')
    if not isinstance(name, str) or not ARCHIVE_RE.fullmatch(name):
        raise EvidenceError('{} does not name a strict archive'.format(OFFSITE_MARKER))
    try:
        archive = (Path(directory) / name).lstat()
    except OSError as exc:
        raise EvidenceError(
            '{} names missing archive {}: {}'.format(OFFSITE_MARKER, name, exc)
        ) from exc
    if statmod.S_ISLNK(archive.st_mode) or not statmod.S_ISREG(archive.st_mode):
        raise EvidenceError(
            '{} names a non-regular archive {}'.format(OFFSITE_MARKER, name)
        )
    return name


def plan_retention(directory):
    """Return (retained newest verified names, deletable older verified names)."""
    names = verified_names(directory)
    retained = names[:RETAIN_COUNT]
    if len(names) <= RETAIN_COUNT:
        return retained, []

    protected = set(ALWAYS_KEEP)
    protected.add(read_offsite_archive(directory))

    candidates = []
    for name in names[RETAIN_COUNT:]:
        if name in protected:
            continue
        if name < RETENTION_CUTOFF:
            continue
        if archive_stat(directory, name) is None:
            continue
        candidates.append(name)
    return retained, candidates


# --------------------------------------------------------------------------- backups

def run_backup(directory):
    """Run the sibling guarded backup; it owns its own lock, floor and destination."""
    script = Path(__file__).resolve().with_name(BACKUP_SCRIPT)
    return subprocess.run([sys.executable, str(script)]).returncode


def read_verification_receipt(directory, home):
    """Return jeff_backup's native ``(True, message)``; raise on any other result."""
    try:
        import jeff_backup
    except ImportError as exc:
        raise EvidenceError('cannot import jeff_backup: {}'.format(exc)) from exc
    try:
        result = jeff_backup.read_verification_receipt(str(directory), str(home))
    except Exception as exc:  # unknown contract: any failure is missing evidence
        raise EvidenceError('jeff_backup.read_verification_receipt failed: {}'.format(exc)) from exc
    if not isinstance(result, (tuple, list)) or len(result) != 2:
        raise EvidenceError('jeff_backup.read_verification_receipt did not return (ok, message)')
    ok, _message = result
    if ok is not True:
        raise EvidenceError('fresh backup verification did not succeed')
    return result


def verified_receipt_from_backup(directory, home):
    """Require passing verification, then match the fresh native receipt to the newest archive."""
    result = read_verification_receipt(directory, home)
    if not isinstance(result, (tuple, list)) or len(result) != 2 or result[0] is not True:
        raise EvidenceError('fresh backup verification did not succeed')
    fresh = read_private_json(Path(directory) / FRESH_RECEIPT_NAME)
    if not isinstance(fresh, dict):
        raise EvidenceError('{} is missing, not private or not an object'.format(FRESH_RECEIPT_NAME))
    name = fresh.get('archive')
    if not isinstance(name, str):
        raise EvidenceError('{} does not name an archive'.format(FRESH_RECEIPT_NAME))
    if latest_archive(directory) != name:
        raise EvidenceError('{} does not describe the newest archive'.format(FRESH_RECEIPT_NAME))
    st = archive_stat(directory, name)
    if st is None:
        raise EvidenceError('{} is not a plain archive file'.format(name))
    receipt = normalized_receipt(fresh, name, st)
    if receipt is None:
        raise EvidenceError('{} does not match {}'.format(FRESH_RECEIPT_NAME, name))
    before = stat_signature(st)
    actual = sha256_file(Path(directory) / name)
    after = archive_stat(directory, name)
    if after is None or stat_signature(after) != before:
        raise RaceError('{} changed while it was verified'.format(name))
    if actual != native_digest(receipt['archive_sha256']):
        raise EvidenceError('{} digest does not match {}'.format(name, FRESH_RECEIPT_NAME))
    return receipt


def store_receipt(directory, receipt):
    if receipt_key(receipt) is None:
        raise EvidenceError('refusing to store a non-native verification receipt')
    target = receipt_path(directory, receipt['archive'])
    payload = json.dumps(receipt, indent=2, sort_keys=True) + '\n'
    try:
        write_new_atomic(target, payload)
        return True
    except FileExistsError:
        existing = read_private_json(target)
        if receipt_key(existing) != receipt_key(receipt):
            raise EvidenceError('existing receipt {} conflicts with the backup'.format(target.name))
        return False


# --------------------------------------------------------------------------- retention

def validate_one(directory, name):
    path = Path(directory) / name
    st = archive_stat(directory, name)
    if st is None:
        raise EvidenceError('{} is not a plain archive file'.format(name))
    receipt = normalized_receipt(read_private_json(receipt_path(directory, name)), name, st)
    if receipt is None:
        raise EvidenceError('no valid receipt for {}'.format(name))
    before = stat_signature(st)
    actual = sha256_file(path)
    after = archive_stat(directory, name)
    if after is None or stat_signature(after) != before:
        raise RaceError('{} changed while it was hashed'.format(name))
    if actual != native_digest(receipt['archive_sha256']):
        raise EvidenceError('{} digest does not match its receipt'.format(name))
    return before


def validate_all(directory, retained, candidates):
    if len(retained) != RETAIN_COUNT:
        raise EvidenceError(
            'need {} verified retained archives, found {}'.format(RETAIN_COUNT, len(retained)))
    evidence = {}
    for name in list(retained) + list(candidates):
        evidence[name] = validate_one(directory, name)
    return evidence


def apply_retention(directory, retained, candidates):
    if len(retained) != RETAIN_COUNT:
        raise EvidenceError(
            'need {} verified survivors, found {}'.format(RETAIN_COUNT, len(retained)))
    evidence = validate_all(directory, retained, candidates)
    offsite = read_offsite_archive(directory)
    try:
        offsite_st = (Path(directory) / offsite).lstat()
    except OSError as exc:
        raise EvidenceError(
            '{} names missing archive {}: {}'.format(OFFSITE_MARKER, offsite, exc)
        ) from exc
    if statmod.S_ISLNK(offsite_st.st_mode) or not statmod.S_ISREG(offsite_st.st_mode):
        raise EvidenceError(
            '{} names a non-regular archive {}'.format(OFFSITE_MARKER, offsite))
    offsite_signature = stat_signature(offsite_st)
    removed = 0
    for index, name in enumerate(candidates):
        if name in retained or name == offsite:
            raise EvidenceError('refusing to delete protected archive {}'.format(name))
        if read_offsite_archive(directory) != offsite:
            raise RaceError('{} changed during pruning'.format(OFFSITE_MARKER))
        for survivor in retained:
            current = archive_stat(directory, survivor)
            if current is None or stat_signature(current) != evidence[survivor]:
                raise RaceError('{} changed during pruning'.format(survivor))
        for other in candidates[index:]:
            current = archive_stat(directory, other)
            if current is None or stat_signature(current) != evidence[other]:
                raise RaceError('{} changed during pruning'.format(other))
        try:
            current = (Path(directory) / offsite).lstat()
        except OSError:
            raise RaceError('{} changed during pruning'.format(offsite))
        if (statmod.S_ISLNK(current.st_mode) or not statmod.S_ISREG(current.st_mode)
                or stat_signature(current) != offsite_signature):
            raise RaceError('{} changed during pruning'.format(offsite))
        path = Path(directory) / name
        try:
            st = path.lstat()
        except OSError:
            raise RaceError('{} disappeared before deletion'.format(name))
        if statmod.S_ISLNK(st.st_mode) or not statmod.S_ISREG(st.st_mode):
            raise RaceError('{} is no longer a plain file'.format(name))
        if st.st_nlink != 1 or stat_signature(st) != evidence[name]:
            raise RaceError('{} changed before deletion'.format(name))
        try:
            path.unlink()
        except OSError as exc:
            raise RaceError('cannot delete {}: {}'.format(name, exc)) from exc
        removed += 1
    return removed


# --------------------------------------------------------------------------- modes

def dry_run(directory):
    if not Path(directory).is_dir():
        print('PLAN: 0 deletion(s); 0 verified archive(s) retained')
        return EXIT_OK
    try:
        retained, candidates = plan_retention(directory)
    except RetentionError as exc:
        print('ERROR: {}'.format(exc), file=sys.stderr)
        return EXIT_EVIDENCE
    for name in candidates:
        print('would delete {}'.format(name))
    print('PLAN: {} deletion(s); {} verified archive(s) retained'.format(len(candidates), len(retained)))
    return EXIT_OK


def init_snapshot(directory, home):
    try:
        receipt = verified_receipt_from_backup(directory, home)
        store_receipt(directory, receipt)
    except RaceError as exc:
        print('ERROR: {}'.format(exc), file=sys.stderr)
        return EXIT_RACE
    except RetentionError as exc:
        print('ERROR: {}'.format(exc), file=sys.stderr)
        return EXIT_EVIDENCE
    print('recorded {}'.format(receipt['archive']))
    return EXIT_OK


def daily(directory, home):
    latest = newest_archive_size(directory)
    needed = max(MIN_FREE_BYTES, HEADROOM_COPIES * latest)
    try:
        free = shutil.disk_usage(directory).free
    except OSError as exc:
        print('ERROR: cannot read free space for {}: {}'.format(directory, exc), file=sys.stderr)
        return EXIT_NO_SPACE
    if free < needed:
        print('ERROR: {} has {:.1f} GiB free, need {:.1f} GiB'.format(
            directory, free / 1024 ** 3, needed / 1024 ** 3), file=sys.stderr)
        return EXIT_NO_SPACE

    previous_top = latest_archive(directory)

    rc = run_backup(directory)
    if rc != 0:
        print('ERROR: {} exited {}'.format(BACKUP_SCRIPT, rc), file=sys.stderr)
        return rc

    try:
        receipt = verified_receipt_from_backup(directory, home)
        store_receipt(directory, receipt)
    except RaceError as exc:
        print('ERROR: {}'.format(exc), file=sys.stderr)
        return EXIT_RACE
    except RetentionError as exc:
        print('ERROR: {}'.format(exc), file=sys.stderr)
        return EXIT_EVIDENCE

    if previous_top is not None and receipt['archive'] <= previous_top:
        print('no new archive ({}); retention skipped'.format(receipt['archive']))
        return EXIT_OK

    try:
        retained, candidates = plan_retention(directory)
    except RetentionError as exc:
        print('ERROR: {}'.format(exc), file=sys.stderr)
        return EXIT_EVIDENCE

    if not candidates:
        print('retention: kept {} verified archive(s), removed 0'.format(len(retained)))
        return EXIT_OK

    try:
        removed = apply_retention(directory, retained, candidates)
    except RaceError as exc:
        print('ERROR: raced change, pruning stopped: {}'.format(exc), file=sys.stderr)
        return EXIT_RACE
    except RetentionError as exc:
        print('ERROR: invalid evidence, nothing pruned: {}'.format(exc), file=sys.stderr)
        return EXIT_EVIDENCE

    print('retention: kept {} verified archive(s), removed {}'.format(len(retained), removed))
    return EXIT_OK


# --------------------------------------------------------------------------- cli

def acquire_lock(directory):
    """Exclusive non-blocking lock; None when another run holds it, 'unsupported' off POSIX."""
    try:
        import fcntl
    except ImportError:
        return 'unsupported'
    handle = open(Path(directory) / LOCK_NAME, 'a+')
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    except OSError:
        handle.close()
        raise
    return handle, fcntl


def parse_args(argv):
    opts = {'init': False, 'dry_run': False, 'dest': DEST, 'home': HOME, 'modes': []}
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == '--init':
            opts['init'] = True
        elif arg == '--dry-run':
            opts['dry_run'] = True
        elif arg in ('--dest', '--home'):
            index += 1
            if index >= len(argv):
                raise UsageError('{} needs a path'.format(arg))
            opts['dest' if arg == '--dest' else 'home'] = Path(argv[index])
        elif arg in ('cron', 'daily'):
            opts['modes'].append(arg)
        elif arg in ('-h', '--help'):
            raise HelpRequested
        else:
            raise UsageError('unexpected argument: {}'.format(arg))
        index += 1
    return opts


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        opts = parse_args(argv)
    except HelpRequested:
        sys.stdout.write(__doc__)
        return EXIT_OK
    except UsageError as exc:
        print('ERROR: {}'.format(exc), file=sys.stderr)
        return EXIT_USAGE

    directory = opts['dest']

    if opts['dry_run']:
        return dry_run(directory)

    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print('ERROR: cannot create {}: {}'.format(directory, exc), file=sys.stderr)
        return EXIT_EVIDENCE

    lock = acquire_lock(directory)
    if lock == 'unsupported':
        print('ERROR: flock is unavailable; retained_daily.py is Linux-only', file=sys.stderr)
        return EXIT_EVIDENCE
    if lock is None:
        print('ERROR: another retained run holds {}'.format(directory / LOCK_NAME), file=sys.stderr)
        return EXIT_LOCKED

    handle, fcntl = lock
    try:
        if opts['init']:
            return init_snapshot(directory, opts['home'])
        return daily(directory, opts['home'])
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


if __name__ == '__main__':
    sys.exit(main())
