"""Private durable queue tests with synthetic batches only."""
import importlib
from pathlib import Path
import stat
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

package = sys.modules.setdefault('penny_p7_tests', types.ModuleType('penny_p7_tests'))
package.__path__ = [str(Path(__file__).resolve().parents[1])]


def batch(identifier='b1', session='s1', length=1):
    return {'batchId': identifier, 'sessionId': session, 'projectKey': 'chat://hermes/' + session,
            'accountTag': None, 'messages': [{'role': 'user', 'content': 'x' * length, 'timestamp': 1}],
            'attempts': 0}


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module('penny_p7_tests.penny_outbox')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.box = self.module.Outbox(self.temp.name)
        self.directory = Path(self.temp.name) / 'penny' / 'outbox'

    def test_roundtrip_restart_permissions_size_and_remove(self):
        self.box.append(batch())
        self.assertTrue(self.module.Outbox(self.temp.name).oldest() == batch())
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        files = list(self.directory.iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        self.assertEqual(self.box.size_bytes(), files[0].stat().st_size)
        self.box.remove('b1')
        self.box.remove('missing')
        self.assertIsNone(self.box.oldest())

    def test_filename_order_same_millisecond_and_clock_rollback(self):
        with patch.object(self.module.time, 'time', return_value=1000):
            self.box.append(batch('z'))
            self.box.append(batch('a'))
        with patch.object(self.module.time, 'time', return_value=1):
            self.module.Outbox(self.temp.name).append(batch('third'))
        self.assertEqual(self.box.oldest()['batchId'], 'z')
        self.box.remove('z')
        self.assertEqual(self.box.oldest()['batchId'], 'a')
        self.box.remove('a')
        self.assertEqual(self.box.oldest()['batchId'], 'third')

    def test_duplicate_append_updates_without_duplicate_file(self):
        self.box.append(batch())
        revised = batch()
        revised['attempts'] = 2
        self.box.append(revised)
        self.assertEqual(len(list(self.directory.glob('*.json'))), 1)
        self.assertEqual(self.box.oldest()['attempts'], 2)

    def test_cap_drops_oldest_and_returns_count(self):
        for identifier in ('first', 'second', 'third'):
            self.box.append(batch(identifier))
        latest_size = sorted(self.directory.glob('*.json'))[-1].stat().st_size
        self.assertEqual(self.box.drop_oldest_until(latest_size), 2)
        self.assertEqual(self.box.oldest()['batchId'], 'third')
        self.assertEqual(self.box.drop_oldest_until(latest_size), 0)
        self.assertEqual(self.box.drop_oldest_until(0), 1)

    def test_append_enforces_default_cap_and_logs_only_count(self):
        with self.assertLogs(self.module.__name__, level='WARNING') as logs:
            self.assertEqual(self.box.append(batch(length=5_000_000)), 1)
        self.assertIsNone(self.box.oldest())
        self.assertTrue(logs.records[0].getMessage() == 'outbox cap reached, dropped=1')

    def test_drop_session_preserves_other_sessions(self):
        self.box.append(batch('first', 's1'))
        self.box.append(batch('second', 's2'))
        self.box.append(batch('third', 's1'))
        self.box.drop_session('s1')
        self.assertEqual(self.box.oldest()['batchId'], 'second')
        self.assertEqual(len(list(self.directory.glob('*.json'))), 1)

    def test_corrupt_files_skipped_and_counted_once(self):
        for index, data in enumerate(('invalid', '[]', '{}')):
            (self.directory / f'00000000000000000000-{index}-broken.json').write_text(data)
        self.box.append(batch())
        self.assertTrue(self.box.oldest() == batch())
        self.assertEqual(self.box.corrupt_count, 3)
        self.box.oldest()
        self.assertEqual(self.box.corrupt_count, 3)

    def test_atomic_failure_preserves_previous_batch_and_cleans_temp(self):
        self.box.append(batch())
        with patch.object(self.module.os, 'replace', side_effect=OSError('synthetic')):
            with self.assertRaises(OSError):
                self.box.append(batch(length=2))
        self.assertTrue(self.box.oldest() == batch())
        self.assertEqual(len(list(self.directory.iterdir())), 1)
