"""Guard tests for the passive path.

Pins the two integration mistakes that made the cron path wrong and noisy:
model_route_receipts statuses ('succeeded', legacy 'success') decide readiness by the newest
terminal verdict per provider, and the watchdog never calls a model (chat answer) or an
unconfigured proxy bridge unless the operator opts in explicitly.
"""
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:  # scripts package on the server
    from scripts import model_health as mh
    from scripts import system_watchdog as wd
except ImportError:  # running from the scripts folder directly
    import model_health as mh
    import system_watchdog as wd


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_state_db(tmp, rows, table=True):
    path = Path(tmp) / ('state.db' if table else 'no-table.db')
    conn = sqlite3.connect(path)
    if table:
        conn.execute('CREATE TABLE model_route_receipts('
                     'actual_route TEXT, model TEXT, status TEXT, ended_at REAL, transcript TEXT)')
        conn.executemany('INSERT INTO model_route_receipts VALUES(?,?,?,?,?)', rows)
        conn.commit()
    conn.close()
    return path


class ReceiptVerdictTests(unittest.TestCase):
    def test_succeeded_and_legacy_success_are_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = make_state_db(tmp, [
                ('opencode-go', 'm', 'succeeded', 1000, 'x'),
                ('openrouter', 'm', 'success', 1000, 'x'),
            ])
            report = mh.passive_report('opencode-go', ['openrouter'], db, now=lambda: 1100)
        self.assertEqual(report['route_states'], {'opencode-go': 'ready', 'openrouter': 'ready'})
        self.assertEqual(mh.summarize(report, now=lambda: 1100)[0], 'all_ok')

    def test_failure_after_success_is_not_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = make_state_db(tmp, [
                ('opencode-go', 'm', 'succeeded', 1000, 'x'),
                ('opencode-go', 'm', 'failed', 1050, 'x'),
                ('openrouter', 'm', 'succeeded', 1000, 'x'),
            ])
            report = mh.passive_report('opencode-go', ['openrouter'], db, now=lambda: 1100)
        self.assertEqual(report['route_states'], {'opencode-go': 'failed', 'openrouter': 'ready'})
        self.assertNotEqual(mh.summarize(report, now=lambda: 1100)[0], 'all_ok')
        self.assertEqual(mh.summarize(report, now=lambda: 1100)[0], 'unknown')

    def test_newer_success_after_failure_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = make_state_db(tmp, [
                ('opencode-go', 'm', 'failed', 1000, 'x'),
                ('opencode-go', 'm', 'succeeded', 1050, 'x'),
            ])
            report = mh.passive_report('opencode-go', ['openrouter'], db, now=lambda: 1100)
        self.assertEqual(report['route_states']['opencode-go'], 'ready')

    def test_non_terminal_row_does_not_hide_the_last_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = make_state_db(tmp, [
                ('opencode-go', 'm', 'succeeded', 1000, 'x'),
                ('opencode-go', 'm', 'running', 1200, 'x'),
            ])
            report = mh.passive_report('opencode-go', [], db, now=lambda: 1300)
        self.assertEqual(report['route_states'], {'opencode-go': 'ready'})

    def test_stale_and_absent_receipts_are_not_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = make_state_db(tmp, [('opencode-go', 'm', 'succeeded', 1000, 'x')])
            stale = mh.passive_report('opencode-go', ['openrouter'], db, now=lambda: 100000)
            empty = make_state_db(tmp, [], table=False)
            absent = mh.passive_report('opencode-go', ['openrouter'], empty, now=lambda: 100000)
        # Old evidence is unknown (with its own detail); a route never exercised is unverified.
        self.assertEqual(stale['route_states'], {'opencode-go': 'unknown', 'openrouter': 'unverified'})
        self.assertEqual(stale['routes'][0]['detail'], 'makbuz eski')
        self.assertEqual(mh.summarize(stale, now=lambda: 100000)[0], 'unknown')
        self.assertEqual(absent['route_states'], {'opencode-go': 'unverified', 'openrouter': 'unverified'})
        self.assertEqual(mh.summarize(absent, now=lambda: 100000)[0], 'unknown')

    def test_fresh_failure_is_distinct_from_stale_and_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            def scenario(name, rows, moment):
                folder = Path(tmp) / name
                folder.mkdir()
                db = make_state_db(folder, rows)
                return mh.passive_report('opencode-go', ['openrouter'], db,
                                         now=lambda: moment), folder

            failed, folder = scenario('failed', [
                ('opencode-go', 'm', 'succeeded', 1000, 'x'),
                ('openrouter', 'm', 'failed', 1050, 'x'),
            ], 1100)
            stale, _ = scenario('stale', [
                ('opencode-go', 'm', 'succeeded', 100000, 'x'),
                ('openrouter', 'm', 'succeeded', 1000, 'x'),
            ], 100000)
            primary_failed, _ = scenario('primary', [
                ('opencode-go', 'm', 'failed', 1050, 'x'),
                ('openrouter', 'm', 'succeeded', 1000, 'x'),
            ], 1100)
            path = folder / 'failed.json'
            path.write_text(json.dumps(failed), encoding='utf-8')
            ok, sentence = mh.watchdog_probe(path, now=lambda: 1100)()
            primary_path = Path(tmp) / 'primary.json'
            primary_path.write_text(json.dumps(primary_failed), encoding='utf-8')
            primary_ok, primary_sentence = mh.watchdog_probe(primary_path, now=lambda: 1100)()
        # A fresh failed fallback is degraded and named as a real failure.
        view = mh.readiness(failed, now=lambda: 1100)
        self.assertEqual(view['state'], 'degraded')
        self.assertEqual(view['fallback_status'], 'unavailable')
        self.assertEqual(mh.summarize(failed, now=lambda: 1100)[0], 'degraded')
        self.assertEqual(mh.health_snapshot(failed, now=lambda: 1100)['fallback_status'], 'unavailable')
        self.assertFalse(ok)
        self.assertIn('hazir degil', sentence)
        # A stale fallback stays unknown: no fake 'unavailable', readiness is still called out.
        stale_view = mh.readiness(stale, now=lambda: 100000)
        self.assertEqual(stale_view['fallback_status'], 'unknown')
        self.assertEqual(stale_view['state'], 'degraded')
        self.assertIn('bilinmiyor', mh.summarize(stale, now=lambda: 100000)[1])
        self.assertEqual(mh.health_snapshot(stale, now=lambda: 100000)['fallback_status'], 'unknown')
        # A fresh failed primary is never healthy, and the watchdog says so.
        primary_view = mh.readiness(primary_failed, now=lambda: 1100)
        self.assertNotEqual(primary_view['state'], 'all_ok')
        self.assertEqual(primary_view['primary_status'], 'unavailable')
        self.assertEqual(mh.health_snapshot(primary_failed, now=lambda: 1100)['preferred_status'],
                         'unavailable')
        self.assertFalse(primary_ok)
        self.assertIn('basarisiz', primary_sentence)


