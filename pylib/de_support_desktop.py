"""Desktop-side confirmation, native capture, and input. Runs as the local user."""
import ctypes
import json
import math
import os
import re
import secrets
import select
import struct
import subprocess
import sys
import threading
import time

import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
from PyQt5 import QtCore, QtGui, QtWidgets

import de_display

PORTAL = "org.freedesktop.portal.Desktop"
REMOTE = "org.freedesktop.portal.RemoteDesktop"
SCREEN = "org.freedesktop.portal.ScreenCast"
MAX_FRAME = 4 * 1024 * 1024
# Raising the cap can overload classroom links and delay remote input.
FRAME_RATE = 5
FRAME_INTERVAL = 1 / FRAME_RATE
AUD = re.compile(rb"\x00\x00\x01\x09")
IDR = re.compile(rb"\x00\x00\x01[\x05\x25\x45\x65]")


def screen_size(width, height):
    scale = min(1, 1280 / width, 720 / height)
    return max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)


def h264_available(backend):
    try:
        if isinstance(backend, PortalInput):
            return all(subprocess.run(
                ["/usr/bin/gst-inspect-1.0", plugin], stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=3,
            ).returncode == 0 for plugin in ("x264enc", "h264parse"))
        return bool(re.search(rb"\blibx264\b", subprocess.check_output(
            ["/usr/bin/ffmpeg", "-hide_banner", "-encoders"], stderr=subprocess.DEVNULL, timeout=3,
        )))
    except (OSError, subprocess.SubprocessError):
        return False

EMPTY_OPTIONS = dbus.Dictionary({}, signature="sv")
OUTPUT = threading.Lock()
BUTTONS = (272, 274, 273, 275, 276)

KEYS = {
    "Escape": 1, "Minus": 12, "Equal": 13, "Backspace": 14, "Tab": 15,
    "BracketLeft": 26, "BracketRight": 27, "Enter": 28, "ControlLeft": 29,
    "Semicolon": 39, "Quote": 40, "Backquote": 41, "ShiftLeft": 42, "Backslash": 43,
    "Comma": 51, "Period": 52, "Slash": 53, "ShiftRight": 54, "NumpadMultiply": 55,
    "AltLeft": 56, "Space": 57, "CapsLock": 58, "NumLock": 69, "ScrollLock": 70,
    "NumpadSubtract": 74, "NumpadAdd": 78, "NumpadDecimal": 83, "IntlBackslash": 86,
    "F11": 87, "F12": 88, "NumpadEnter": 96, "ControlRight": 97, "NumpadDivide": 98,
    "PrintScreen": 99, "AltRight": 100, "Home": 102, "ArrowUp": 103, "PageUp": 104,
    "ArrowLeft": 105, "ArrowRight": 106, "End": 107, "ArrowDown": 108,
    "PageDown": 109, "Insert": 110, "Delete": 111, "Pause": 119,
    "MetaLeft": 125, "MetaRight": 126, "ContextMenu": 127,
    "AudioVolumeMute": 113, "AudioVolumeDown": 114, "AudioVolumeUp": 115,
    "MediaTrackNext": 163, "MediaPlayPause": 164, "MediaTrackPrevious": 165,
    "MediaStop": 166, "NumpadEqual": 117, "IntlRo": 89, "IntlYen": 124,
}
KEYS.update({"Digit" + char: code for code, char in enumerate("1234567890", 2)})
for start, row in ((16, "QWERTYUIOP"), (30, "ASDFGHJKL"), (44, "ZXCVBNM")):
    KEYS.update({"Key" + char: code for code, char in enumerate(row, start)})
KEYS.update({"F" + str(number): 58 + number for number in range(1, 11)})
KEYS.update({"F" + str(number): 170 + number for number in range(13, 25)})
KEYS.update({"Numpad" + str(number): code for number, code in enumerate((82, 79, 80, 81, 75, 76, 77, 71, 72, 73))})


