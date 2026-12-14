"""Does Jeff still have a working brain, and does he have a real spare?

Two modes:

  default   probe the routes that the active configuration actually selects with one tiny
            completion. A bridge that answers /v1/models can still have no working account
            behind it, so the probe is a real answer. Keys come from env files and are never
            printed or logged.
  --passive cron-safe. Never calls a model. Reads only the newest terminal receipt per provider
            from the read-only state database (actual_route, status, ended_at) and reports
            readiness; a failure after a success does not count as healthy.

Routes are derived from Jeff's config (model.provider plus the top-level fallback_providers
list), not from every key that happens to exist in the environment. Antigravity is only probed
when it is the main route or a configured fallback.

    python scripts/model_health.py --config /home/hermes/.hermes/config.yaml \
        --out /home/hermes/logs/model_health.json              # explicit probe
    python scripts/model_health.py --passive --state-db /home/hermes/.hermes/state.db \
        --out /home/hermes/logs/model_health.json              # cron, no model calls

The JSON file is read by the watchdog: a healthy primary without a ready fallback is not
"all_ok"; stale or unreadable evidence is "unknown" rather than a guess.
"""
import argparse
import json
import math
import os
import sqlite3
import sys
import time
import uuid
import urllib.error
import urllib.request
from pathlib import Path

try:  # imported as a package (tests) or run from the scripts folder (server)
    from scripts import system_watchdog as wd
except ImportError:  # pragma: no cover
    import system_watchdog as wd

PROMPT = 'Reply with the single word: ok'
# Thinking models spend tokens on reasoning before the visible answer; 8 tokens would look like an empty reply.
MAX_TOKENS = 4000
USER_AGENT = 'hermes-agent/0.21.5 CyberGene-model-health/1.0'
DEFAULT_CONFIG = '/home/hermes/.hermes/config.yaml'
DEFAULT_STATE_DB = '/home/hermes/.hermes/state.db'
MAX_REPORT_AGE = 30 * 60
RECEIPT_WINDOW_HOURS = 6
# Receipts are written as 'succeeded'; 'success' is the legacy spelling still present in older rows.
# Only the newest terminal verdict per route decides readiness: a failure after a success must not
# keep reporting that route healthy, and an unknown status is not a verdict.
SUCCESS_STATUSES = ('succeeded', 'success')
FAILURE_STATUSES = ('failed', 'error', 'failure', 'timeout', 'cancelled', 'canceled')
TERMINAL_STATUSES = SUCCESS_STATUSES + FAILURE_STATUSES

PROVIDER_TO_ROUTE = {
    'antigravity': 'proxy',
    'opencode-go': 'opencode-go',
    'gemini': 'gemini',
    'openrouter': 'openrouter',
}

ROUTE_SPECS = {
    'proxy': {'url': 'http://127.0.0.1:8999/v1/chat/completions',
              'key_env': 'ANTIGRAVITY_API_KEY', 'model': 'gemini-3.8-flash-high',
              'model_env': 'MODEL_PROXY', 'session': False},
    'opencode-go': {'url': 'https://opencode.ai/zen/go/v1/chat/completions',
                    'key_env': 'OPENCODE_GO_API_KEY', 'model': 'deepseek-v4.1-flash',
                    'model_env': 'MODEL_OPENCODE', 'session': True},
    'openrouter': {'url': 'https://openrouter.ai/api/v1/chat/completions',
                   'key_env': 'OPENROUTER_API_KEY', 'model': 'openrouter/auto',
                   'model_env': 'MODEL_OPENROUTER', 'session': False},
    'gemini': {'url': 'https://generativelanguage.googleapis.com/v1beta/openai/chat/completions',
               'key_env': 'GOOGLE_API_KEY', 'model': 'gemini-3.8-flash-high',
               'model_env': 'MODEL_GEMINI', 'session': False},
}

# The documented product default when no config exists yet. It deliberately excludes
# Antigravity: that bridge is probed only when the config names it.
DEFAULT_PRIMARY = 'opencode-go'
DEFAULT_FALLBACKS = ['openrouter']


def _post(url, headers, body, timeout, opener):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST',
                                 headers={'Content-Type': 'application/json', **headers})
    with opener(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode('utf-8', 'replace') or '{}')


def _answered(payload):
    try:
        return bool(payload['choices'][0]['message']['content'].strip())
    except (KeyError, IndexError, TypeError, AttributeError):
        return False


