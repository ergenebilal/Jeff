"""Read-only approval totals shared by Bridge and operational reports.

The Windows node publishes counts in its authenticated heartbeat. Missing or
stale sources are named explicitly; they must not be interpreted as zero.
Sources are isolated: a malformed or retired node snapshot must never erase the
real bridge approvals or the panel approvals.
"""
import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path


def read_only(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _merge_node_snapshot(db, tables, totals, now_ts):
    """Apply the authenticated node snapshot. Returns legacy-expired additions.

    A bad snapshot is reported as unavailable and leaves existing totals intact;
    the bridge's own ledger stays authoritative.
    """
    row = (db.execute('SELECT observed_at,payload FROM node_approval_snapshots WHERE node_id=?', ('pablo',)).fetchone()
           if 'node_approval_snapshots' in tables else None)
    if (row is None or type(row[0]) not in (int, float) or not math.isfinite(row[0]) or
            not 0 <= now_ts - row[0] <= 180):
        totals['unavailable'].append('Pablo ve pazarlama onayları')
        return 0
    try:
        snapshot = json.loads(row[1])
        if not isinstance(snapshot, dict):
            raise ValueError('invalid snapshot')
        for flag in ('journal_complete', 'marketing_complete'):
            if type(snapshot.get(flag, False)) is not bool:
                raise ValueError('invalid source coverage')
        for counter in ('journal_waiting', 'journal_expired', 'marketing_waiting', 'marketing_old',
                        'journal_legacy_expired', 'marketing_legacy_expired',
                        'notification_delivery_unknown'):
            value = snapshot.get(counter, 0)
            if type(value) is not int or value < 0:
                raise ValueError('invalid source count')
    except (ValueError, TypeError, KeyError):
        totals['unavailable'].append('Pablo ve pazarlama onayları')
        return 0

    legacy_expired = (int(snapshot.get('journal_legacy_expired', 0))
                      + int(snapshot.get('marketing_legacy_expired', 0)))
    if snapshot.get('notification_delivery_unknown', 0):
        totals['unavailable'].append('Pablo karar bildirimi: teslim doğrulanamadı')
    for name, label, prefix in (('journal', 'Pablo onayları', 'journal'),
                                ('marketing', 'Pazarlama onayları', 'marketing')):
        if not snapshot.get(prefix + '_complete'):
            totals['unavailable'].append(label)
            continue
        count = int(snapshot.get(prefix + '_waiting', 0))
        totals['waiting'] += count
        totals['sources'][name] = count
    if snapshot.get('journal_complete'):
        totals['expired'] += int(snapshot.get('journal_expired', 0))
    if snapshot.get('marketing_complete'):
        totals['old'] += int(snapshot.get('marketing_old', 0))
    return legacy_expired


def collect(bridge_db, now=None, stale_hours=48, panel_db=None):
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=stale_hours)).isoformat()
    now_ts = now.timestamp()
    totals = {'waiting': 0, 'old': 0, 'stuck': 0, 'expired': 0, 'unavailable': [], 'sources': {}}
    legacy_expired = 0
    try:
        db = read_only(bridge_db)
    except sqlite3.Error:
        return None
    try:
        tables = _tables(db)
        if 'task_records' not in tables:
            totals['unavailable'].append('Görev defteri')
        else:
            try:
                waiting = db.execute("SELECT count(*) FROM task_records WHERE status='waiting_approval'").fetchone()[0]
                old = db.execute("SELECT count(*) FROM task_records WHERE status='waiting_approval' "
                                 "AND updated_at<?", (cutoff,)).fetchone()[0]
                stuck = db.execute("SELECT count(*) FROM task_records WHERE status IN "
                                   "('failed','escalated','reconciling')").fetchone()[0]
                expired = 0
                if 'task_approvals' in tables:
                    expired = db.execute(
                        "SELECT count(*) FROM task_approvals a JOIN task_records t ON t.task_id=a.task_id "
                        "WHERE t.approval_id=a.approval_id AND t.status='waiting_approval' "
                        "AND a.expires_at<=? AND a.status IN ('pending','expired')", (now_ts,)).fetchone()[0]
                totals['waiting'] += waiting
                totals['old'] += old
                totals['stuck'] = stuck
                totals['sources']['tasks'] = waiting
                totals['expired'] += expired
            except sqlite3.Error:
                totals['unavailable'].append('Görev defteri')
        if 'alfred_heartbeat' in tables:
            # The node may be asleep or retired; its absence must not remove native counts.
            try:
                legacy_expired += _merge_node_snapshot(db, tables, totals, now_ts)
            except sqlite3.Error:
                totals['unavailable'].append('Pablo ve pazarlama onayları')
    except sqlite3.Error:
        return None
    finally:
        db.close()

    if panel_db is not None:
        panel = None
        try:
            panel = read_only(panel_db)
            count = panel.execute("SELECT count(*) FROM approvals WHERE status='Bekliyor'").fetchone()[0]
            old = panel.execute("SELECT count(*) FROM approvals WHERE status='Bekliyor' AND created_at<?",
                                (now_ts - stale_hours * 3600,)).fetchone()[0]
            expired = 0
            if 'canonical_approval_links' in _tables(panel):
                expired = panel.execute("SELECT count(*) FROM canonical_approval_links "
                                        "WHERE canonical_id IS NULL AND reason='expired'").fetchone()[0]
            totals['sources']['panel'] = count
            totals['waiting'] += count
            totals['old'] += old
            legacy_expired += expired
        except sqlite3.Error:
            totals['unavailable'].append('Panel onayları')
        finally:
            if panel is not None:
                panel.close()

    # Once the canonical ledger exists, source projections are coverage checks,
    # never additional decisions. One approval linked twice is counted once.
    if 'approval_records' in tables:
        canonical = None
        try:
            canonical = read_only(bridge_db)
            active = "status IN ('pending','approved') AND expires_at>?"
            active_r = "r.status IN ('pending','approved') AND r.expires_at>?"
            waiting = canonical.execute('SELECT count(*) FROM approval_records WHERE ' + active,
                                        (now_ts,)).fetchone()[0]
            old = canonical.execute('SELECT count(*) FROM approval_records WHERE ' + active
                                    + ' AND created_at<?', (now_ts, now_ts - stale_hours * 3600)).fetchone()[0]
            expired = canonical.execute(
                "SELECT count(*) FROM approval_records WHERE status='expired' "
                "OR (status IN ('pending','approved') AND expires_at<=?)", (now_ts,)).fetchone()[0]
            sources = {}
            for source, group in (('native', 'tasks'), ('journal', 'journal'),
                                  ('marketing_campaign', 'marketing'), ('marketing_idea', 'marketing'),
                                  ('panel', 'panel')):
                count = canonical.execute(
                    'SELECT count(DISTINCT r.approval_id) FROM approval_records r '
                    'JOIN approval_source_links l USING(approval_id) WHERE l.source=? AND '
                    + active_r, (source, now_ts)).fetchone()[0]
                sources[group] = sources.get(group, 0) + count
            legacy_sources = dict(totals['sources'])
            totals['waiting'] = waiting
            totals['old'] = old
            totals['expired'] = legacy_expired + expired
            totals['sources'] = sources
            for source, count in legacy_sources.items():
                if count > sources.get(source, 0):
                    totals['unavailable'].append(source + ': eski kayıtların mutabakatı gerekiyor')
            totals['canonical'] = True
        except sqlite3.Error:
            # Keep the legacy totals we already have instead of reporting zero work.
            totals['unavailable'].append('Kanonik onay defteri okunamadı')
        finally:
            if canonical is not None:
                canonical.close()
    return totals
