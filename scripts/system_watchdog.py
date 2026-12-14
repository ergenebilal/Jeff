"""Observe routine infrastructure quietly; notify for evidenced money/critical decisions.

Run from cron every 5 minutes on the server. It only *observes and notifies*; it never
restarts anything. State lives in a small JSON file so a problem is announced once, repeated
as a reminder every few hours while it lasts, and closed with a "fixed" message.

    python scripts/system_watchdog.py --state /home/hermes/logs/watchdog_state.json [--dry-run]

Telegram credentials come from the environment (ALERT_BOT_TOKEN, ALERT_CHAT_ID) or from
the file named by --env-file (KEY=VALUE lines). Nothing secret is written to logs.
"""
import argparse
import importlib
import json
import math
import re
import os
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

REMIND_EVERY_SECONDS = 6 * 3600
BACKUP_MAX_AGE_HOURS = 30
DISK_MAX_PERCENT = 90
LEGACY_NODE_ENV = 'WATCHDOG_LEGACY_NODE_CHECKS'
CHAT_PROBE_ENV = 'JEFF_ENABLE_CHAT_PROBE'     # synthetic chat answer: model quota, opt-in only
PROXY_PROBE_ENV = 'JEFF_ENABLE_PROXY_PROBE'   # local bridge reachability, opt-in only

# Static labels for every check the watchdog can emit. Reports read this map
# instead of building monitors just to learn their human names.
CHECK_LABELS = {
    'unit:hermes-gateway': 'Jeff (Telegram)',
    'unit:jeff-bridge': 'Gorev panosu',
    'unit:cybergene-chat': 'Site sohbet servisi',
    'unit:nginx': 'Web sunucusu',
    'unit:hermes-hq': 'Komuta merkezi',
    'http:site': 'cybergene.co sitesi',
    'http:chat': 'Sohbet sagligi',
    'chat:answers': 'Sohbetin gercek cevabi',
    'http:proxy': 'Yapay zeka koprusu',
    'http:bridge': 'Gorev panosu (ag)',
    'http:pablo': "Pablo (Bilal'in bilgisayari)",
    'source:pablo': 'Pablo kaynak uyumu',
    'recovery:pablo': 'Pablo ozel kurtarma kopyasi',
    'model': "Jeff'in dusunme yolu",
    'telegram': 'Telegram baglantisi',
    'backup': 'Gece yedegi',
    'offsite': 'Yedegin bilgisayara kopyasi',
    'disk': 'Disk alani',
}


@dataclass
class Check:
    key: str
    label: str            # plain-language name shown to Bilal
    impact: str           # what it means for him if this is down
    run: object           # callable -> (ok: bool, detail: str)
    grace_seconds: int = 0  # how long it may fail before we bother him


# ---------------------------------------------------------------- probes

def unit_active(unit, runner=subprocess.run):
    def probe():
        try:
            out = runner(['systemctl', 'is-active', unit], capture_output=True, text=True, timeout=10)
            state = (out.stdout or '').strip() or 'unknown'
        except Exception as exc:
            return False, f'kontrol edilemedi ({type(exc).__name__})'
        return state == 'active', state
    return probe


def http_reachable(url, ok_statuses=None, timeout=6, opener=urllib.request.urlopen):
    """Reachable means the server answered. 4xx from a locked door still proves it is up."""
    def probe():
        try:
            with opener(url, timeout=timeout) as resp:
                status = resp.status
        except urllib.error.HTTPError as err:
            status = err.code
        except Exception as exc:
            return False, f'yanit yok ({type(exc).__name__})'
        good = ok_statuses(status) if ok_statuses else 200 <= status < 300
        return good, f'HTTP {status}'
    return probe


