import json
import unittest
from PIL import Image
import de_display


class DisplayTests(unittest.TestCase):
    def test_primary_on_right(self):
        text = "HDMI-1 connected 1920x1080+0+0\nDP-1 connected primary 2560x1440+1920+0"
        self.assertEqual(de_display.xrandr_primary(text), (1920, 0, 2560, 1440))

    def test_crop_primary_from_desktop(self):
        outputs = [{"connected": True, "enabled": True, "priority": 2,
                    "pos": {"x": -4, "y": 0}, "size": {"width": 4, "height": 2}},
                   {"connected": True, "enabled": True, "priority": 1,
                    "pos": {"x": 0, "y": 0}, "size": {"width": 2, "height": 2}}]
        picture = Image.new("RGB", (6, 2), "red")
        picture.paste("blue", (4, 0, 6, 2))
        primary = de_display.crop_primary(picture, de_display.kscreen_layout(json.dumps({"outputs": outputs})))
        self.assertEqual(primary.size, (2, 2))
        self.assertEqual(primary.getpixel((0, 0)), (0, 0, 255))
