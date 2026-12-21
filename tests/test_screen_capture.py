from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import os
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image


class ScreenCaptureTests(unittest.TestCase):
    def test_static_archive_keeps_elapsed_time(self):
        with tempfile.TemporaryDirectory() as work:
            common = SimpleNamespace(RUN_DIR=work, STATE_DIR=work, setting=lambda _key, default="": default,
                                     computer=lambda: "test")
            script = Path(__file__).resolve().parents[1] / "bin" / "de-screen"
            spec = spec_from_loader("screen_archive_test", SourceFileLoader("screen_archive_test", str(script)))
            screen = module_from_spec(spec)
            with patch.dict(sys.modules, {"de_common": common}):
                spec.loader.exec_module(screen)
            screen.LIVE_SIZE = screen.STORE_SIZE = (64, 64)
            stamps = iter(range(1000, 1061, 2))
            now = [1000]
            saved = []
            picture = Image.new("RGB", (64, 64), "red")
            worker = screen.Senders()

            class CaptureFeed:
                def __enter__(self): return self
                def __exit__(self, *_): return False
                def notify_all(self): pass
                def wait_for(self, _predicate):
                    now[0] = next(stamps)
                    worker.archive_picture = (("session/test", 1000), "test", picture, 1000, now[0])

            def remember(body, _frame):
                saved.append(json.loads(body.split(b"\n", 1)[0]))
                return True, True

            worker.archive_capture_ready = CaptureFeed()
            with patch.object(screen, "time", SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0])), \
                    patch.object(screen, "screen_enabled", return_value=True), \
                    patch.object(screen, "remember", side_effect=remember), \
                    patch.object(screen.de_archive_health, "mark_capture"):
                with self.assertRaises(StopIteration):
                    worker.build_archive()
            self.assertEqual([record["time"] for record in saved], list(range(1000, 1061, 10)))
            self.assertTrue(saved[0]["keyframe"])
            self.assertTrue(all(not record["pieces"] for record in saved[1:]))

    def test_slow_encoder_preserves_every_accepted_capture(self):
        with tempfile.TemporaryDirectory() as work:
            common = SimpleNamespace(RUN_DIR=work, STATE_DIR=work,
                                     setting=lambda _key, default="": default, computer=lambda: "test")
            script = Path(__file__).resolve().parents[1] / "bin/de-screen"
            spec = spec_from_loader("screen_load_test", SourceFileLoader("screen_load_test", str(script)))
            screen = module_from_spec(spec)
            with patch.dict(sys.modules, {"de_common": common}):
                spec.loader.exec_module(screen)
            screen.STORE_SIZE = (64, 64)
            worker = screen.Senders()
            saved = []
            def remember(body, number):
                saved.append(number)
                time.sleep(.002)
                if len(saved) == 40:
                    raise StopIteration()
                return True, True
            def encode():
                try:
                    worker.build_archive()
                except StopIteration:
                    pass
            with patch.object(screen, "screen_enabled", return_value=True), \
                    patch.object(screen, "remember", side_effect=remember), \
                    patch.object(screen.de_archive_health, "mark_capture"):
                thread = threading.Thread(target=encode, daemon=True)
                thread.start()
                for number in range(40):
                    picture = Image.new("RGB", (64, 64), (number * 5, 0, 0))
                    worker.publish_archive(('session/test', 1000), 'test', picture, 1000)
                thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(saved), 40)
            self.assertEqual(saved, list(range(saved[0], saved[0] + 40)))

    def test_durable_queue_tracks_bytes_and_drops_only_at_capacity(self):
        with tempfile.TemporaryDirectory() as work:
            common = SimpleNamespace(RUN_DIR=work, STATE_DIR=work, setting=lambda _key, default="": default,
                                     computer=lambda: "test")
            script = Path(__file__).resolve().parents[1] / "bin" / "de-screen"
            spec = spec_from_loader("screen_queue_test", SourceFileLoader("screen_queue_test", str(script)))
            screen = module_from_spec(spec)
            with patch.dict(sys.modules, {"de_common": common}):
                spec.loader.exec_module(screen)
            screen.QUEUE_LIMIT = 100
            screen.QUEUE_MIN_FREE = 0
            with patch.object(screen, "log"), patch.object(screen.de_archive_health, "mark_upload"):
                self.assertEqual(screen.remember(b"a" * 60, 1), (True, True))
                self.assertEqual(screen.remember(b"b" * 60, 2), (True, False))
                files = screen.queue_files()
                self.assertEqual(len(files), 1)
                self.assertEqual(Path(files[0]).read_bytes(), b"b" * 60)
                self.assertEqual(screen.QUEUE_BYTES, 60)
                screen.acknowledge_frame(files[0])
                self.assertEqual(screen.QUEUE_BYTES, 0)
                self.assertEqual(screen.queue_files(), [])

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