def chat_answers(url='http://127.0.0.1:8774/api/chat/message', memo='/home/hermes/logs/chat_probe.json',
                 every=1800, now=time.time, opener=urllib.request.urlopen):
    """A real question to the site chat: "the service is up" is not "it answers". Asked at most once per
    `every` seconds (the answer is remembered in `memo`) so checking never eats the shared model quota."""
    def probe():
        try:
            last = json.loads(Path(memo).read_text(encoding='utf-8'))
            timestamp=last.get('ts')
            if (type(timestamp) in (int,float) and math.isfinite(timestamp) and timestamp >= 0 and
                    0 <= now()-timestamp < every and type(last.get('ok')) is bool and
                    isinstance(last.get('detail'),str)):
                return last['ok'], last['detail']
        except Exception:
            pass
        started = now()
        body = json.dumps({'session_id': f'test_watchdog_{int(started)}', 'message': 'Merhaba', 'visitor_locale': 'tr'}).encode()
        req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with opener(req, timeout=40) as resp:
                data = json.loads(resp.read())
            ok = data.get('status') == 'ok' and bool((data.get('reply') or '').strip())
            detail = f'cevap geldi ({now() - started:.0f} sn)' if ok else 'bos cevap'
        except urllib.error.HTTPError as err:
            ok, detail = False, f'HTTP {err.code}'
        except Exception as exc:
            ok, detail = False, f'yanit yok ({type(exc).__name__})'
        try:
            Path(memo).write_text(json.dumps({'ts': started, 'ok': ok, 'detail': detail}), encoding='utf-8')
        except Exception:
            pass
        return ok, detail
    return probe


def any_answer(status):
    return status < 500


def backup_fresh(directory, max_age_hours=BACKUP_MAX_AGE_HOURS, now=time.time, home='/home/hermes'):
    def probe():
        files = sorted((p for p in Path(directory).glob('jeff-backup-*.tar.gz') if p.is_file()), key=lambda p: p.stat().st_mtime) \
            if Path(directory).is_dir() else []
        if not files:
            return False, 'hic yedek yok'
        age_h = (now() - files[-1].stat().st_mtime) / 3600
        if not math.isfinite(age_h) or age_h < 0:
            return False, 'yedek zamani bilinmiyor (gelecekte veya gecersiz)'
        if age_h>max_age_hours:return False,f'son yedek {age_h:.0f} saat once'
        from scripts.jeff_backup import read_verification_receipt
        return read_verification_receipt(directory,home,now=now(),max_age_hours=max_age_hours)
    return probe


VERIFICATION_METHODS = ('archive_core_crc_and_consistent_database_snapshots',
                        'restored_database_integrity_and_archive_core')


