"""Regression tests for production route config parsing and passive receipt verdicts."""
import gc
import sqlite3
import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import model_health as mh

PRODUCTION_YAML = """
model:
  default: deepseek-v4.1-flash
  provider: opencode-go
fallback_providers:
  - provider: openrouter
    model: meta/muse-ember-1.1:free
"""

LEGACY_YAML = """
model:
  provider: opencode-go
  fallbacks:
    - openrouter
"""


def _config(tmp_path, text, name='config.yaml'):
    path = tmp_path / name
    path.write_text(text, encoding='utf-8')
    return str(path)


def _receipts_db(tmp_path, rows):
    path = tmp_path / 'state.db'
    connection = sqlite3.connect(str(path))
    try:
        connection.execute('CREATE TABLE model_route_receipts '
                           '(actual_route TEXT, status TEXT, ended_at REAL)')
        connection.executemany('INSERT INTO model_route_receipts VALUES (?, ?, ?)', rows)
        connection.commit()
    finally:
        connection.close()
    return str(path)


def test_production_top_level_fallback_providers(tmp_path):
    path = _config(tmp_path, PRODUCTION_YAML)
    assert mh.config_routes(path) == ('opencode-go', ['openrouter'])
    assert mh.main_route_from_config(path) == 'opencode-go'


def test_legacy_model_level_fallbacks_still_work(tmp_path):
    path = _config(tmp_path, LEGACY_YAML)
    assert mh.config_routes(path) == ('opencode-go', ['openrouter'])


def test_top_level_fallback_mapping_and_dedupe(tmp_path):
    text = """
model:
  provider: opencode-go
fallback_providers:
  - provider: opencode-go
  - provider: openrouter
  - provider: openrouter
    model: meta/muse-ember-1.1:free
  - provider: unknown-vendor
"""
    assert mh.config_routes(_config(tmp_path, text)) == ('opencode-go', ['openrouter'])


def test_missing_config_uses_product_default(tmp_path):
    assert mh.config_routes(str(tmp_path / 'absent.yaml')) == (
        mh.DEFAULT_PRIMARY, list(mh.DEFAULT_FALLBACKS))


def test_invalid_config_is_unknown(tmp_path):
    assert mh.config_routes(_config(tmp_path, 'model: [unclosed')) == ('unknown', [])


def test_main_route_from_config_closes_its_file(tmp_path):
    path = _config(tmp_path, PRODUCTION_YAML)
    with warnings.catch_warnings():
        warnings.simplefilter('error', ResourceWarning)
        assert mh.main_route_from_config(path) == 'opencode-go'
    gc.collect()


def test_stale_failure_and_success_report_unknown(tmp_path):
    now = 10_000_000
    db = _receipts_db(tmp_path, [
        ('opencode-go', 'succeeded', now - 8 * 3600),
        ('opencode-go', 'failed', now - 7 * 3600),
    ])
    report = mh.passive_report('opencode-go', ['openrouter'], db,
                               now=lambda: now, window_hours=6)
    assert report['route_states']['opencode-go'] == 'unknown'
    assert report['routes'][0]['detail'] == 'makbuz eski'
    assert mh.readiness(report, now=lambda: now)['state'] == 'unknown'


def test_stale_success_alone_reports_unknown(tmp_path):
    now = 10_000_000
    db = _receipts_db(tmp_path, [('opencode-go', 'succeeded', now - 9 * 3600)])
    report = mh.passive_report('opencode-go', ['openrouter'], db,
                               now=lambda: now, window_hours=6)
    assert report['route_states']['opencode-go'] == 'unknown'


def test_recent_failure_wins_over_older_success(tmp_path):
    now = 10_000_000
    db = _receipts_db(tmp_path, [
        ('opencode-go', 'succeeded', now - 2 * 3600),
        ('opencode-go', 'failed', now - 3600),
    ])
    report = mh.passive_report('opencode-go', ['openrouter'], db,
                               now=lambda: now, window_hours=6)
    assert report['route_states']['opencode-go'] == 'failed'
    assert report['routes'][0]['detail'] == 'son makbuz basarisiz'


def test_configured_but_unverified_is_distinct_from_not_configured(tmp_path):
    now = 10_000_000
    db = _receipts_db(tmp_path, [])
    report = mh.passive_report('opencode-go', ['openrouter'], db,
                               now=lambda: now, window_hours=6)
    assert report['route_states'] == {'opencode-go': 'unverified',
                                      'openrouter': 'unverified'}
    assert 'gemini' not in report['route_states']
    view = mh.readiness(report, now=lambda: now)
    assert view['fallback_status'] == 'unverified'


def test_fresh_successes_are_all_ok(tmp_path):
    now = 10_000_000
    db = _receipts_db(tmp_path, [
        ('opencode-go', 'succeeded', now - 60),
        ('openrouter', 'succeeded', now - 120),
    ])
    report = mh.passive_report('opencode-go', ['openrouter'], db,
                               now=lambda: now, window_hours=6)
    assert report['mode'] == 'passive'
    assert mh.readiness(report, now=lambda: now)['state'] == 'all_ok'
