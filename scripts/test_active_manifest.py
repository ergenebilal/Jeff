"""Focused checks for the active P161 manifest, retired optional scripts and retention safety."""
import sqlite3
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import jeff_backup as jb

RETIRED = {
    'jeff_repo/scripts/pablo_outcome_evidence.py',
    'jeff_repo/scripts/pablo_decision_view.py',
    'jeff_repo/scripts/pablo_decision_reader.py',
    'jeff_repo/scripts/pablo_drift_monitor.py',
    'jeff_repo/scripts/pablo_recovery_monitor.py',
    'jeff_repo/scripts/pablo_recovery_retention.py',
}
P161_REQUIRED = (
    'jeff-candidates/P161-v1.0.3/runtime/run_agent.py',
    'jeff-candidates/P161-v1.0.3/runtime/agent/background_review.py',
    'jeff-candidates/P161-v1.0.3/runtime/persistence/sqlite/_schema_ddl.py',
)
REQUIRED_MEMORY = ('.hermes/memories/MEMORY.md', '.hermes/memories/USER.md', 'jeff_repo/SOUL.md')


def make_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE t (x INTEGER)')
    db.execute('INSERT INTO t VALUES (1)')
    db.commit()
    db.close()


class ActiveManifestTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.home, self.dest = root / 'home', root / 'backups'
        h = self.home / '.hermes'
        h.mkdir(parents=True)
        (h / 'config.yaml').write_text('model: x\n')
        (h / 'gateway.env').write_text('K=V\n')
        make_db(h / 'state.db')
        make_db(h / 'profiles' / 'critic' / 'state.db')
        (h / 'skills').mkdir()
        (h / 'skills' / 'note.md').write_text('skill')
        for name in jb.CORE_SOURCE_PATHS + jb.REQUIRED_DATA_PATHS:
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('fixture ' + name)
        for name in jb.CORE_DATABASE_PATHS:
            make_db(self.home / name)
        self._tick = 1_700_000_000

    def tearDown(self):
        self._tmp.cleanup()

    @property
    def prefix(self):
        return self.home.as_posix().split(':', 1)[-1].lstrip('/')

    def run_backup(self, **kw):
        logs = []
        if 'now' not in kw:
            self._tick += 10
            value = self._tick
            kw['now'] = lambda: value
        with patch.object(jb, 'package_inventory', return_value={}):
            code = jb.run(self.home, self.dest, log=logs.append, opt_trees=(), **kw)
        return code, logs

    def archives(self):
        return sorted(self.dest.glob('jeff-backup-*.tar.gz'))

    def names(self):
        with tarfile.open(self.archives()[-1]) as tar:
            return tar.getnames()

    def test_six_retired_scripts_are_optional_not_core(self):
        self.assertEqual(set(jb.OPTIONAL_RETIRED_SOURCES), RETIRED)
        self.assertFalse(RETIRED & set(jb.CORE_SOURCE_PATHS))
        for name in RETIRED:
            (self.home / name).unlink(missing_ok=True)
        self.assertEqual(self.run_backup()[0], 0)
        # A historical copy, when present, still travels inside the jeff_repo tree.
        kept = self.home / 'jeff_repo/scripts/pablo_drift_monitor.py'
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text('historical')
        self.assertEqual(self.run_backup()[0], 0)
        self.assertIn(self.prefix + '/jeff_repo/scripts/pablo_drift_monitor.py', self.names())

    def test_p161_runtime_core_is_mandatory(self):
        for name in P161_REQUIRED:
            self.assertIn(name, jb.CORE_SOURCE_PATHS)
        self.assertEqual(self.run_backup()[0], 0)
        names = self.names()
        for name in P161_REQUIRED:
            self.assertIn(self.prefix + '/' + name, names)
        before = len(self.archives())
        (self.home / P161_REQUIRED[1]).unlink()
        self.assertNotEqual(self.run_backup()[0], 0)
        self.assertEqual(len(self.archives()), before)

    def test_commerce_core_is_mandatory_and_private_tree_is_optional(self):
        commerce = (
            'jeff_repo/scripts/run_backup_guarded.py',
            '.hermes/plugins/jeff-reasoning/jeff_policy.py',
            '.hermes/scripts/jeff_inventory.py',
            'jeff_repo/commerce/nightly.py',
            'jeff_repo/commerce/freelancer_feed.py',
            'jeff_repo/commerce/quote/teklif-taslagi.js',
            'jeff_repo/commerce/quote/maliyet.js',
        )
        self.assertEqual(len(jb.CORE_SOURCE_PATHS), len(set(jb.CORE_SOURCE_PATHS)))
        for name in commerce:
            self.assertIn(name, jb.CORE_SOURCE_PATHS)
        self.assertIn(self.home / 'jeff-commerce', jb.trees(self.home))
        self.assertEqual(self.run_backup()[0], 0)          # absent private tree is not an error
        draft = self.home / 'jeff-commerce/drafts/teklif.txt'
        draft.parent.mkdir(parents=True)
        draft.write_text('private draft')
        self.assertEqual(self.run_backup()[0], 0)
        names = self.names()
        for name in commerce:
            self.assertIn(self.prefix + '/' + name, names)
        self.assertIn(self.prefix + '/jeff-commerce/drafts/teklif.txt', names)
        (self.home / commerce[-1]).unlink()
        self.assertNotEqual(self.run_backup()[0], 0)

    def test_memory_and_soul_files_are_required_data(self):
        for name in REQUIRED_MEMORY:
            self.assertIn(name, jb.REQUIRED_DATA_PATHS)
            self.assertNotIn(name, jb.CORE_SOURCE_PATHS)
        self.assertEqual(self.run_backup()[0], 0)
        names = self.names()
        for name in REQUIRED_MEMORY:
            self.assertEqual(names.count(self.prefix + '/' + name), 1, name)
        (self.home / '.hermes/memories/MEMORY.md').unlink()
        self.assertNotEqual(self.run_backup()[0], 0)

    def test_p161_package_inventory_uses_the_runtime_venv(self):
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd)
            return SimpleNamespace(stdout='pkg==1\n' if 'p161' in ' '.join(cmd).lower() else '')

        inventory = jb.package_inventory(self.home, runner=fake)
        self.assertIn('etc/p161-runtime-packages.json', inventory)
        expected = 'P161-v1.0.3/runtime/.venv/bin/python'
        self.assertTrue(any(expected in ' '.join(cmd).replace('\\', '/') for cmd in calls))

    def test_keep_zero_disables_pruning(self):
        base = time.time()
        for i in range(4):
            self.assertEqual(self.run_backup(keep=0, now=lambda i=i: base + i * 100)[0], 0)
        self.assertEqual(len(self.archives()), 4)

    def test_retention_never_unlinks_pre_existing_archives(self):
        fixed = 1_700_000_000
        self.assertEqual(self.run_backup(keep=3, now=lambda: fixed)[0], 0)
        original = self.archives()[0]
        payload = original.read_bytes()
        self.assertEqual(self.run_backup(keep=3, now=lambda: fixed + 60)[0], 0)
        self.assertTrue(original.exists())
        self.assertEqual(original.read_bytes(), payload)
        self.assertEqual(len(self.archives()), 2)

    def test_timestamp_collision_never_overwrites_a_backup(self):
        fixed = 1_700_000_000
        self.assertEqual(self.run_backup(now=lambda: fixed)[0], 0)
        original = self.archives()[0]
        payload = original.read_bytes()
        before = set(self.archives())
        code, logs = self.run_backup(now=lambda: fixed)
        self.assertEqual(code, 1)
        self.assertEqual(set(self.archives()), before)
        self.assertEqual(original.read_bytes(), payload)
        self.assertTrue(any('refusing to overwrite' in line for line in logs))

    def test_drill_fails_closed_on_snapshot_failure(self):
        (self.home / '.hermes/profiles/critic/state.db').write_bytes(b'not a database' * 20)
        code, _ = self.run_backup()
        self.assertEqual(code, 3)
        logs = []
        self.assertEqual(jb.verify_latest(self.dest, self.home, log=logs.append), 1)
        self.assertTrue(any('snapshot failed' in line for line in logs))


if __name__ == '__main__':
    unittest.main()