def _owner_only_file(path):
    """A retained server receipt must be a regular, non-symlink, owner-only file in the same folder."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        info = path.stat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    return os.name != 'posix' or not stat.S_IMODE(info.st_mode) & 0o077


def _server_verified(receipt, name, digest, size, mtime_ns):
    """The exact fields, method, mtime and literal ok the server writes; nothing is assumed."""
    return (receipt.get('version') == 1 and receipt.get('ok') is True
            and receipt.get('archive') == name and receipt.get('archive_sha256') == digest
            and receipt.get('archive_bytes') == size and receipt.get('archive_mtime_ns') == mtime_ns
            and receipt.get('method') in VERIFICATION_METHODS)


def marker_fresh(path, max_age_days=9, now=time.time):
    """Last actual off-server hash check, bound to a retained archive; no rehash claim.
    It stands on its own for up to `max_age_days` independently of the latest daily backup, but
    it must always match a server receipt for that same retained archive."""
    def probe():
        marker = Path(path)
        if not marker.is_file():
            return False, 'bilgisayara hic kopya alinmamis'
        try:
            data=json.loads(marker.read_text())
            if data.get('version')!=1 or data.get('client_hash_verified') is not True:raise ValueError()
            name=data.get('archive','');digest=data.get('archive_sha256','')
            if not re.fullmatch(r'jeff-backup-\d{8}-\d{6}\.tar\.gz',name) or not re.fullmatch('[a-f0-9]{64}',digest):raise ValueError()
            archive=marker.parent/name
            if not archive.is_file() or archive.is_symlink():raise ValueError()
            if type(data.get('archive_bytes')) is not int or archive.stat().st_size!=data['archive_bytes']:raise ValueError()
            if int(archive.stat().st_mtime)!=data.get('server_mtime_seconds'):raise ValueError()
            size,mtime_ns=data['archive_bytes'],archive.stat().st_mtime_ns
            source=json.loads((marker.parent/'.verified-backup.json').read_text())
            if source.get('archive')==name:
                # The current receipt names this archive: it alone decides, so a disagreement
                # (including a digest mismatch) is a failed verification, never a fallback.
                if not _server_verified(source,name,digest,size,mtime_ns):raise ValueError()
            else:
                # Only a receipt that names a different archive may defer to the retained one.
                receipt=marker.parent/('.'+name+'.verified.json')
                if not _owner_only_file(receipt):raise ValueError()
                if not _server_verified(json.loads(receipt.read_text()),name,digest,size,mtime_ns):raise ValueError()
            timestamp=data.get('verified_at')
            if type(timestamp) not in (int,float):raise ValueError()
            age_days=(now()-timestamp)/86400
        except Exception:return False,'bilgisayar kopyasinin icerik dogrulamasi yok veya arşiv degisti'
        if not math.isfinite(age_days) or age_days < 0:
            return False, 'bilgisayar kopyasinin zamani bilinmiyor (gelecekte veya gecersiz)'
        return age_days <= max_age_days, f'son icerik dogrulanmis bilgisayar kopyasi {age_days:.0f} gun once'
    return probe


def disk_ok(path='/', max_percent=DISK_MAX_PERCENT, usage=shutil.disk_usage):
    def probe():
        u = usage(path)
        pct = u.used * 100 / u.total
        return pct < max_percent, f'%{pct:.0f} dolu'
    return probe


def telegram_not_fighting(unit='hermes-gateway.service', limit=3, runner=subprocess.run):
    """Two Jeffs polling the same bot show up as repeated 'polling conflict' lines."""
    def probe():
        try:
            out = runner(['journalctl', '-u', unit, '--since', '-10min', '--no-pager'],
                         capture_output=True, text=True, timeout=15)
        except Exception as exc:
            return False, f'cakisma durumu bilinmiyor; gunluk okunamadi ({type(exc).__name__})'
        if getattr(out,'returncode',0) != 0:
            return False, 'cakisma durumu bilinmiyor; gunluk okunamadi'
        n = (out.stdout or '').lower().count('polling conflict')
        return n < limit, f'{n} cakisma (son 10 dk)'
    return probe


def _model_probe(path):
    """Reads the report written by model_health.py; imported lazily so the two scripts stay independent."""
    try:
        from scripts.model_health import watchdog_probe
    except ImportError:  # pragma: no cover - running from the scripts folder on the server
        from model_health import watchdog_probe
    return watchdog_probe(path)


def _legacy_node_enabled(value=None):
    """Retired node checks only run when the operator opts in explicitly."""
    if value is None:
        value = os.environ.get(LEGACY_NODE_ENV, '')
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _opt_in(name, value=None):
    """Optional active probes need an explicit flag, so a routine run never makes model requests."""
    if value is None:
        value = os.environ.get(name, '')
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _optional_callable(module_name, attr):
    """Import an optional retired module without letting its absence break the watchdog."""
    for candidate in (f'scripts.{module_name}', module_name):
        try:
            module = importlib.import_module(candidate)
        except ImportError:
            continue
        except Exception:  # a broken module must not take the other checks down
            return None
        handler = getattr(module, attr, None)
        if callable(handler):
            return handler
    return None


def _legacy_node_checks():
    """Pablo's machine checks. Pablo is retired, so these exist only on explicit opt-in
    and only for the modules that are actually installed."""
    checks = []
    try:
        checks.append(Check('http:pablo', CHECK_LABELS['http:pablo'],
                            'Bilgisayardaki isler (WhatsApp, tarayici) yapilamaz',
                            http_reachable('http://100.89.26.86:7788/ping', any_answer), 3600))
    except Exception:
        pass
    drift = _optional_callable('pablo_drift_monitor', 'read_report')
    if drift is not None:
        checks.append(Check('source:pablo', CHECK_LABELS['source:pablo'],
                            'Calisan bilgisayar kaynagi onayli sunucu kaynagindan sapmis veya kontrol eski',
                            lambda: drift('/home/hermes/jeff-artifacts/pablo-drift.json'), 0))
    recovery = _optional_callable('pablo_recovery_monitor', 'read_report')
    if recovery is not None:
        checks.append(Check('recovery:pablo', CHECK_LABELS['recovery:pablo'],
                            'Bilgisayarin guncel ayar ve is kaydi dogrulanmis kurtarma kopyasinda yok',
                            lambda: recovery('/home/hermes/jeff-artifacts/pablo-recovery-status.json'), 0))
    return checks


def default_checks(backup_dir='/home/hermes/backups', model_report='/home/hermes/logs/model_health.json',
                   legacy_node=None, chat_probe=None, proxy_probe=None):
    def unit(u, label, impact, grace=0):
        return Check(f'unit:{u}', label, impact, unit_active(u), grace)
    checks = [
        unit('hermes-gateway', CHECK_LABELS['unit:hermes-gateway'], 'Jeff Telegram mesajlarina cevap vermez'),
        unit('jeff-bridge', CHECK_LABELS['unit:jeff-bridge'], 'Jeff ile Pablo arasinda is devri durur'),
        unit('cybergene-chat', CHECK_LABELS['unit:cybergene-chat'], 'Sitedeki canli destek cevap vermez'),
        unit('nginx', CHECK_LABELS['unit:nginx'], 'Site acilmaz'),
        unit('hermes-hq', CHECK_LABELS['unit:hermes-hq'], 'Komuta paneli acilmaz', 300),
        # 01.10.2026 KALDIRILDI: jeff-mobile olu servis (fastapi/starlette uyumsuzlugu nedeniyle
        # surekli cokuyordu, Android uygulamasi gerektiriyordu, kimse baglanmiyordu).
        # Bilal: "mobilden sadece Telegram kullaniyoruz" -> alarm gereksiz. Servis disable edildi.
        Check('http:site', CHECK_LABELS['http:site'], 'Musteriler siteyi goremez',
              http_reachable('https://cybergene.co/'), 120),
        Check('http:chat', CHECK_LABELS['http:chat'], 'Sitedeki sohbet cevap vermez',
              http_reachable('http://127.0.0.1:8774/health'), 120),
        Check('http:bridge', CHECK_LABELS['http:bridge'], 'Pablo ile baglanti kopar',
              http_reachable('http://100.80.122.74:7700/health', any_answer), 300),
        Check('model', CHECK_LABELS['model'], 'Jeff cevap uretemez ya da yedek yolla calisiyor', _model_probe(model_report), 600),
        Check('telegram', CHECK_LABELS['telegram'], 'Jeff iki yerde birden dinliyor olabilir, mesajlar kacabilir',
              telegram_not_fighting(), 0),
        Check('backup', CHECK_LABELS['backup'], 'Bir sey bozulursa geri donecek guncel yedek yok',
              backup_fresh(backup_dir), 0),
        Check('offsite', CHECK_LABELS['offsite'], 'Sunucu bozulursa yedekler de onunla birlikte gider',
              marker_fresh(f'{backup_dir}/.offsite-copy-ok'), 0),
        Check('disk', CHECK_LABELS['disk'], 'Disk dolarsa her sey durur', disk_ok(), 0),
    ]
    # A routine watchdog run stays passive: nothing here calls a model or an unconfigured bridge
    # unless the operator turned that probe on explicitly.
    if _opt_in(CHAT_PROBE_ENV, chat_probe):
        checks.append(Check('chat:answers', CHECK_LABELS['chat:answers'],
                            'Sitedeki sohbet acik gorunuyor ama cevap uretemiyor (yapay zeka yolu bozuk)',
                            chat_answers(), 1800))
    if _opt_in(PROXY_PROBE_ENV, proxy_probe):
        checks.append(Check('http:proxy', CHECK_LABELS['http:proxy'],
                            'Proxy model rotasi kullanilamaz; diger rotalar ayri kontrol edilir',
                            http_reachable('http://127.0.0.1:8999/v1/models'), 120))
    if _legacy_node_enabled(legacy_node):
        try:
            checks.extend(_legacy_node_checks())
        except Exception:
            pass  # legacy checks are optional; their failure must not hide core health
    return checks


# ---------------------------------------------------------------- state machine

def evaluate(checks, state, now):
    """Return (new_state, events). Events are ('down'|'remind'|'up', check, detail, since)."""
    events = []
    new_state = {}
    for chk in checks:
        try:
            ok, detail = chk.run()
            if type(ok) is not bool:
                ok, detail = False, 'kontrol sonucu bilinmiyor'
        except Exception as exc:  # a broken probe must not silence the others
            ok, detail = False, f'kontrol hatasi ({type(exc).__name__})'
        prev = state.get(chk.key, {'ok': True})
        cur = dict(prev)
        if ok:
            if prev.get('alerted'):
                # Keep the old record until the "fixed" message is really delivered, so a failed
                # send is retried on the next run (apply_events clears it on success).
                events.append(('up', chk, detail, prev.get('since', now)))
            else:
                cur = {'ok': True}
        else:
            if prev.get('ok', True):
                cur = {'ok': False, 'since': now, 'alerted': False, 'last_alert': 0}
            since = cur.get('since', now)
            if not cur.get('alerted') and now - since >= chk.grace_seconds:
                events.append(('down', chk, detail, since))
            elif cur.get('alerted') and now - cur.get('last_alert', 0) >= REMIND_EVERY_SECONDS:
                events.append(('remind', chk, detail, since))
            cur['detail'] = detail
        new_state[chk.key] = cur
    return new_state, events


def _duration(seconds):
    m = int(seconds // 60)
    if m < 60:
        return f'{max(m, 1)} dakika'
    h, m = divmod(m, 60)
    return f'{h} saat {m} dakika' if m else f'{h} saat'


def format_event(kind, chk, detail, since, now):
    if kind == 'up':
        return f'✅ Duzeldi: {chk.label}\n{_duration(now - since)} sorunluydu, simdi normal.'
    head = '⚠️ Sorun var' if kind == 'down' else '⏰ Hala duzelmedi'
    extra = f'\n{_duration(now - since)}dir sorunlu.' if kind == 'remind' else ''
    return (f'{head}: {chk.label}\nNe anlama geliyor: {chk.impact}.{extra}\n'
            f'Son durum: {detail}\nJeff bunu kendiliginden yeniden baslatmaz; bakilmasi gerekiyor.')


def apply_events(events, state, now, send):
    """Send messages; only mark as announced when Telegram accepted it, so a failed send retries."""
    for kind, chk, detail, since in events:
        if not send(format_event(kind, chk, detail, since, now)):
            continue
        if kind in ('down', 'remind'):
            state[chk.key]['alerted'] = True
            state[chk.key]['last_alert'] = now
        elif kind == 'up':
            state[chk.key] = {'ok': True}
    return state


# ---------------------------------------------------------------- io

def load_env_file(path):
    values = {}
    try:
        for line in Path(path).read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                values[k.strip()] = v.strip().strip('"\'')
    except OSError:
        pass
    return values


def telegram_sender(token, chat_id, opener=urllib.request.urlopen):
    def send(text):
        body = json.dumps({'chat_id': chat_id, 'text': text}).encode()
        req = urllib.request.Request(f'https://api.telegram.org/bot{token}/sendMessage', data=body,
                                     headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with opener(req, timeout=10) as resp:
                payload=json.loads(resp.read().decode('utf-8'))
                return resp.status == 200 and payload.get('ok') is True and bool(payload.get('result',{}).get('message_id'))
        except Exception as exc:
            print(f'[watchdog] telegram gonderilemedi ({type(exc).__name__})', file=sys.stderr)
            return False
    return send


def load_state(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    tmp = Path(str(path) + '.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--state', required=True)
    ap.add_argument('--env-file')
    ap.add_argument('--backup-dir', default='/home/hermes/backups')
    ap.add_argument('--bridge-db', default='/home/hermes/jeff2/bridge/bridge.db')
    ap.add_argument('--dry-run', action='store_true', help='print messages instead of sending')
    args = ap.parse_args(argv)

    env = dict(os.environ)
    if args.env_file:
        env.update(load_env_file(args.env_file))
    if args.dry_run:
        def send(text):
            enc = sys.stdout.encoding or 'utf-8'
            print(('--- MESAJ ---\n' + text).encode(enc, 'replace').decode(enc, 'replace'))
            return True
    else:
        token, chat = env.get('ALERT_BOT_TOKEN'), env.get('ALERT_CHAT_ID')
        if not token or not chat:
            print('[watchdog] ALERT_BOT_TOKEN / ALERT_CHAT_ID yok', file=sys.stderr)
            return 2
        send = telegram_sender(token, chat)

    now = time.time()
    state = load_state(args.state)
    new_state, events = evaluate(default_checks(args.backup_dir), state, now)
    try:
        from scripts.attention_policy import AttentionOutbox,financial_decisions,irreversible_disk_decision
    except ImportError:
        from attention_policy import AttentionOutbox,financial_decisions,irreversible_disk_decision
    items=financial_decisions(args.bridge_db,now)+irreversible_disk_decision(new_state,now)
    for record in new_state.values():record['notification_policy']='dashboard_only'
    delivered=0
    if args.dry_run:
        for item in items:send(item['message'])
    else:
        delivered=AttentionOutbox(Path(args.state).with_name('attention.db')).dispatch(items,send)
    if not args.dry_run:   # a rehearsal must never mark problems as announced
        save_state(args.state, new_state)
    bad = [k for k, v in new_state.items() if not v.get('ok', True)]
    print(f'[watchdog] {len(new_state)} kontrol, sorunlu: {bad or "yok"}, karar: {len(items)}, teslim: {delivered}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
