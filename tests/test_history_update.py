import ast
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1] / 'bin/de-update'


def git(root, *args, data=None):
    return subprocess.check_output(['git', '-C', str(root), *args], input=data, stderr=subprocess.DEVNULL).decode().strip()


class HistoryUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.origin = self.root / 'origin'
        self.origin.mkdir()
        git(self.origin, 'init', '-b', 'main')
        git(self.origin, 'config', 'user.name', 'Проверка')
        git(self.origin, 'config', 'user.email', 'test@example.invalid')
        (self.origin / 'file').write_text('original')
        git(self.origin, 'add', '.')
        git(self.origin, 'commit', '-m', 'test: исходная версия')
        self.old = git(self.origin, 'rev-parse', 'HEAD')
        self.checkout = self.root / 'checkout'
        git(self.root, 'clone', str(self.origin), str(self.checkout))
        self.applied = self.root / 'installed-revision'
        self.applied.write_text(self.old + '\n')
        self.setup_calls = []
        source = SOURCE.read_text().split('if len(sys.argv) == 3')[0]
        source = source.replace('"/etc/digital-examen/computers.conf"', repr(str(self.root / 'absent.conf')))
        source = source.replace('"/var/lib/digital-examen/installed-revision"', repr(str(self.applied)))
        self.migrations = SimpleNamespace(initialize=Mock(), apply=Mock())
        modules = {'de_common': SimpleNamespace(RUN_DIR=str(self.root)), 'de_freeze': SimpleNamespace(frozen=lambda: False), 'de_migrations': self.migrations}
        self.ns = {}
        with patch.dict(sys.modules, modules):
            exec(compile(source, str(SOURCE), 'exec'), self.ns)
        self.ns['REPO_DIR'] = str(self.checkout)
        self.ns['LOG'] = str(self.root / 'update.log')
        self.ns['installation_exists'] = lambda: True
        self.ns['fetch_latest'] = lambda: self.ns['run'](['git', 'fetch', '--quiet', 'origin', 'main'])
        original_run = subprocess.run
        def run(command, **kwargs):
            if command[:1] == ['/bin/sh']:
                self.setup_calls.append(command)
                return SimpleNamespace(returncode=0)
            return original_run(command, **kwargs)
        patcher = patch('subprocess.run', side_effect=run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def rewrite(self, same=True, descendant=False):
        if not same:
            (self.origin / 'file').write_text('unrelated')
            git(self.origin, 'add', '.')
            git(self.origin, 'commit', '-m', 'test: другое содержимое')
        tree = git(self.origin, 'rev-parse', 'HEAD^{tree}')
        new = git(self.origin, 'commit-tree', tree, data='test: новая история\n'.encode())
        git(self.origin, 'update-ref', 'refs/heads/main', new)
        if descendant:
            git(self.origin, 'reset', '--hard', new)
            (self.origin / 'file').write_text('actual fix')
            git(self.origin, 'add', '.')
            git(self.origin, 'commit', '-m', 'fix: исправлен захват экрана')
        return git(self.origin, 'rev-parse', 'main')

    def test_loginctl_skips_directory_stub(self):
        import shutil
        code = (SOURCE.parent.parent / 'pylib/de_common.py').read_text()
        tree = ast.parse(code)
        function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'loginctl')
        ns = {'os': os, 'shutil': shutil}
        exec(compile(ast.Module(body=[function], type_ignores=[]), '<loginctl>', 'exec'), ns)
        with patch.object(shutil, 'which', return_value='/usr/bin/loginctl'), patch.object(os.path, 'isfile', side_effect=lambda p: p == '/bin/loginctl'), patch.object(os, 'access', return_value=True):
            self.assertEqual(ns['loginctl'](), '/bin/loginctl')

    def test_metadata_rewrite_does_not_install_or_migrate(self):
        target = self.rewrite()
        self.assertEqual(self.ns['main'](), 0)
        self.assertEqual(self.applied.read_text().strip(), target)
        self.assertEqual(git(self.checkout, 'rev-parse', 'HEAD'), target)
        self.assertEqual(self.setup_calls, [])
        self.migrations.apply.assert_not_called()

    def test_real_fix_after_rewrite_installs_once(self):
        target = self.rewrite(descendant=True)
        self.assertEqual(self.ns['main'](), 0)
        self.assertEqual(len(self.setup_calls), 1)
        self.assertEqual(self.applied.read_text().strip(), target)

    def test_unrelated_history_is_rejected(self):
        self.rewrite(same=False)
        self.assertEqual(self.ns['main'](), 1)
        self.assertEqual(git(self.checkout, 'rev-parse', 'HEAD'), self.old)
        self.assertEqual(self.setup_calls, [])

    def test_missing_installation_is_repaired(self):
        self.rewrite()
        self.ns['installation_exists'] = lambda: False
        self.assertEqual(self.ns['main'](), 0)
        self.assertEqual(len(self.setup_calls), 1)


if __name__ == '__main__':
    unittest.main()
