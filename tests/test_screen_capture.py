from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import os
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image


class ScreenCaptureTests(unittest.TestCase):
    def test_wayland_reuses_cache_without_reusing_stale_screenshots(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            caps = root / "screen" / "captures"
            caps.mkdir(parents=True)
            calls = []

            def capture(command, _timeout, env):
                if command[-1] == "-j":
                    return 0, json.dumps({"outputs": [{"connected": True, "enabled": True, "priority": 1,
                                                       "pos": {"x": 0, "y": 0}, "size": {"width": 16, "height": 16}}]})
                target = Path(command[-1])
                self.assertFalse(target.exists())
                self.assertIn(caps, Path(env["XDG_CACHE_HOME"]).parents)
                calls.append((target, env["XDG_CACHE_HOME"]))
                if len(calls) == 1:
                    Image.new("RGB", (16, 16), "red").save(target)
                    return 0, ""
                return 1, ""

            common = SimpleNamespace(RUN_DIR=str(root), STATE_DIR=str(root), setting=lambda _key, default="": default,
                                     computer=lambda: "test", user_env=lambda *_args, **_kw: {"WAYLAND_DISPLAY": "test"},
                                     session_env=lambda _entry, env: dict(env), run=capture)
            script = Path(__file__).resolve().parents[1] / "bin" / "de-screen"
            spec = spec_from_loader("screen_capture_test", SourceFileLoader("screen_capture_test", str(script)))
            screen = module_from_spec(spec)
            entry = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())

            with patch.dict(sys.modules, {"de_common": common}), patch("pwd.getpwnam", return_value=entry), \
                    patch("shutil.which", return_value="/usr/bin/kscreen-doctor"):
                spec.loader.exec_module(screen)
                first = screen.grab_wayland("test", "login")
                self.assertEqual(first.getpixel((0, 0)), (255, 0, 0))
                self.assertIsNone(screen.grab_wayland("test", "login"))

            self.assertEqual(calls[0], calls[1])
            self.assertEqual(len({cache for _, cache in calls}), 1)
            self.assertFalse(list(caps.rglob("screen.*")))
