from contextlib import redirect_stdout
import io
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch


class CliStatusTests(unittest.TestCase):
    def test_teacher_computer_zero_is_a_valid_status_target(self):
        scope = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'bin/de'))
        main = scope['main']
        lookup = Mock(return_value={'name': 'm1580-2-418-0', 'online': True, 'last_seen': 'now'})
        output = io.StringIO()
        with patch.dict(main.__globals__, {'computer': lookup}), \
                patch.object(main.__globals__['sys'], 'argv', ['de', 'status']), \
                patch.object(main.__globals__['socket'], 'gethostname', return_value='m1580-2-418-0'), \
                patch.object(main.__globals__['subprocess'], 'call'), redirect_stdout(output):
            main()
        lookup.assert_called_once_with('m1580-2-418-0')
        self.assertIn('m1580-2-418-0', output.getvalue())