def probe(name, url, key, model, timeout=25, opener=urllib.request.urlopen, extra_headers=None):
    """One tiny chat completion. Returns {'route','ok','ms','detail'}; never includes the key."""
    started = time.time()
    headers = {'Authorization': f'Bearer {key}'} if key else {}
    headers['User-Agent'] = USER_AGENT
    headers.update(extra_headers or {})
    try:
        status, payload = _post(url, headers, {'model': model, 'max_tokens': MAX_TOKENS, 'temperature': 0,
                                               'messages': [{'role': 'user', 'content': PROMPT}]}, timeout, opener)
        ok, detail = _answered(payload), f'HTTP {status}'
        if not ok:
            detail += ', bos cevap'
    except urllib.error.HTTPError as err:
        ok, detail = False, f'HTTP {err.code}'
    except Exception as exc:
        ok, detail = False, type(exc).__name__
    return {'route': name, 'ok': ok, 'ms': int((time.time() - started) * 1000), 'detail': detail}


def routes(env, providers=None):
    """Route probes for the selected providers.

    With no explicit selection the historical pair is kept for API compatibility. Production
    callers pass the providers derived from the configuration, so unconfigured providers are
    never probed (and never billed).
    """
    names = list(providers) if providers is not None else ['proxy', 'opencode-go']
    seen, out = [], []
    for name in names:
        if name not in ROUTE_SPECS or name in seen:
            continue
        seen.append(name)
        spec = ROUTE_SPECS[name]
        out.append((name, spec['url'], env.get(spec['key_env'], ''),
                    env.get(spec['model_env'], spec['model'])))
    return out


def _provider(name):
    return PROVIDER_TO_ROUTE.get(str(name).strip().lower())


FALLBACK_KEYS = ('fallback', 'fallbacks', 'fallback_provider', 'fallback_providers', 'backups', 'spare')


def _provider_names(value):
    """Provider names from a scalar, a list, or provider mappings ({"provider": "..."})."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key in ('provider', 'name', 'route'):
            if isinstance(value.get(key), str):
                yield value[key]
                return
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _provider_names(item)


def config_routes(path):
    """(primary_route, fallback_routes) as selected by Jeff's own YAML.

    The production layout keeps the main model under `model` (provider plus default model id) and
    the spares in a top-level `fallback_providers` list of {provider, model} mappings. The older
    model-level fallback keys are still accepted for backward compatibility.

    A missing file uses the documented product default. An existing but unreadable or invalid
    file is not guessed: it returns ('unknown', []) and nothing is probed.
    """
    try:
        import yaml
        text = Path(path).read_text(encoding='utf-8')
    except FileNotFoundError:
        return DEFAULT_PRIMARY, list(DEFAULT_FALLBACKS)
    except Exception:
        return 'unknown', []
    try:
        data = yaml.safe_load(text)
    except Exception:
        return 'unknown', []
    if not isinstance(data, dict):
        return 'unknown', []
    model = data.get('model')
    if isinstance(model, str):
        primary = _provider(model) or 'unknown'
        model = {}
    else:
        model = model if isinstance(model, dict) else {}
        primary = _provider(model.get('provider')) or 'unknown'
    raw = []
    for key in FALLBACK_KEYS:
        if key in data:
            raw.extend(_provider_names(data[key]))
        if key in model:
            raw.extend(_provider_names(model[key]))
    fallbacks = []
    for name in raw:
        route = _provider(name)
        if route and route != primary and route not in fallbacks:
            fallbacks.append(route)
    if primary == 'unknown' and not fallbacks:
        return 'unknown', []
    return primary, fallbacks


def main_route_from_config(path):
    """Which route Jeff prefers, read from his own config (model.provider), so the alerts follow a change of main route."""
    try:
        import yaml
        data = yaml.safe_load(Path(path).read_text(encoding='utf-8')) or {}
    except Exception:
        return 'unknown'
    if not isinstance(data, dict):
        return 'unknown'
    model = data.get('model')
    provider = model if isinstance(model, str) else (model.get('provider', '') if isinstance(model, dict) else '')
    return PROVIDER_TO_ROUTE.get(str(provider).strip().lower(), 'unknown')


def env_conflicts(files, wanted):
    """Names in `wanted` that two env files define with DIFFERENT values. Hermes reads ~/.hermes/.env on top of the
    service's gateway.env (override), so a stale key in one of them silently beats the good key in the other."""
    seen, conflicts = {}, []
    for values in files:
        for name in wanted:
            if values.get(name):
                if name in seen and seen[name] != values[name] and name not in conflicts:
                    conflicts.append(name)
                seen.setdefault(name, values[name])
    return conflicts