def output(kind, data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    if len(data) > MAX_FRAME:
        return
    with OUTPUT:
        sys.stdout.buffer.write(struct.pack("!cI", kind, len(data)))
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


class PortalDenied(Exception):
    pass


class PortalInput:
    def __init__(self, bus, stopped):
        self.bus = bus
        obj = bus.get_object(PORTAL, "/org/freedesktop/portal/desktop", introspect=False)
        self.remote = dbus.Interface(obj, REMOTE)
        self.screen = dbus.Interface(obj, SCREEN)
        self.session = None
        self.fd = None
        try:
            session = self.request(self.remote.CreateSession, (),
                                   {"session_handle_token": "de_" + secrets.token_hex(8)})["session_handle"]
            self.session = dbus.ObjectPath(str(session))
            bus.add_signal_receiver(stopped, signal_name="Closed", dbus_interface="org.freedesktop.portal.Session",
                                    bus_name=PORTAL, path=self.session)
            self.request(self.remote.SelectDevices, (self.session,), {"types": dbus.UInt32(3)})
            self.request(self.screen.SelectSources, (self.session,), {
                "types": dbus.UInt32(1), "multiple": False, "cursor_mode": dbus.UInt32(2),
            })
            result = self.request(self.remote.Start, (self.session, ""), {})
            if int(result.get("devices", 0)) & 3 != 3 or len(result.get("streams", [])) != 1:
                raise PortalDenied()
            node, properties = result["streams"][0]
            self.node = dbus.UInt32(int(node))
            self.width, self.height = properties.get("logical_size", properties.get("size", (0, 0)))
            if min(self.width, self.height) <= 0:
                raise OSError("Missing monitor geometry")
            screens = QtGui.QGuiApplication.screens()
            primary = QtGui.QGuiApplication.primaryScreen()
            if len(screens) > 1 and primary is not None:
                geometry = primary.geometry()
                position = properties.get("position")
                if position is not None:
                    correct = tuple(position) == (geometry.x(), geometry.y())
                else:
                    dimensions = (geometry.width(), geometry.height())
                    correct = (tuple((self.width, self.height)) == dimensions
                               and sum((item.geometry().width(), item.geometry().height()) == dimensions for item in screens) == 1)
                if not correct:
                    raise PortalDenied()
            self.fd = self.screen.OpenPipeWireRemote(self.session, EMPTY_OPTIONS, timeout=5).take()
        except BaseException:
            self.close()
            raise

    def request(self, method, args, options):
        token = "de_" + secrets.token_hex(12)
        sender = self.bus.get_unique_name()[1:].replace(".", "_")
        path = "/org/freedesktop/portal/desktop/request/{}/{}".format(sender, token)
        options = dbus.Dictionary(dict(options, handle_token=token), signature="sv")
        loop = GLib.MainLoop()
        reply = []

        def response(code, values):
            reply.append((code, values))
            loop.quit()

        receiver = self.bus.add_signal_receiver(response, signal_name="Response",
                                                dbus_interface="org.freedesktop.portal.Request",
                                                bus_name=PORTAL, path=path)
        expiry = None
        timed_out = False

        def expire():
            nonlocal timed_out
            timed_out = True
            loop.quit()
            return False

        try:
            handle = method(*args, options, timeout=5)
            if handle != path:
                raise OSError("Unexpected request handle")
            if not reply:
                expiry = GLib.timeout_add_seconds(55, expire)
                loop.run()
            if not reply:
                dbus.Interface(self.bus.get_object(PORTAL, path, introspect=False),
                               "org.freedesktop.portal.Request").Close(ignore_reply=True)
                raise PortalDenied()
            code, values = reply[0]
            if code != 0:
                raise PortalDenied()
            return values
        finally:
            if expiry is not None and not timed_out:
                GLib.source_remove(expiry)
            receiver.remove()

    def capture(self, h264=False):
        width, height = screen_size(self.width, self.height)
        output_pipeline = [
            "x264enc", "pass=qual", "quantizer=24", "speed-preset=veryfast", "tune=zerolatency",
            "aud=true", "byte-stream=true", f"key-int-max={FRAME_RATE}", "option-string=scenecut=0", "!",
            "h264parse", "config-interval=-1", "!",
            "video/x-h264,stream-format=byte-stream,alignment=au,profile=constrained-baseline,level=(string)3.1",
        ] if h264 else ["jpegenc", "quality=82"]
        output_pipeline += ["!", "multipartmux", "boundary=de-help"]
        return subprocess.Popen([
            "/usr/bin/gst-launch-1.0", "-q", "pipewiresrc", "fd={}".format(self.fd),
            "path={}".format(self.node), "do-timestamp=true", "!", "queue",
            "leaky=downstream", "max-size-buffers=2", "!", "videorate", f"max-rate={FRAME_RATE}",
            "!", "videoscale", "!", "videoconvert", "!", f"video/x-raw,format=I420,width={width},height={height}", "!",
            *output_pipeline, "!", "fdsink", "fd=1", "sync=false",
        ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, pass_fds=(self.fd,))

    def move(self, x, y):
        self.remote.NotifyPointerMotionAbsolute(self.session, EMPTY_OPTIONS, self.node, x, y, ignore_reply=True)

    def key(self, code, down):
        self.remote.NotifyKeyboardKeycode(self.session, EMPTY_OPTIONS, dbus.Int32(code), dbus.UInt32(down), ignore_reply=True)

    def button(self, index, down):
        self.remote.NotifyPointerButton(self.session, EMPTY_OPTIONS, dbus.Int32(BUTTONS[index]), dbus.UInt32(down),
                                        ignore_reply=True)

    def wheel(self, dx, dy):
        for axis, delta in ((0, dy), (1, dx)):
            if delta:
                self.remote.NotifyPointerAxisDiscrete(self.session, EMPTY_OPTIONS, dbus.UInt32(axis), dbus.Int32(delta),
                                                      ignore_reply=True)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if self.session is not None:
            try:
                dbus.Interface(self.bus.get_object(PORTAL, self.session, introspect=False),
                               "org.freedesktop.portal.Session").Close(ignore_reply=True)
            except dbus.DBusException:
                pass
            self.session = None


class X11Input:
    def __init__(self):
        self.xlib = ctypes.CDLL("libX11.so.6")
        self.xtest = ctypes.CDLL("libXtst.so.6")
        display_t = ctypes.c_void_p
        self.xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.xlib.XOpenDisplay.restype = display_t
        self.display = self.xlib.XOpenDisplay(None)
        if not self.display:
            raise OSError("Cannot open X11 display")
        for name, args in (
            ("XDefaultScreen", []), ("XDisplayWidth", [ctypes.c_int]), ("XDisplayHeight", [ctypes.c_int]),
            ("XFlush", []), ("XCloseDisplay", []),
        ):
            getattr(self.xlib, name).argtypes = [display_t] + args
        for name, args in (
            ("XTestFakeMotionEvent", [ctypes.c_int, ctypes.c_int, ctypes.c_int]),
            ("XTestFakeKeyEvent", [ctypes.c_uint, ctypes.c_int]),
            ("XTestFakeButtonEvent", [ctypes.c_uint, ctypes.c_int]),
        ):
            getattr(self.xtest, name).argtypes = [display_t] + args + [ctypes.c_ulong]
        self.screen = self.xlib.XDefaultScreen(self.display)
        geometry = de_display.primary_x11()
        if geometry is None:
            self.close()
            raise OSError("Primary monitor unavailable")
        self.x, self.y, self.width, self.height = geometry

    def capture(self, h264=False):
        width, height = screen_size(self.width, self.height)
        encoder = [
            "-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.1", "-crf", "24",
            "-preset", "veryfast", "-tune", "zerolatency", "-pix_fmt", "yuv420p",
            "-g", str(FRAME_RATE), "-x264-params", "aud=1:repeat-headers=1:scenecut=0",
            "-f", "h264",
        ] if h264 else ["-q:v", "4", "-c:v", "mjpeg", "-f", "mpjpeg", "-boundary_tag", "de-help"]
        return subprocess.Popen([
            "/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "x11grab", "-framerate", str(FRAME_RATE),
            "-video_size", "{}x{}".format(self.width, self.height), "-i", f"{os.environ['DISPLAY']}+{self.x},{self.y}",
            "-an", "-vf", f"scale={width}:{height}", "-threads", "2", *encoder, "pipe:1",
        ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def move(self, x, y):
        self.xtest.XTestFakeMotionEvent(self.display, self.screen, self.x + int(x), self.y + int(y), 0)

    def key(self, code, down):
        self.xtest.XTestFakeKeyEvent(self.display, code + 8, down, 0)

    def button(self, index, down):
        self.xtest.XTestFakeButtonEvent(self.display, (1, 2, 3, 8, 9)[index], down, 0)

    def wheel(self, dx, dy):
        for delta, negative, positive in ((dx, 6, 7), (dy, 4, 5)):
            for _ in range(abs(delta)):
                button = positive if delta > 0 else negative
                self.xtest.XTestFakeButtonEvent(self.display, button, 1, 0)
                self.xtest.XTestFakeButtonEvent(self.display, button, 0, 0)

    def flush(self):
        self.xlib.XFlush(self.display)

    def close(self):
        self.xlib.XCloseDisplay(self.display)


def multipart_frames(source):
    while True:
        marker = source.readline(80)
        if not marker:
            return
        if marker.strip() != b"--de-help":
            if marker == b"\r\n" or marker == b"\n":
                continue
            raise OSError("Unexpected capture boundary")
        length = 0
        while True:
            header = source.readline(512)
            if header in (b"\r\n", b"\n"):
                break
            if not header or b":" not in header:
                raise OSError("Invalid capture header")
            name, value = header.split(b":", 1)
            if name.strip().lower() == b"content-length":
                length = int(value)
        if not 0 < length <= MAX_FRAME:
            raise OSError("Invalid capture frame size")
        frame = source.read(length)
        if len(frame) != length:
            return
        yield frame


def h264_frames(source):
    pending = b""
    scan = 0
    while True:
        chunk = source.read1(65536)
        if not chunk:
            return
        pending += chunk
        while (match := AUD.search(pending, scan)) is not None:
            if match.start():
                frame = pending[:match.start()]
                if frame.startswith(b"\x00\x00\x01") and len(frame) > 5:
                    yield frame
            pending = pending[match.start():]
            scan = match.end() - match.start()
        if len(pending) > MAX_FRAME - 4:
            raise OSError("H.264 access unit is too large")
        scan = max(scan, len(pending) - 3)


class Desktop(QtCore.QObject):
    batch = QtCore.pyqtSignal(object)
    stop = QtCore.pyqtSignal()
    failed = QtCore.pyqtSignal()

    def __init__(self, app, backend, bus, h264=False):
        super().__init__()
        self.app = app
        self.backend = backend
        self.bus = bus
        self.h264 = h264
        self.pressed_keys = set()
        self.pressed_buttons = set()
        self.clipboard_allowed = not isinstance(backend, PortalInput)
        self.clipboard_asked = self.clipboard_allowed
        self.awaiting_clipboard = False
        self.capture = None
        self.status = "closed"
        self.first_frame = threading.Event()
        self.latest_frame = None
        self.stopped = threading.Event()
        self.batch.connect(self.apply)
        self.stop.connect(self.app.quit)
        self.failed.connect(self.capture_failed)

    def capture_failed(self):
        self.status = "unavailable"
        self.app.quit()

    def frames(self):
        try:
            frames = h264_frames if self.h264 and isinstance(self.backend, X11Input) else multipart_frames
            for frame in frames(self.capture.stdout):
                if not self.first_frame.is_set():
                    output(b"S", "active")
                if self.h264:
                    output(b"F", b"AVC" + bytes((bool(IDR.search(frame)),)) + frame)
                else:
                    self.latest_frame = frame
                self.first_frame.set()
        except (OSError, ValueError):
            pass
        self.failed.emit()

    def pace_frames(self):
        if not self.first_frame.wait(8):
            return
        previous = None
        try:
            while not self.stopped.is_set():
                frame = self.latest_frame
                if frame != previous:
                    output(b"F", frame)
                    previous = frame
                if self.stopped.wait(FRAME_INTERVAL):
                    return
        except OSError:
            self.failed.emit()

    def input(self):
        data = b""
        try:
            while not self.stopped.is_set():
                if not select.select([0], [], [], .25)[0]:
                    continue
                chunk = os.read(0, 65536)
                if not chunk:
                    break
                data += chunk
                while b"\n" in data:
                    line, data = data.split(b"\n", 1)
                    self.batch.emit(json.loads(line))
                if len(data) > 65536:
                    break
        except (OSError, ValueError):
            pass
        self.stop.emit()

    def clipboard(self, put=None):
        if not self.clipboard_asked:
            self.clipboard_asked = True
            self.awaiting_clipboard = True
            self.release()
            ask = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Question, "Буфер обмена",
                                       "Разрешить обмен текстом с учителем до конца этой помощи?")
            allow = ask.addButton("Разрешить", QtWidgets.QMessageBox.AcceptRole)
            deny = ask.addButton("Отклонить", QtWidgets.QMessageBox.RejectRole)
            ask.setDefaultButton(deny)
            ask.setEscapeButton(deny)
            ask.exec_()
            self.clipboard_allowed = ask.clickedButton() == allow
            self.awaiting_clipboard = False
        if not self.clipboard_allowed:
            return None
        if isinstance(self.backend, PortalInput):
            try:
                klipper = dbus.Interface(self.bus.get_object("org.kde.klipper", "/klipper", introspect=False),
                                         "org.kde.klipper.klipper")
                if put is None:
                    return str(klipper.getClipboardContents(timeout=.8))
                klipper.setClipboardContents(put, timeout=.8)
                return True
            except dbus.DBusException:
                return None
        clipboard = self.app.clipboard()
        if put is None:
            mime = clipboard.mimeData()
            return mime.text() if mime and mime.hasText() else None
        clipboard.setText(put)
        self.app.sync()
        return clipboard.ownsClipboard()

    def release(self):
        for code in self.pressed_keys:
            self.backend.key(code, False)
        for button in self.pressed_buttons:
            self.backend.button(button, False)
        self.pressed_keys.clear()
        self.pressed_buttons.clear()
        if isinstance(self.backend, X11Input):
            self.backend.flush()

    def send_clipboard(self):
        if not self.stopped.is_set() and not self.awaiting_clipboard:
            text = self.clipboard()
            if text is not None:
                output(b"C", text[:8192])

    def apply(self, events):
        for event in events:
            if self.awaiting_clipboard and event.get("kind") != "release":
                continue
            kind = event.get("kind")
            x, y = event.get("x"), event.get("y")
            if kind in {"move", "button"} and all(
                    isinstance(v, (int, float)) and math.isfinite(v) and 0 <= v <= 1 for v in (x, y)):
                self.backend.move(x * (self.backend.width - 1), y * (self.backend.height - 1))
            down = event.get("down")
            if kind == "button" and type(down) is bool:
                button = event.get("button")
                if type(button) is int and 0 <= button < len(BUTTONS):
                    self.backend.button(button, down)
                    (self.pressed_buttons.add if down else self.pressed_buttons.discard)(button)
            elif kind == "key" and type(down) is bool and isinstance(event.get("code"), str):
                code = KEYS.get(event["code"])
                if code is not None and down != (code in self.pressed_keys):
                    self.backend.key(code, down)
                    (self.pressed_keys.add if down else self.pressed_keys.discard)(code)
            elif kind == "wheel":
                dx, dy = event.get("dx"), event.get("dy")
                if type(dx) is int and type(dy) is int and -8 <= dx <= 8 and -8 <= dy <= 8:
                    self.backend.wheel(dx, dy)
            elif kind == "release":
                self.release()
            elif kind == "copy":
                QtCore.QTimer.singleShot(150, self.send_clipboard)
            elif kind == "paste" and isinstance(event.get("text"), str):
                written = self.clipboard(event["text"][:8192])
                if written and event.get("insert") is True:
                    ctrl, key = KEYS["ControlLeft"], KEYS["KeyV"]
                    hold_ctrl = not self.pressed_keys.intersection((ctrl, KEYS["ControlRight"]))
                    if hold_ctrl:
                        self.backend.key(ctrl, True)
                    self.backend.key(key, True)
                    self.backend.key(key, False)
                    if hold_ctrl:
                        self.backend.key(ctrl, False)
        if isinstance(self.backend, X11Input):
            self.backend.flush()

    def run(self):
        fallback = None
        self.capture = self.backend.capture(self.h264)
        threading.Thread(target=self.input, daemon=True).start()
        threading.Thread(target=self.frames, daemon=True).start()
        if not self.h264:
            threading.Thread(target=self.pace_frames, daemon=True).start()
        timer = QtCore.QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: self.capture_failed() if not self.first_frame.is_set() else None)
        timer.start(8000)
        try:
            self.app.exec_()
        finally:
            self.stopped.set()
            self.release()
            if self.capture.poll() is None:
                self.capture.terminate()
                try:
                    self.capture.wait(timeout=.5)
                except subprocess.TimeoutExpired:
                    self.capture.kill()
                    self.capture.wait()
        output(b"S", self.status)


def start_pipewire():
    socket = os.path.join(os.environ["XDG_RUNTIME_DIR"], "pipewire-0")
    if os.path.exists(socket):
        return
    systemctl = ["/usr/bin/systemctl", "--user"]
    options = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6, check=True)
    # A user manager that was running before the RPM transaction may not know these units yet.
    subprocess.run(systemctl + ["daemon-reload"], **options)
    subprocess.run(systemctl + ["start", "pipewire.socket", "pipewire.service"], **options)


def main():
    app = QtWidgets.QApplication(["Digital Examen"])
    app.setApplicationName("Digital Examen")
    app.setDesktopFileName("ru.digital_examen.support")
    app.setQuitOnLastWindowClosed(False)
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    backend = None
    try:
        if sys.argv[1] == "wayland":
            start_pipewire()
            backend = PortalInput(bus, lambda *_: app.quit())
        elif sys.argv[1] == "x11":
            backend = X11Input()
        else:
            raise OSError("Unknown session type")
        h264 = sys.argv[2:3] == ["h264"] and h264_available(backend)
        Desktop(app, backend, bus, h264).run()
    except PortalDenied:
        output(b"S", "denied")
    except (OSError, ValueError, dbus.DBusException, subprocess.SubprocessError) as error:
        print("Desktop assistance:", error, file=sys.stderr)
        output(b"S", "unavailable")
    finally:
        if backend is not None:
            backend.close()


if __name__ == "__main__":
    main()
