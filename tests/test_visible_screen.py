import io
import struct
import unittest
from unittest.mock import patch
from PIL import Image

import sys
from types import SimpleNamespace
with patch.dict(sys.modules, {"de_common": SimpleNamespace(read_file=lambda _path: "", screen_session=lambda: None)}):
    import de_visible_screen as visible


class VisibleScreenTests(unittest.TestCase):
    def test_console_does_not_reuse_hidden_desktop(self):
        with patch.object(visible.de_common, 'screen_session', return_value=None), \
                patch.object(visible, 'active_vt', return_value='tty4'):
            session = visible.session()
            self.assertEqual(session['Id'], 'tty4')
            self.assertTrue(visible.is_current(session))
        with patch.object(visible, 'active_vt', return_value='tty2'):
            self.assertFalse(visible.is_current(session))

    def test_text_console_uses_kernel_mode_without_logind_subprocesses(self):
        with patch.object(visible, 'active_vt', return_value='tty4'), \
                patch.object(visible, 'text_mode', return_value=True), \
                patch.object(visible.de_common, 'screen_session') as logind:
            session = visible.session()
            self.assertTrue(visible.is_current(session))
            logind.assert_not_called()

    def test_graphical_greeter_is_a_valid_capture_target(self):
        greeter = {'Id': 'c1', 'Type': 'x11', 'Class': 'greeter'}
        with patch.object(visible.de_common, 'screen_session', return_value=greeter):
            self.assertEqual(visible.session(), greeter)

    def test_framebuffer_honors_stride_and_visible_offset(self):
        variable = bytearray(160)
        struct.pack_into('7I', variable, 0, 1, 1, 2, 2, 1, 1, 32)
        struct.pack_into('9I', variable, 32, 16, 8, 0, 8, 8, 0, 0, 8, 0)
        fixed = bytearray(80)
        struct.pack_into('I', fixed, 48 if struct.calcsize('P') == 8 else 44, 12)
        source = io.BytesIO(bytes(12) + b'\x00\x00\x00\x00\x03\x02\x01\x00' + bytes(4))
        source.fileno = lambda: 3
        with patch('builtins.open', return_value=source), \
                patch.object(visible.fcntl, 'ioctl', side_effect=[bytes(variable), bytes(fixed)]):
            picture = visible.framebuffer()
        self.assertEqual(picture.size, (1, 1))
        self.assertEqual(picture.getpixel((0, 0)), (1, 2, 3))

    def test_unavailable_framebuffer_never_fabricates_a_frame(self):
        with patch('builtins.open', side_effect=OSError('not supported')):
            self.assertIsNone(visible.framebuffer())
