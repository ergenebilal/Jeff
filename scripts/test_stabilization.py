"""Offline stabilization tests for the health scripts.

No network, no model calls, no live server state. These tests pin the behaviour
that keeps cron quiet and honest: retired Pablo checks are opt-in, reports never
build monitors just for labels, a malformed node snapshot cannot erase real
bridge approvals, and model health separates primary and fallback readiness.
"""
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

try:  # scripts package on the server
    from scripts import approval_inventory as ai
    from scripts import model_health as mh
    from scripts import morning_report as mr
    from scripts import system_watchdog as wd
except ImportError:  # running from the scripts folder directly
    import approval_inventory as ai
    import model_health as mh
    import morning_report as mr
    import system_watchdog as wd


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def ok_opener(req, timeout):
    return FakeResponse(json.dumps({'choices': [{'message': {'content': 'ok'}}]}).encode())


class WatchdogStabilizationTests(unittest.TestCase):
    def test_core_checks_build_without_retired_pablo_modules(self):
        with mock.patch.dict(os.environ, {'WATCHDOG_LEGACY_NODE_CHECKS': ''}, clear=False):
            keys = [check.key for check in wd.default_checks()]
        self.assertIn('http:site', keys)
        self.assertIn('offsite', keys)
        self.assertNotIn('http:pablo', keys)
        self.assertNotIn('source:pablo', keys)
        self.assertNotIn('recovery:pablo', keys)

    def test_legacy_node_checks_require_opt_in_and_available_modules(self):
        real_import = __import__('importlib').import_module

        def import_without_pablo(name, package=None):
            if name.startswith('scripts.pablo') or name.startswith('pablo_'):
                raise ImportError(name)
            return real_import(name, package)

        with mock.patch.dict(os.environ, {'WATCHDOG_LEGACY_NODE_CHECKS': '0'}, clear=False):
            keys = [check.key for check in wd.default_checks()]
        self.assertNotIn('http:pablo', keys)
        with mock.patch.dict(os.environ, {'WATCHDOG_LEGACY_NODE_CHECKS': '1'}, clear=False), \
                mock.patch('importlib.import_module', side_effect=import_without_pablo):
            keys = [check.key for check in wd.default_checks()]
        self.assertIn('http:pablo', keys)
        self.assertNotIn('source:pablo', keys)      # module gone -> no broken probe
        self.assertNotIn('recovery:pablo', keys)

    def test_one_broken_probe_does_not_silence_the_others(self):
        def boom():
            raise RuntimeError('probe exploded')
        checks = [wd.Check('bad', 'B', 'impact', boom),
                  wd.Check('good', 'G', 'impact', lambda: (False, 'down'))]
        state, events = wd.evaluate(checks, {}, 1000)
        self.assertFalse(state['bad']['ok'])
        self.assertFalse(state['good']['ok'])
        self.assertEqual(len(events), 2)

    def test_labels_are_static(self):
        self.assertEqual(wd.CHECK_LABELS['disk'], 'Disk alani')
        self.assertEqual(wd.CHECK_LABELS['unit:nginx'], 'Web sunucusu')


