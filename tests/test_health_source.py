from pathlib import Path
import subprocess
import tempfile
import unittest


class HealthSourceTests(unittest.TestCase):
    def test_health_restores_modified_source_before_using_it_for_repair(self):
        source = (Path(__file__).resolve().parents[1] / 'bin/de-health').read_text()
        start = source.index('if ! git -c safe.directory=')
        finish = source.index('for definition in "$repo"/systemd/de-*;', start)
        block = source[start:finish]
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            def git(*args):
                subprocess.run(['git', '-C', directory, *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git('init')
            for name in ('bin', 'pylib', 'systemd'):
                (repo / name).mkdir()
                (repo / name / 'original').write_text('trusted')
            for name in ('setup.sh', 'resetup.sh', 'delete.sh'):
                (repo / name).write_text('trusted')
            git('add', '.')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', '-c', 'commit.gpgsign=false',
                'commit', '-m', 'test: создан эталон проверки')
            (repo / 'bin/original').write_text('modified')
            subprocess.run(['/bin/sh', '-c', 'repo="$1"; events=""; repair=0\n' + block + '\n[ "$repair" = 1 ]',
                            'sh', directory], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual((repo / 'bin/original').read_text(), 'trusted')