def run(env, opener=urllib.request.urlopen, now=time.time, conflicts=(), main='proxy', providers=None):
    results = []
    for name, url, key, model in routes(env, providers):
        if name != 'proxy' and not key:
            results.append({'route': name, 'ok': False, 'ms': 0,
                            'detail': 'anahtar tanimli degil', 'configured': False})
            continue
        extra = {'x-opencode-session': str(uuid.uuid4())} if name == 'opencode-go' else None   # the relay rejects requests without it
        row = probe(name, url, key, model, opener=opener, extra_headers=extra)
        row['configured'] = True
        results.append(row)
    fallbacks = [row['route'] for row in results if row['route'] != main]
    report = {'checked_at': int(now()), 'mode': 'active', 'routes': results,
              'fallbacks': fallbacks, 'env_conflicts': list(conflicts), 'main': main}
    report.update(health_snapshot(report, now=now))
    return report


def _valid_probe_time(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _probe_inventory(report):
    """Accept only explicit boolean results for distinct configured routes."""
    known = set(PROVIDER_TO_ROUTE.values())
    if not isinstance(report, dict) or not isinstance(report.get('main'), str) or report['main'] not in known:
        return None
    rows = report.get('routes')
    if not isinstance(rows, list) or any(not isinstance(r, dict) or
            not isinstance(r.get('route'), str) or r['route'] not in known or
            type(r.get('ok')) is not bool for r in rows):
        return None
    names = [r['route'] for r in rows]
    if len(set(names)) != len(names) or report['main'] not in names:
        return None
    conflicts = report.get('env_conflicts', [])
    if not isinstance(conflicts, list) or any(name not in
            ('ANTIGRAVITY_API_KEY', 'OPENCODE_GO_API_KEY', 'GOOGLE_API_KEY', 'OPENROUTER_API_KEY')
            for name in conflicts):
        return None
    return rows


def _passive_snapshot(report, preferred, fresh, base):
    """Receipt-based health: a stale route stays unknown and is never called unavailable."""
    states = report.get('route_states')
    if not fresh or not isinstance(states, dict) or preferred not in ROUTE_SPECS:
        return base
    raw = report.get('fallbacks')
    fallbacks = [name for name in raw if isinstance(name, str) and name in ROUTE_SPECS
                 and name != preferred] if isinstance(raw, list) else []
    if not fallbacks:
        fallbacks = [name for name in states if name in ROUTE_SPECS and name != preferred]
    primary_state = states.get(preferred)
    primary_status = {'ready': 'healthy', 'failed': 'unavailable'}.get(primary_state, 'unknown')
    ready = [name for name in fallbacks if states.get(name) == 'ready']
    failed = [name for name in fallbacks if states.get(name) == 'failed']
    available = [name for name in [preferred] + fallbacks if states.get(name) == 'ready']
    if ready:
        fallback_status = 'ready'
    elif not fallbacks:
        fallback_status = 'missing'
    elif failed:
        fallback_status = 'unavailable'
    elif all(states.get(name) == 'unverified' for name in fallbacks):
        fallback_status = 'unverified'
    else:
        fallback_status = 'unknown'
    if primary_status == 'healthy':
        health = 'healthy'
    elif ready:
        health = 'degraded'
    elif primary_status == 'unavailable':
        health = 'unavailable'
    else:
        health = 'unknown'
    base.update(preferred_status=primary_status, available_routes=available, health_status=health,
                primary_ready=primary_status == 'healthy', fallback_status=fallback_status,
                fallback_ready=bool(ready))
    return base


def health_snapshot(report, max_age_seconds=MAX_REPORT_AGE, now=time.time):
    """Probe availability is distinct from the route used by a real session.

    Passive reports are judged by receipt verdicts, so stale evidence remains unknown instead of
    being misreported as an unavailable route.
    """
    report = report if isinstance(report, dict) else {}
    preferred = report.get('main', 'unknown')
    observed = report.get('checked_at')
    fresh = _valid_probe_time(observed) and 0 <= now() - observed <= max_age_seconds
    base = {'preferred_route': preferred, 'preferred_status': 'unknown', 'available_routes': [],
            'observed_at': observed, 'health_status': 'unknown', 'actual_session_route': 'unknown',
            'primary_ready': False, 'fallback_status': 'unknown', 'fallback_ready': False,
            'last_success_at': report.get('last_success_at', {})}
    if report.get('mode') == 'passive':
        return _passive_snapshot(report, preferred, fresh, base)
    rows = _probe_inventory(report)
    available = [r['route'] for r in rows or [] if r['ok'] is True]
    primary = next((r for r in rows or [] if r['route'] == preferred), None)
    reliable = fresh and primary is not None and not report.get('env_conflicts')
    if not reliable:
        return base
    if primary.get('ok') is True:
        status = 'healthy'
    elif available:
        status = 'degraded'
    else:
        status = 'unavailable'
    raw_fallbacks = report.get('fallbacks')
    if isinstance(raw_fallbacks, list):
        fallbacks = [name for name in raw_fallbacks if isinstance(name, str) and name != preferred]
    else:
        fallbacks = [r['route'] for r in rows or [] if r['route'] != preferred]
    primary_status = 'healthy' if primary['ok'] is True else 'unavailable'
    configured = [r for r in rows or [] if r['route'] in fallbacks]
    ready = [r['route'] for r in configured if r['ok'] is True and r.get('configured', True)]
    if ready:
        fallback_status = 'ready'
    elif not fallbacks:
        fallback_status = 'missing'
    elif not [r for r in configured if r.get('configured', True)]:
        fallback_status = 'unverified'
    else:
        fallback_status = 'unavailable'
    base.update(preferred_status=primary_status, available_routes=available, health_status=status,
                primary_ready=primary_status == 'healthy', fallback_status=fallback_status,
                fallback_ready=bool(ready))
    return base


def _passive_readiness(report, primary, fallbacks, fresh, base):
    states = report.get('route_states')
    if not fresh or not isinstance(states, dict) or primary not in ROUTE_SPECS:
        return base
    primary_ready = states.get(primary) == 'ready'
    ready = [name for name in fallbacks if states.get(name) == 'ready']
    failed = [name for name in fallbacks if states.get(name) == 'failed']
    if ready:
        fallback_status = 'ready'
    elif not fallbacks:
        fallback_status = 'missing'
    elif failed:
        fallback_status = 'unavailable'
    elif all(states.get(name) == 'unverified' for name in fallbacks):
        fallback_status = 'unverified'
    else:
        fallback_status = 'unknown'
    if not primary_ready:
        state = 'unknown'          # a failed or stale primary is never healthy and is not a ready route
    elif ready:
        state = 'all_ok'
    elif not fallbacks:
        state = 'no_fallback'
    else:
        state = 'degraded'         # a failed, unverified or stale fallback is called out explicitly
    if primary_ready:
        primary_status = 'healthy'
    elif states.get(primary) == 'failed':
        primary_status = 'unavailable'
    else:
        primary_status = 'unknown'
    base.update(primary_status=primary_status, fallback_status=fallback_status,
                fallbacks_ready=ready, state=state)
    return base


def readiness(report, max_age_seconds=MAX_REPORT_AGE, now=time.time):
    """Primary and fallback readiness, kept separate.

    states: all_ok (primary + a ready fallback), no_fallback (primary only), degraded
    (primary up, fallback failed, unverified, or unknown), spare_tire (primary down, fallback
    up), blind, unknown (stale, unreadable, or unavailable evidence).
    """
    mode = report.get('mode', 'active') if isinstance(report, dict) else 'unknown'
    base = {'state': 'unknown', 'primary_route': 'unknown', 'primary_status': 'unknown',
            'fallback_routes': [], 'fallback_status': 'unknown', 'fallbacks_ready': [],
            'fresh': False, 'mode': mode}
    if not isinstance(report, dict):
        return base
    observed = report.get('checked_at')
    fresh = _valid_probe_time(observed) and 0 <= now() - observed <= max_age_seconds
    primary = report.get('main') if isinstance(report.get('main'), str) else 'unknown'
    raw_fallbacks = report.get('fallbacks', [])
    fallbacks = []
    if isinstance(raw_fallbacks, list):
        for name in raw_fallbacks:
            if isinstance(name, str) and name in ROUTE_SPECS and name != primary and name not in fallbacks:
                fallbacks.append(name)
    base.update(primary_route=primary, fallback_routes=fallbacks, fresh=fresh)
    if mode == 'passive':
        return _passive_readiness(report, primary, fallbacks, fresh, base)
    rows = _probe_inventory(report)
    if rows is None or not fresh or report.get('env_conflicts'):
        return base
    by = {row['route']: row for row in rows}
    primary_row = by.get(primary)
    if primary_row is None:
        return base
    primary_status = 'healthy' if primary_row.get('ok') is True else 'unavailable'
    if not fallbacks:
        fallbacks = [row['route'] for row in rows if row['route'] != primary]
    ready = [name for name in fallbacks if by.get(name, {}).get('ok') is True]
    configured = [name for name in fallbacks if name in by and by[name].get('configured', True)]
    if ready:
        fallback_status = 'ready'
    elif not fallbacks:
        fallback_status = 'missing'
    elif not configured:
        fallback_status = 'unverified'
    else:
        fallback_status = 'unavailable'
    if primary_status == 'healthy':
        if ready:
            state = 'all_ok'
        elif fallback_status in ('missing', 'unverified'):
            state = 'no_fallback'      # no configured/healthy spare at all, not a degraded spare
        else:
            state = 'degraded'
    else:
        state = 'spare_tire' if ready else 'blind'
    base.update(primary_status=primary_status, fallback_status=fallback_status,
                fallbacks_ready=ready, state=state)
    return base


def summarize(report, now=time.time, max_age_seconds=MAX_REPORT_AGE):
    """('all_ok' | 'no_fallback' | 'degraded' | 'spare_tire' | 'blind' | 'unknown', sentence)"""
    view = readiness(report, max_age_seconds=max_age_seconds, now=now)
    state = view['state']
    primary = view['primary_route']
    ready = view['fallbacks_ready']
    fallbacks = view['fallback_routes']
    if state == 'all_ok':
        return 'all_ok', f'ana yol ({primary}) calisiyor, yedek ({", ".join(ready)}) hazir'
    if state == 'no_fallback':
        return 'no_fallback', f'ana yol ({primary}) calisiyor, YEDEK YOL YOK'
    if state == 'degraded':
        if view['fallback_status'] == 'unverified':
            reason = 'henuz dogrulanmadi'
        elif view['fallback_status'] == 'unknown':
            reason = 'durumu bilinmiyor'
        else:
            reason = 'hazir degil'
        return 'degraded', (f'ana yol ({primary}) calisiyor; yedek yollar '
                            f'({", ".join(fallbacks)}) {reason}')
    if state == 'spare_tire':
        return 'spare_tire', (f'ana yol ({primary}) cevap vermiyor; probe testinde yedek yolla '
                              f'({", ".join(ready)}) cevap alinabildi; gercek oturum rotasi ayri makbuz gerektirir')
    if state == 'blind':
        return 'blind', 'Jeff hicbir yoldan dusunemiyor (ana kopru ve yedek yollar cevap vermiyor)'
    if view['primary_status'] == 'unavailable':
        spare = f', yedek ({", ".join(ready)}) hazir' if ready else ''
        return 'unknown', f'ana yol ({primary}) son makbuzda basarisiz{spare}'
    return 'unknown', 'model kontrol sonucu bilinmiyor'


def _match_route(value):
    """Map a receipt's actual_route to a known route without reading anything else."""
    text = str(value or '').strip().lower()
    if not text:
        return None
    for route in ROUTE_SPECS:
        if text == route or any(text.startswith(route + sep) for sep in ('/', ':', '@', '-')):
            return route
    for alias, route in (('opencode', 'opencode-go'), ('antigravity', 'proxy'), ('google', 'gemini')):
        if text == alias or any(text.startswith(alias + sep) for sep in ('/', ':')):
            return route
    return None


def read_route_receipts(state_db, now=time.time, window_hours=RECEIPT_WINDOW_HOURS):
    """Read-only newest terminal verdict per route from state.db.

    Only actual_route, status and ended_at are selected. Transcript and every other column are
    never read, so passive checks cannot leak conversation content. A route is ready only when
    its newest terminal receipt is a success; a later failure outweighs an earlier success.
    """
    moment = now()
    cutoff = moment + 300          # a stamp further ahead is clock skew or junk, not evidence
    result = {'available': False, 'last_success_at': {}, 'last_failure_at': {}, 'recent': {}}
    try:
        connection = sqlite3.connect(Path(state_db).resolve().as_uri() + '?mode=ro', uri=True, timeout=10)
    except sqlite3.Error:
        return result
    try:
        marks = ', '.join('?' for _ in TERMINAL_STATUSES)
        # One grouped pass instead of a correlated MAX(...) per row, which was quadratic on the live
        # table. Null, textual, negative and future stamps are excluded in SQL: with a plain MAX they
        # would win the group and hide a valid earlier verdict. Grouping by the normalized status and
        # selecting it keeps each row's verdict deterministic; Python still picks the newest per route.
        rows = connection.execute(
            "SELECT actual_route, TRIM(LOWER(status)), MAX(ended_at) FROM model_route_receipts "
            f"WHERE TRIM(LOWER(status)) IN ({marks}) "
            "AND typeof(ended_at) IN ('integer', 'real') AND ended_at >= 0 AND ended_at <= ? "
            "GROUP BY actual_route, TRIM(LOWER(status))",
            TERMINAL_STATUSES + (cutoff,)).fetchall()
    except sqlite3.Error:
        return result
    finally:
        connection.close()
    result['available'] = True
    verdicts = {}
    for actual, status, ended in rows:
        route = _match_route(actual)
        if route is None or not _valid_probe_time(ended):
            continue
        ended = float(ended)
        if ended < 0 or ended > cutoff:
            continue
        ok = str(status).strip().lower() in SUCCESS_STATUSES
        previous = verdicts.get(route)
        # A success and a failure sharing the newest timestamp is ambiguous: prefer the failure.
        if previous is None or ended > previous[0] or (ended == previous[0] and previous[1] and not ok):
            verdicts[route] = (ended, ok)
    for route, (ended, ok) in verdicts.items():
        if ok:
            result['last_success_at'][route] = ended
        else:
            result['last_failure_at'][route] = ended
    for route, ended in result['last_success_at'].items():
        if 0 <= moment - ended <= window_hours * 3600:
            result['recent'][route] = ended
    return result


def passive_report(primary, fallbacks, state_db, now=time.time, window_hours=RECEIPT_WINDOW_HOURS):
    """Build a receipt-only report. No model is called and no transcript is touched."""
    moment = now()
    receipts = read_route_receipts(state_db, now=lambda: moment, window_hours=window_hours)
    configured = [name for name in [primary] + list(fallbacks) if name in ROUTE_SPECS]
    window = window_hours * 3600
    states, rows = {}, []
    for route in configured:
        last = receipts['last_success_at'].get(route)
        failed = receipts['last_failure_at'].get(route)
        recent = route in receipts['recent']
        failed_recent = failed is not None and 0 <= moment - failed <= window
        if failed_recent:
            states[route] = 'failed'
            detail = 'son makbuz basarisiz'
        elif recent:
            states[route] = 'ready'
            detail = 'son basarili makbuz'
        elif last is not None or failed is not None:
            # Evidence exists but is older than the window, whichever verdict it was: not a verdict now.
            states[route] = 'unknown'
            detail = 'makbuz eski'
        else:
            # Configured in YAML but never exercised: different from not being configured at all.
            states[route] = 'unverified'
            detail = 'makbuz yok'
        rows.append({'route': route, 'ok': recent, 'ms': 0, 'configured': True,
                     'detail': detail})
    report = {'checked_at': moment, 'mode': 'passive', 'main': primary,
              'fallbacks': [name for name in fallbacks if name in ROUTE_SPECS],
              'routes': rows, 'route_states': states,
              'receipts_available': receipts['available'],
              'last_success_at': receipts['last_success_at'],
              'last_failure_at': receipts['last_failure_at'], 'env_conflicts': []}
    return report


def write_report(report, path):
    try:
        with open(path, encoding='utf-8') as previous:
            loaded = json.load(previous)
            successes = loaded.get('last_success_at', {}) if isinstance(loaded, dict) else {}
        if not isinstance(successes, dict):
            successes = {}
    except (OSError, ValueError, AttributeError):
        successes = {}
    if isinstance(report.get('last_success_at'), dict):
        for route, stamp in report['last_success_at'].items():
            if isinstance(route, str) and _valid_probe_time(stamp):
                successes[route] = stamp
    if report.get('mode') != 'passive':
        for route in report.get('routes', []):
            if (isinstance(route, dict) and route.get('ok') is True
                    and isinstance(route.get('route'), str)):
                successes[route['route']] = report.get('checked_at')
    report['last_success_at'] = successes
    tmp = f'{path}.{uuid.uuid4().hex}.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(report, handle, ensure_ascii=False)
    os.replace(tmp, path)


def watchdog_probe(path, max_age_seconds=MAX_REPORT_AGE, now=time.time):
    """Adapter for system_watchdog: (ok, detail) from the last written report. A stale or unreadable
    report counts as a problem, so the checker itself cannot silently die."""
    def probe_fn():
        try:
            with open(path, encoding='utf-8') as handle:
                report = json.load(handle)
        except (OSError, ValueError):
            return False, 'model kontrol kaydi okunamadi'
        if not isinstance(report, dict) or not _valid_probe_time(report.get('checked_at')):
            return False, 'model kontrol zamani bilinmiyor'
        age = now() - report['checked_at']
        if age < 0:
            return False, 'model kontrol zamani gelecekte; sonuc bilinmiyor'
        if age > max_age_seconds:
            return False, 'model kontrolu eskidi (calismiyor olabilir)'
        view = readiness(report, max_age_seconds=max_age_seconds, now=now)
        if view['state'] == 'unknown':
            conflicts = report.get('env_conflicts')
            if conflicts:
                return False, ('iki ayar dosyasinda FARKLI anahtar: ' + ', '.join(conflicts)
                               + ' (Jeff .env dosyasindakini kullanir)')
            if view.get('primary_status') == 'unavailable':
                # A fresh failed receipt is a real failure, not missing evidence.
                return False, summarize(report, now=now, max_age_seconds=max_age_seconds)[1]
            return False, 'model kontrol sonucu bilinmiyor'
        state, sentence = summarize(report, now=now, max_age_seconds=max_age_seconds)
        # Anything but 'primary route works and a fallback is ready' deserves a message: on the spare tire
        # Jeff still answers, but a second failure would leave him blind.
        return state == 'all_ok', sentence
    return probe_fn


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--env-file', action='append',
                    help='env file(s); later ones override earlier ones, like Hermes does (default: gateway.env then .env)')
    ap.add_argument('--out', default='/home/hermes/logs/model_health.json')
    ap.add_argument('--config', default=DEFAULT_CONFIG,
                    help="Jeff's config; model.provider and top-level fallback_providers select the routes")
    ap.add_argument('--passive', action='store_true',
                    help='cron mode: read-only receipts only, never call a model')
    ap.add_argument('--state-db', default=DEFAULT_STATE_DB)
    ap.add_argument('--window-hours', type=float, default=RECEIPT_WINDOW_HOURS,
                    help='how recent a success receipt must be in passive mode')
    args = ap.parse_args(argv)

    primary, fallbacks = config_routes(args.config)
    if args.passive:
        report = passive_report(primary, fallbacks, args.state_db, window_hours=args.window_hours)
    else:
        files = [wd.load_env_file(f) for f in
                 (args.env_file or ['/home/hermes/.hermes/gateway.env', '/home/hermes/.hermes/.env'])]
        env = {}
        for values in files:
            env.update(values)     # later file wins, exactly as Hermes loads .env over the service environment
        wanted = ['ANTIGRAVITY_API_KEY', 'OPENCODE_GO_API_KEY', 'OPENROUTER_API_KEY', 'GOOGLE_API_KEY']
        providers = [name for name in [primary] + fallbacks if name in ROUTE_SPECS]
        report = run(env, conflicts=env_conflicts(files, wanted), main=primary, providers=providers)

    write_report(report, args.out)
    state, sentence = summarize(report)
    routes_txt = ', '.join(f"{r['route']}={'ok' if r['ok'] else r['detail']}({r['ms']}ms)"
                           for r in report['routes'])
    extra = (f" | UYARI iki dosyada farkli anahtar: {', '.join(report['env_conflicts'])}"
             if report.get('env_conflicts') else '')
    print(f'[model] {state}: {sentence} | {routes_txt}{extra}')
    return 0 if state != 'blind' else 1


if __name__ == '__main__':
    sys.exit(main())
