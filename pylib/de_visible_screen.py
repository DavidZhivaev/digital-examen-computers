import fcntl
import os
import re
import struct

import de_common


def active_vt():
    value = de_common.read_file('/sys/class/tty/tty0/active')
    return value if re.fullmatch(r'tty[1-9][0-9]*', value) else ''


def text_mode(vt):
    try:
        descriptor = os.open('/dev/' + vt, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            return struct.unpack('I', fcntl.ioctl(descriptor, 0x4B3B, bytes(4)))[0] == 0
        finally:
            os.close(descriptor)
    except OSError:
        return None


def session():
    vt = active_vt()
    text = text_mode(vt) if vt else None
    if text is not True:
        graphical = de_common.screen_session()
        if graphical is not None:
            return graphical
    if not vt:
        return None
    return {'Id': vt, 'Name': '_console', 'Type': 'console', 'Seat': 'seat0',
            'VTNr': vt[3:], 'ConsoleText': text is True}


def is_current(values):
    if values.get('Type') == 'console':
        if active_vt() != values['Id']:
            return False
        if values.get('ConsoleText'):
            return text_mode(values['Id']) is True
        return de_common.screen_session() is None
    return None


def framebuffer(path='/dev/fb0'):
    from PIL import Image
    try:
        with open(path, 'rb', buffering=0) as source:
            variable = fcntl.ioctl(source.fileno(), 0x4600, bytes(160))
            fixed = fcntl.ioctl(source.fileno(), 0x4602, bytes(80))
            width, height, virtual_width, virtual_height, x, y, bits = struct.unpack_from('7I', variable)
            red, red_bits, red_reverse, green, green_bits, green_reverse, blue, blue_bits, blue_reverse = struct.unpack_from('9I', variable, 32)
            stride = struct.unpack_from('I', fixed, 48 if struct.calcsize('P') == 8 else 44)[0]
            if not (0 < width <= 8192 and 0 < height <= 4320 and bits in (16, 24, 32)):
                return None
            pixel_size = bits // 8
            if (red_reverse or green_reverse or blue_reverse or width + x > virtual_width
                    or height + y > virtual_height or stride < (x + width) * pixel_size
                    or stride * height > 128 * 1024 * 1024):
                return None
            modes = {(32, 16, 8, 0, 8, 8, 8): 'BGRX', (32, 0, 8, 16, 8, 8, 8): 'RGBX',
                     (24, 16, 8, 0, 8, 8, 8): 'BGR', (24, 0, 8, 16, 8, 8, 8): 'RGB',
                     (16, 11, 5, 0, 5, 6, 5): 'BGR;16'}
            mode = modes.get((bits, red, green, blue, red_bits, green_bits, blue_bits))
            if mode is None:
                return None
            source.seek(y * stride)
            data = source.read(height * stride)
            if len(data) != height * stride:
                return None
            picture = Image.frombytes('RGB', (virtual_width, height), data, 'raw', mode, stride)
            return picture.crop((x, 0, x + width, height))
    except (OSError, ValueError, struct.error):
        return None