class MorningReportStabilizationTests(unittest.TestCase):
    def test_health_labels_do_not_construct_monitors(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'watchdog.json'
            state.write_text(json.dumps({'disk': {'ok': False, 'detail': '%99 dolu'},
                                         'model': {'ok': True}}), encoding='utf-8')
            with mock.patch.object(wd, 'default_checks', side_effect=AssertionError('must not build monitors')):
                health = mr.collect_health(state, state.stat().st_mtime + 60)
        self.assertEqual(health['total'], 2)
        self.assertEqual(health['bad'], [(wd.CHECK_LABELS['disk'], '%99 dolu')])

    def test_corrupt_health_state_is_unavailable_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'watchdog.json'
            state.write_text('{broken', encoding='utf-8')
            self.assertIsNone(mr.collect_health(state, 0))

    def test_non_dict_health_entry_is_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'watchdog.json'
            state.write_text(json.dumps({'disk': 'weird'}), encoding='utf-8')
            health = mr.collect_health(state, state.stat().st_mtime + 1)
        self.assertEqual(health['bad'], [(wd.CHECK_LABELS['disk'], 'durum kaydi gecersiz')])


class ApprovalInventoryStabilizationTests(unittest.TestCase):
    NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def _bridge(self, tmp, snapshot, task_records=True):
        path = Path(tmp) / 'bridge.db'
        conn = sqlite3.connect(path)
        if task_records:
            conn.execute('CREATE TABLE task_records(task_id TEXT, approval_id TEXT, '
                         'status TEXT, updated_at TEXT)')
            conn.execute("INSERT INTO task_records VALUES('t1','a1','waiting_approval','2000-01-01T00:00:00+00:00')")
            conn.execute("INSERT INTO task_records VALUES('t2','a2','waiting_approval','2000-01-01T00:00:00+00:00')")
            conn.execute("INSERT INTO task_records VALUES('t3','a3','failed','2000-01-01T00:00:00+00:00')")
        conn.execute('CREATE TABLE alfred_heartbeat(id TEXT)')
        conn.execute('CREATE TABLE node_approval_snapshots(node_id TEXT, observed_at REAL, payload TEXT)')
        conn.execute('INSERT INTO node_approval_snapshots VALUES(?,?,?)',
                     ('pablo', self.NOW.timestamp(), snapshot))
        conn.commit()
        conn.close()
        return path

    def test_malformed_node_snapshot_keeps_real_bridge_approvals(self):
        with tempfile.TemporaryDirectory() as tmp:
            totals = ai.collect(self._bridge(tmp, '{not json'), now=self.NOW)
        self.assertEqual(totals['waiting'], 2)
        self.assertEqual(totals['stuck'], 1)
        self.assertIn('Pablo ve pazarlama onayları', totals['unavailable'])

    def test_valid_snapshot_is_added_to_the_bridge_ledger(self):
        snapshot = json.dumps({
            'journal_complete': True, 'marketing_complete': True,
            'journal_waiting': 1, 'journal_expired': 1, 'marketing_waiting': 2,
            'marketing_old': 1, 'journal_legacy_expired': 0, 'marketing_legacy_expired': 0,
            'notification_delivery_unknown': 0,
        })
        with tempfile.TemporaryDirectory() as tmp:
            totals = ai.collect(self._bridge(tmp, snapshot), now=self.NOW)
        self.assertEqual(totals['waiting'], 5)       # 2 native + 1 journal + 2 marketing
        self.assertEqual(totals['expired'], 1)
        self.assertEqual(totals['old'], 3)           # 2 native + 1 marketing
        self.assertEqual(totals['sources']['tasks'], 2)

    def test_missing_ledger_is_named_not_zeroed_silently(self):
        with tempfile.TemporaryDirectory() as tmp:
            totals = ai.collect(self._bridge(tmp, '{}', task_records=False), now=self.NOW)
        self.assertIn('Görev defteri', totals['unavailable'])
        self.assertEqual(totals['waiting'], 0)


class ModelConfigStabilizationTests(unittest.TestCase):
    def test_routes_come_from_yaml_primary_and_fallbacks(self):
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest('PyYAML unavailable')
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'config.yaml'
            config.write_text('model:\n  provider: opencode-go\n  fallbacks:\n    - openrouter\n',
                              encoding='utf-8')
            self.assertEqual(mh.config_routes(config), ('opencode-go', ['openrouter']))
            config.write_text('model:\n  provider: antigravity\n  fallback: opencode-go\n',
                              encoding='utf-8')
            self.assertEqual(mh.config_routes(config), ('proxy', ['opencode-go']))

    def test_missing_config_uses_documented_default_without_antigravity(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(mh.config_routes(Path(tmp) / 'missing.yaml'),
                             ('opencode-go', ['openrouter']))

    def test_route_inventory_only_contains_selected_providers(self):
        env = {'OPENCODE_GO_API_KEY': 'k', 'OPENROUTER_API_KEY': 'k'}
        names = [row[0] for row in mh.routes(env, ['opencode-go', 'openrouter'])]
        self.assertEqual(names, ['opencode-go', 'openrouter'])
        self.assertNotIn('proxy', names)
        self.assertNotIn('gemini', names)

    def test_active_run_never_probes_unconfigured_antigravity(self):
        seen = []

        def opener(req, timeout):
            seen.append(req.full_url)
            return ok_opener(req, timeout)

        report = mh.run({'OPENCODE_GO_API_KEY': 'k', 'OPENROUTER_API_KEY': 'k'}, opener=opener,
                        main='opencode-go', providers=['opencode-go', 'openrouter'])
        self.assertTrue(all(row['ok'] for row in report['routes']))
        self.assertFalse(any('127.0.0.1:8999' in url for url in seen))


class ModelReadinessStabilizationTests(unittest.TestCase):
    def _active(self, routes, fallbacks=None, checked_at=1000):
        return {'checked_at': checked_at, 'mode': 'active', 'main': 'opencode-go',
                'fallbacks': [] if fallbacks is None else fallbacks, 'routes': routes}

    def test_healthy_primary_without_backup_is_not_all_ok(self):
        report = self._active([{'route': 'opencode-go', 'ok': True, 'ms': 1, 'detail': ''}])
        state, sentence = mh.summarize(report, now=lambda: 1000)
        self.assertEqual(state, 'no_fallback')
        self.assertIn('YEDEK YOL YOK', sentence)

    def test_all_ok_requires_a_ready_fallback(self):
        report = self._active([
            {'route': 'opencode-go', 'ok': True, 'ms': 1, 'detail': ''},
            {'route': 'openrouter', 'ok': True, 'ms': 1, 'detail': ''},
        ], fallbacks=['openrouter'])
        state, sentence = mh.summarize(report, now=lambda: 1000)
        self.assertEqual(state, 'all_ok')
        self.assertIn('openrouter', sentence)

    def test_primary_down_with_ready_fallback_is_spare_tire(self):
        report = self._active([
            {'route': 'opencode-go', 'ok': False, 'ms': 1, 'detail': 'HTTP 503'},
            {'route': 'openrouter', 'ok': True, 'ms': 1, 'detail': ''},
        ], fallbacks=['openrouter'])
        state, sentence = mh.summarize(report, now=lambda: 1000)
        self.assertEqual(state, 'spare_tire')
        self.assertIn('yedek yolla', sentence)

    def test_stale_or_unreadable_is_unknown(self):
        report = self._active([{'route': 'opencode-go', 'ok': True, 'ms': 1, 'detail': ''}])
        self.assertEqual(mh.readiness(report, now=lambda: 1000 + 3 * 3600)['state'], 'unknown')
        self.assertEqual(mh.readiness({}, now=lambda: 1000)['state'], 'unknown')

    def test_watchdog_rejects_healthy_primary_without_backup(self):
        report = self._active([{'route': 'opencode-go', 'ok': True, 'ms': 1, 'detail': ''}])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'model_health.json'
            path.write_text(json.dumps(report), encoding='utf-8')
            ok, _ = mh.watchdog_probe(path, now=lambda: 1000)()
        self.assertFalse(ok)


class PassiveModelHealthTests(unittest.TestCase):
    def _state_db(self, tmp, rows):
        path = Path(tmp) / 'state.db'
        conn = sqlite3.connect(path)
        conn.execute('CREATE TABLE model_route_receipts('
                     'actual_route TEXT, model TEXT, status TEXT, ended_at REAL, transcript TEXT)')
        conn.executemany('INSERT INTO model_route_receipts VALUES(?,?,?,?,?)', rows)
        conn.commit()
        conn.close()
        return path

    def test_passive_uses_recent_receipts_without_transcript_or_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._state_db(tmp, [
                ('opencode-go', 'm', 'succeeded', 1000, 'SECRET-TRANSCRIPT'),
                ('openrouter/auto', 'm', 'succeeded', 1000, 'SECRET-TRANSCRIPT'),
                ('opencode-go', 'm', 'running', 1050, 'SECRET-TRANSCRIPT'),
            ])
            with mock.patch.object(mh, 'probe', side_effect=AssertionError('no model calls')):
                report = mh.passive_report('opencode-go', ['openrouter'], db,
                                           now=lambda: 1100, window_hours=6)
        self.assertEqual(report['route_states'], {'opencode-go': 'ready', 'openrouter': 'ready'})
        self.assertEqual(mh.summarize(report, now=lambda: 1100)[0], 'all_ok')
        self.assertNotIn('SECRET-TRANSCRIPT', json.dumps(report))

    def test_legacy_success_status_is_still_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._state_db(tmp, [('opencode-go', 'm', 'success', 1000, 'x')])
            report = mh.passive_report('opencode-go', [], db, now=lambda: 1100)
        self.assertEqual(report['route_states'], {'opencode-go': 'ready'})

    def test_failure_after_success_is_not_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._state_db(tmp, [
                ('opencode-go', 'm', 'succeeded', 1000, 'x'),
                ('opencode-go', 'm', 'failed', 1050, 'x'),
                ('openrouter', 'm', 'succeeded', 1000, 'x'),
            ])
            report = mh.passive_report('opencode-go', ['openrouter'], db, now=lambda: 1100)
        self.assertEqual(report['route_states'], {'opencode-go': 'failed', 'openrouter': 'ready'})
        self.assertEqual(mh.summarize(report, now=lambda: 1100)[0], 'unknown')

    def test_success_after_failure_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._state_db(tmp, [
                ('opencode-go', 'm', 'failed', 1000, 'x'),
                ('opencode-go', 'm', 'succeeded', 1050, 'x'),
            ])
            report = mh.passive_report('opencode-go', [], db, now=lambda: 1100)
        self.assertEqual(report['route_states'], {'opencode-go': 'ready'})

    def test_passive_primary_only_is_not_all_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._state_db(tmp, [('opencode-go', 'm', 'succeeded', 1000, 'x')])
            report = mh.passive_report('opencode-go', [], db, now=lambda: 1100)
        self.assertEqual(report['route_states'], {'opencode-go': 'ready'})
        self.assertEqual(mh.summarize(report, now=lambda: 1100)[0], 'no_fallback')

    def test_passive_stale_receipt_and_missing_table_are_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._state_db(tmp, [('opencode-go', 'm', 'succeeded', 1000, 'x')])
            report = mh.passive_report('opencode-go', ['openrouter'], db,
                                       now=lambda: 100000, window_hours=6)
            self.assertEqual(report['route_states']['opencode-go'], 'unknown')
            self.assertEqual(report['routes'][0]['detail'], 'makbuz eski')
            self.assertEqual(mh.summarize(report, now=lambda: 100000)[0], 'unknown')
            missing = Path(tmp) / 'absent.db'
            self.assertFalse(mh.read_route_receipts(missing, now=lambda: 1000)['available'])

    def test_passive_main_never_calls_a_model(self):
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest('PyYAML unavailable')
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'config.yaml'
            config.write_text('model:\n  provider: opencode-go\n  fallbacks:\n    - openrouter\n',
                              encoding='utf-8')
            db = self._state_db(tmp, [
                ('opencode-go', 'm', 'succeeded', time.time(), 'SECRET-TRANSCRIPT'),
                ('openrouter', 'm', 'succeeded', time.time(), 'SECRET-TRANSCRIPT'),
            ])
            out = Path(tmp) / 'out.json'
            with mock.patch.object(mh, 'probe', side_effect=AssertionError('no model calls')):
                code = mh.main(['--passive', '--config', str(config), '--state-db', str(db),
                                '--out', str(out)])
            self.assertEqual(code, 0)
            data = json.loads(out.read_text(encoding='utf-8'))
            self.assertEqual(data['mode'], 'passive')
            self.assertNotIn('SECRET-TRANSCRIPT', out.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
