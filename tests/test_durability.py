import importlib.util
import concurrent.futures
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('archive_commit_test', Path(__file__).resolve().parents[1] / 'screens/durability.py')
durability = importlib.util.module_from_spec(spec)
spec.loader.exec_module(durability)


class DurabilityTests(unittest.TestCase):
    def test_parallel_acknowledgements_share_a_successful_flush(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(durability, 'flush') as flush:
            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as workers:
                list(workers.map(lambda _: durability.commit(directory), range(16)))
            self.assertGreaterEqual(flush.call_count, 1)
            self.assertLess(flush.call_count, 16)

    def test_failed_flush_is_never_acknowledged_and_next_batch_can_recover(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(durability, 'flush', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    durability.commit(directory)
            with patch.object(durability, 'flush'):
                durability.commit(directory)
