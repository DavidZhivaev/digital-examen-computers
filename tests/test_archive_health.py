import os
from pathlib import Path
import tempfile
import unittest
import sys
from types import SimpleNamespace
from unittest.mock import patch

common = SimpleNamespace(RUN_DIR="/tmp", STATE_DIR="/tmp", log=lambda *_: None,
                         run=lambda *_: None,
                         write_file=lambda path, value, **_: Path(path).write_text(value))
with patch.dict(sys.modules, {"de_common": common}):
    import de_archive_health as health


class ArchiveHealthTests(unittest.TestCase):
    def test_capture_stall_restarts_but_disabled_capture_does_not(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(health, 'CAPTURE', str(Path(tmp) / 'capture')), \
                patch.object(health, 'UPLOAD', str(Path(tmp) / 'upload')), \
                patch.object(health, 'QUEUE', tmp), patch.object(health.de_common, 'run') as run, \
                patch.object(health.de_common, 'log'):
            watch = health.ArchiveWatchdog()
            self.assertEqual(watch.check('session', True, 1000)['archive_stale'], 0)
            self.assertEqual(watch.check('session', True, 1060)['archive_stale'], 1)
            run.assert_called_once()
            watch.check('session', True, 1070)
            self.assertEqual(run.call_count, 1)
            health.mark_capture('session')
            os.utime(health.CAPTURE, (1070, 1070))
            self.assertEqual(watch.check('session', True, 1080)['archive_stale'], 0)
            watch.check('session', False, 1200)
            self.assertEqual(run.call_count, 1)

    def test_upload_restarts_only_if_receiver_remains_reachable(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(health, 'CAPTURE', str(Path(tmp) / 'capture')), \
                patch.object(health, 'UPLOAD', str(Path(tmp) / 'upload')), \
                patch.object(health, 'QUEUE', tmp), patch.object(health.de_common, 'run') as run, \
                patch.object(health.de_common, 'log'):
            Path(tmp, '0001.frame').write_bytes(b'test')
            watch = health.ArchiveWatchdog()
            watch.check(None, True, 1000)
            self.assertEqual(watch.check(None, True, 1120)['archive_stale'], 1)
            run.assert_not_called()
            watch.confirmed_server(1120)
            watch.check(None, True, 1121)
            run.assert_called_once()
            health.mark_upload()
            os.utime(health.UPLOAD, (1121, 1121))
            self.assertEqual(watch.check(None, True, 1122)['archive_stale'], 0)
