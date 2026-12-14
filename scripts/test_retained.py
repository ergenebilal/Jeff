"""Offsite retention: a client-verified copy stands on its own for nine days, but it is accepted
only when a server receipt for that exact retained archive agrees. A same-name receipt never
falls back, and no evidence is ever invented."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from scripts import system_watchdog as watchdog

NOW = 1_800_000_000
NAME = 'jeff-backup-20260104-030000.tar.gz'
NEWER = 'jeff-backup-20260111-030000.tar.gz'
METHOD = 'archive_core_crc_and_consistent_database_snapshots'


class RetainedOffsiteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.marker = self.dir / '.offsite-copy-ok'

    def archive(self, name=NAME, payload=b'retained archive'):
        path = self.dir / name
        path.write_bytes(payload)
        return path

    def receipt(self, archive_path, **overrides):
        data = {'version': 1, 'ok': True, 'verified_at': NOW,
                'archive': archive_path.name, 'archive_bytes': archive_path.stat().st_size,
                'archive_mtime_ns': archive_path.stat().st_mtime_ns,
                'archive_sha256': hashlib.sha256(archive_path.read_bytes()).hexdigest(),
                'core_sources': {}, 'method': METHOD, 'full_host_takeover_tested': False}
        data.update(overrides)
        return data

    def write_current(self, archive_path, **overrides):
        (self.dir / '.verified-backup.json').write_text(json.dumps(self.receipt(archive_path, **overrides)))

    def write_retained(self, archive_path, **overrides):
        path = self.dir / ('.' + archive_path.name + '.verified.json')
        path.write_text(json.dumps(self.receipt(archive_path, **overrides)))
        if os.name == 'posix':
            path.chmod(0o600)
        return path

    def write_marker(self, archive_path, days_old=1, **overrides):
        data = {'version': 1, 'client_hash_verified': True, 'archive': archive_path.name,
                'archive_sha256': hashlib.sha256(archive_path.read_bytes()).hexdigest(),
                'archive_bytes': archive_path.stat().st_size,
                'server_mtime_seconds': int(archive_path.stat().st_mtime),
                'verified_at': NOW - days_old * 86400}
        data.update(overrides)
        self.marker.write_text(json.dumps(data))

    def probe(self):
        return watchdog.marker_fresh(self.marker, now=lambda: NOW)()

    def test_retained_archive_authenticates_through_its_own_server_receipt(self):
        retained, newer = self.archive(), self.archive(NEWER, b'latest daily backup')
        # The daily receipt is unrelated and stale; only the retained receipt may bind this copy.
        self.write_current(newer, verified_at=NOW - 400 * 86400)
        self.write_retained(retained)
        self.write_marker(retained, days_old=8)
        self.assertTrue(self.probe()[0])

    def test_current_receipt_for_the_same_archive_passes_without_a_retained_receipt(self):
        retained = self.archive()
        self.write_current(retained)
        self.write_marker(retained)
        self.assertTrue(self.probe()[0])

    def test_client_copy_is_valid_for_nine_days(self):
        retained, newer = self.archive(), self.archive(NEWER)
        self.write_current(newer)
        self.write_retained(retained)
        self.write_marker(retained, days_old=10)
        self.assertFalse(self.probe()[0])
        self.write_marker(retained, days_old=9)
        self.assertTrue(self.probe()[0])

    def test_missing_retained_receipt_fails_closed(self):
        retained, newer = self.archive(), self.archive(NEWER)
        self.write_current(newer)
        self.write_marker(retained)
        self.assertFalse(self.probe()[0])

    def test_same_name_current_receipt_is_authoritative_without_fallback(self):
        retained = self.archive()
        self.write_retained(retained)   # a valid retained receipt exists, and must not be consulted
        self.write_marker(retained)
        for overrides in ({'archive_sha256': '0' * 64}, {'ok': False}, {'method': 'guessed'}):
            with self.subTest(**overrides):
                self.write_current(retained, **overrides)
                self.assertFalse(self.probe()[0])

    def test_absent_or_broken_current_receipt_never_falls_back(self):
        retained = self.archive()
        self.write_retained(retained)
        self.write_marker(retained)
        self.assertFalse(self.probe()[0])
        (self.dir / '.verified-backup.json').write_text('{not json')
        self.assertFalse(self.probe()[0])

    def test_retained_receipt_fields_must_match_the_server_output(self):
        retained, newer = self.archive(), self.archive(NEWER)
        self.write_current(newer)
        self.write_marker(retained)
        for overrides in ({'version': 2}, {'ok': False}, {'ok': 1}, {'archive': NEWER},
                          {'archive_bytes': retained.stat().st_size + 1},
                          {'archive_mtime_ns': retained.stat().st_mtime_ns + 1},
                          {'archive_sha256': '1' * 64}, {'method': 'archive_core_crc'}):
            with self.subTest(**overrides):
                self.write_retained(retained, **overrides)
                self.assertFalse(self.probe()[0])

    def test_retained_receipt_must_be_a_private_regular_file(self):
        retained, newer = self.archive(), self.archive(NEWER)
        self.write_current(newer)
        self.write_marker(retained)
        receipt = self.dir / ('.' + retained.name + '.verified.json')
        receipt.mkdir()
        self.assertFalse(self.probe()[0])       # a directory is not a receipt
        receipt.rmdir()
        self.write_retained(retained)
        if os.name == 'posix':
            receipt.chmod(0o644)
            self.assertFalse(self.probe()[0])   # group/other access breaks privacy
            receipt.chmod(0o600)
            self.assertTrue(self.probe()[0])
        receipt.unlink()
        elsewhere = self.dir / 'elsewhere'
        elsewhere.mkdir()
        copy = elsewhere / 'receipt.json'
        copy.write_text(json.dumps(self.receipt(retained)))
        try:
            os.symlink(copy, receipt)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable on this filesystem')
        self.assertFalse(self.probe()[0])       # a symlink is not the retained receipt itself

    def test_marker_must_be_an_actual_client_hash_check(self):
        retained, newer = self.archive(), self.archive(NEWER)
        self.write_current(newer)
        self.write_retained(retained)
        self.write_marker(retained, client_hash_verified=False)
        self.assertFalse(self.probe()[0])
        self.write_marker(retained, archive_bytes=retained.stat().st_size + 1)
        self.assertFalse(self.probe()[0])
        self.write_marker(retained, archive_sha256='2' * 64)
        self.assertFalse(self.probe()[0])
        self.write_marker(retained, server_mtime_seconds=int(retained.stat().st_mtime) + 5)
        self.assertFalse(self.probe()[0])

    def test_future_client_verification_is_not_fresh(self):
        retained, newer = self.archive(), self.archive(NEWER)
        self.write_current(newer)
        self.write_retained(retained)
        self.write_marker(retained, days_old=-1)
        self.assertFalse(self.probe()[0])


if __name__ == '__main__':
    unittest.main()
