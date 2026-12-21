import concurrent.futures
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / 'screens'))
spec = importlib.util.spec_from_file_location('archive_receiver_test', root / 'screens/receiver.py')
receiver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receiver)


def header(number, computer='test'):
    return {'computer': computer, 'login': 'student', 'time': 1797850000 + number,
            'session_start': 1797850000, 'frame': number, 'size': [64, 64],
            'grid': [4, 4], 'tile': 16, 'keyframe': True, 'pieces': [[-1, 0, 0, 4]]}


class ReceiverStorageTests(unittest.TestCase):
    def test_concurrent_retries_are_idempotent_and_committed(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(receiver, 'DATA_DIR', directory):
            with concurrent.futures.ThreadPoolExecutor(max_workers=12) as workers:
                list(workers.map(lambda number: receiver.store_frame(header(number), [b'data']),
                                 [number for number in range(1, 51) for _ in range(3)]))
            folders = list(Path(directory).glob('*/*/*'))
            self.assertEqual(len(folders), 1)
            record = json.loads((folders[0] / 'record.json').read_text())
            self.assertEqual((record['frames'], record['bytes'], record['seconds']), (50, 200, 50))
            self.assertEqual(len(list(folders[0].glob('*/meta.json'))), 50)
            self.assertFalse(list(folders[0].glob('.frame-*')))
            for meta in folders[0].glob('*/meta.json'):
                self.assertEqual((meta.parent / 'full.webp').read_bytes(), b'data')

    def test_write_failure_is_not_published_and_retry_repairs_missing_index(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(receiver, 'DATA_DIR', directory):
            with patch.object(receiver, 'write_json', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    receiver.store_frame(header(1), [b'data'])
            self.assertFalse(list(Path(directory).glob('*/*/*/*/meta.json')))
            receiver.store_frame(header(1), [b'data'])
            record_file = next(Path(directory).glob('*/*/*/record.json'))
            record_file.unlink()
            receiver.store_frame(header(1), [b'data'])
            self.assertEqual(json.loads(record_file.read_text())['frames'], 1)
