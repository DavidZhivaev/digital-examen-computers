import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

common = SimpleNamespace(STATE_DIR='/tmp', RUN_DIR='/tmp', secret=lambda kind: 'device-secret',
                         setting=lambda name: 'https://school.test', computer=lambda: 'test',
                         read_file=lambda path: '', write_file=lambda path, text, **kw: Path(path).write_text(text),
                         run=lambda *a: (0, ''), log=lambda *a: None)
with patch.dict(sys.modules, {'de_common': common}):
    import de_diagnostics as diagnostics
    import de_integrity as integrity


class DiagnosticsTests(unittest.TestCase):
    def test_secrets_are_redacted_but_commands_remain_readable(self):
        value = diagnostics.redact('sudo systemctl stop de-agent; token=abc password="sensitive-value" device-secret https://u:p@school.test')
        self.assertIn('systemctl stop de-agent', value)
        for secret in ('abc', 'sensitive-value', 'device-secret', 'u:p'):
            self.assertNotIn(secret, value)

    def test_failed_recovery_notification_remains_pending_and_merges(self):
        with tempfile.TemporaryDirectory() as root, patch.object(common, 'STATE_DIR', root), \
                patch.object(common, 'send_json', side_effect=OSError('offline'), create=True):
            integrity.report_recovery(['de-agent.service'])
            integrity.report_recovery(['de-screen.service'])
            import json
            self.assertEqual(json.loads(Path(root, 'integrity-pending.json').read_text())['units'],
                             ['de-agent.service', 'de-screen.service'])
            with patch.object(common, 'send_json', return_value={'ok': True}):
                integrity.report_recovery([])
            self.assertFalse(Path(root, 'integrity-pending.json').exists())

    def test_frozen_guard_does_not_restore_or_report(self):
        with patch.dict(sys.modules, {'de_freeze': SimpleNamespace(frozen=lambda: True)}), \
                patch.object(common, 'run') as run:
            integrity.ensure_guard()
            run.assert_not_called()


class LogsAuthorizationTests(unittest.TestCase):
    def module(self):
        import importlib.util
        diagnostic = SimpleNamespace(collect=__import__('unittest.mock', fromlist=['Mock']).Mock(return_value='safe logs'))
        lesson = SimpleNamespace(mark_privileged=__import__('unittest.mock', fromlist=['Mock']).Mock())
        modules = {'de_common': common, 'de_diagnostics': diagnostic,
                   'de_freeze': SimpleNamespace(frozen=lambda: False), 'de_lesson_activity': lesson,
                   'de_integrity': SimpleNamespace(authorize_removal=__import__('unittest.mock', fromlist=['Mock']).Mock()),
                   'de_block_history': SimpleNamespace(), 'de_support': SimpleNamespace(), 'de_telegram': SimpleNamespace()}
        spec = importlib.util.spec_from_file_location('logs_control_test', Path(__file__).resolve().parents[1] / 'pylib/de_control.py')
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules):
            spec.loader.exec_module(module)
        return module, diagnostic, lesson

    def request(self):
        import io, struct
        return SimpleNamespace(request=SimpleNamespace(settimeout=lambda _: None,
                               getsockopt=lambda *a: struct.pack('3i', 1, 1000, 1000)),
                               rfile=io.BytesIO(b'{"action":"logs","token":"test"}\n'), wfile=io.BytesIO())

    def test_unauthorized_client_never_reads_logs(self):
        module, diagnostic, _ = self.module()
        request = self.request()
        with patch.object(module, 'urlopen', side_effect=OSError('403')):
            module.Control.handle(request)
        diagnostic.collect.assert_not_called()
        self.assertIn(b'error', request.wfile.getvalue())

    def test_authorized_logs_do_not_change_lesson_privileges(self):
        import io, json
        module, diagnostic, lesson = self.module()
        request = self.request()
        with patch.object(module.socket, 'gethostname', return_value='m1580-2-418-2'), \
                patch.object(module, 'urlopen', return_value=io.BytesIO(b'{"hostname":"m1580-2-418-2"}')):
            module.Control.handle(request)
        self.assertEqual(json.loads(request.wfile.getvalue())['logs'], 'safe logs')
        diagnostic.collect.assert_called_once()
        lesson.mark_privileged.assert_not_called()

    def test_removal_requires_site_authorization_before_audit(self):
        module, _, _ = self.module()
        request = self.request()
        import io
        request.rfile = io.BytesIO(b'{"action":"remove-authorize","token":"bad"}\n')
        with patch.object(module, 'urlopen', side_effect=OSError('403')):
            module.Control.handle(request)
        module.de_integrity.authorize_removal.assert_not_called()
        self.assertIn(b'error', request.wfile.getvalue())