class PassiveTrafficTests(unittest.TestCase):
    def test_passive_report_never_probes_or_reads_env_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = make_state_db(tmp, [('opencode-go', 'm', 'succeeded', 1000, 'x')])
            with mock.patch.object(mh, 'probe', side_effect=AssertionError('model call')), \
                    mock.patch.object(wd, 'load_env_file', side_effect=AssertionError('env read')):
                report = mh.passive_report('opencode-go', [], db, now=lambda: 1100)
        self.assertEqual(report['mode'], 'passive')

    def test_passive_main_never_probes_or_reads_env_files(self):
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest('PyYAML unavailable')
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'config.yaml'
            config.write_text('model:\n  provider: opencode-go\n  fallbacks:\n    - openrouter\n',
                              encoding='utf-8')
            db = make_state_db(tmp, [('opencode-go', 'm', 'succeeded', 1000, 'x')])
            out = Path(tmp) / 'out.json'
            with mock.patch.object(mh, 'probe', side_effect=AssertionError('model call')), \
                    mock.patch.object(wd, 'load_env_file', side_effect=AssertionError('env read')):
                code = mh.main(['--passive', '--config', str(config), '--state-db', str(db),
                                '--out', str(out)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.read_text(encoding='utf-8'))['mode'], 'passive')


class WatchdogDefaultCheckTests(unittest.TestCase):
    def test_default_checks_build_no_chat_or_proxy_probe(self):
        flags = {'JEFF_ENABLE_CHAT_PROBE': '', 'JEFF_ENABLE_PROXY_PROBE': '',
                 'WATCHDOG_LEGACY_NODE_CHECKS': ''}
        with mock.patch.dict(os.environ, flags, clear=False), \
                mock.patch.object(wd, 'chat_answers',
                                  side_effect=AssertionError('model call at build time')):
            checks = wd.default_checks()
        keys = [check.key for check in checks]
        self.assertNotIn('chat:answers', keys)
        self.assertNotIn('http:proxy', keys)
        self.assertIn('http:chat', keys)      # reachability only: no synthetic answer
        self.assertIn('model', keys)          # reads the written report, never probes

    def test_explicit_flags_add_the_optional_probes(self):
        flags = {'JEFF_ENABLE_CHAT_PROBE': '1', 'JEFF_ENABLE_PROXY_PROBE': '1'}
        with mock.patch.dict(os.environ, flags, clear=False):
            keys = [check.key for check in wd.default_checks()]
        self.assertIn('chat:answers', keys)
        self.assertIn('http:proxy', keys)

    def test_flags_can_be_overridden_by_caller(self):
        with mock.patch.dict(os.environ, {'JEFF_ENABLE_CHAT_PROBE': '1',
                                          'JEFF_ENABLE_PROXY_PROBE': '1'}, clear=False):
            checks = wd.default_checks(chat_probe=False, proxy_probe=False)
        keys = [check.key for check in checks]
        self.assertNotIn('chat:answers', keys)
        self.assertNotIn('http:proxy', keys)

    def test_chat_probe_is_constructed_but_not_run_at_build_time(self):
        fake = mock.Mock(return_value=lambda: (True, 'ok'))
        with mock.patch.dict(os.environ, {'JEFF_ENABLE_CHAT_PROBE': '1'}, clear=False), \
                mock.patch.object(wd, 'chat_answers', fake):
            wd.default_checks()
        fake.assert_called_once_with()

    def test_chat_answers_api_is_retained_for_mocked_tests(self):
        calls = []

        def opener(req, timeout=0):
            calls.append(req.full_url)
            return FakeResponse(json.dumps({'status': 'ok', 'reply': 'Merhaba!'}).encode())

        with tempfile.TemporaryDirectory() as tmp:
            probe = wd.chat_answers(memo=str(Path(tmp) / 'probe.json'), now=lambda: 1000.0,
                                    opener=opener)
            self.assertTrue(probe()[0])
        self.assertEqual(len(calls), 1)

    def test_model_check_reads_the_report_it_does_not_call_a_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = str(Path(tmp) / 'absent.json')
            with mock.patch.object(mh, 'probe', side_effect=AssertionError('model call')):
                check = next(c for c in wd.default_checks(model_report=report, chat_probe=False,
                                                          proxy_probe=False) if c.key == 'model')
                ok, _ = check.run()
        self.assertFalse(ok)                  # no report: unknown, not healthy


if __name__ == '__main__':
    unittest.main()
