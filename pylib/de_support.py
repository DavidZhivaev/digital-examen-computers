"""Start desktop assistance as the active session user and relay only while authorized."""
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import pwd
import re
import shutil
import signal
import socket
import struct
import subprocess
import sysconfig
import threading
import time
import zlib
import urllib.parse

import de_common
import de_freeze

ID = re.compile(r"[0-9a-f]{64}")
MAX_FRAME = 4 * 1024 * 1024
HELPER = "/usr/local/lib/digital-examen/de_support_desktop.py"
LOCK = threading.Lock()
CURRENT = None


def wayland_capture_installed():
    if not shutil.which("pipewire") or not shutil.which("gst-launch-1.0"):
        return False
    search = ["/usr/lib64", "/usr/lib", "/usr/local/lib"]
    multiarch = sysconfig.get_config_var("MULTIARCH")
    if multiarch:
        search.append(os.path.join("/usr/lib", multiarch))
    # Running gst-inspect as root can scan the whole registry and time out while the desktop works.
    return any(os.path.isfile(os.path.join(folder, "gstreamer-1.0", "libgstpipewire.so"))
               for folder in search)


def available(session):
    if not session or session.get("Class") != "user" or session.get("LockedHint") != "no":
        return False
    if not os.path.isfile(HELPER):
        return False
    if session.get("Type") == "x11":
        return bool(shutil.which("ffmpeg") and shutil.which("kdialog"))
    if session.get("Type") == "wayland":
        return wayland_capture_installed()
    return False


def session_matches(session, expected):
    return session and all(session.get(key) == expected.get(key) for key in ("Id", "Name", "Type", "User")) \
        and session.get("LockedHint") == "no" and session.get("Active") == "yes"


def pack_frame(frame, previous):
    if previous:
        size = max(len(frame), len(previous))
        changes = int.from_bytes(frame, "little") ^ int.from_bytes(previous, "little")
        packed = zlib.compress(changes.to_bytes(size, "little"), 1)
        if len(packed) < len(frame):
            return packed, len(frame)
    return frame, 0


class Transport:
    def __init__(self, sid):
        self.target = urllib.parse.urlsplit(de_common.setting("DE_SCREEN_URL"))
        if self.target.scheme != "https" or not self.target.hostname or self.target.username:
            raise ValueError("Invalid assistance endpoint")
        self.query = urllib.parse.urlencode(dict(computer=de_common.computer(), session=sid))
        self.conn = http.client.HTTPSConnection(self.target.hostname, self.target.port, timeout=4)
        self.secret = de_common.secret("screen")

    def path(self, action):
        return self.target.path.rstrip("/") + "/support/" + action + "?" + self.query

    def open_stream(self, route=""):
        if route:
            host, _, port = route.rpartition(":")
            try:
                address = (str(ipaddress.ip_address(host)), int(port))
                if not 1 <= address[1] <= 65535:
                    raise ValueError("Invalid stream port")
            except ValueError as error:
                raise OSError("Invalid frame stream route") from error
            self.conn._create_connection = lambda _, timeout, source=None: socket.create_connection(address, timeout, source)
        key = base64.b64encode(os.urandom(16)).decode()
        expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        headers = {"X-De-Secret": self.secret, "Connection": "Upgrade", "Upgrade": "websocket",
                   "Sec-WebSocket-Key": key, "Sec-WebSocket-Version": "13"}
        self.conn.request("GET", self.path("frame-stream"), headers=headers)
        with self.conn.getresponse() as response:
            if (response.status != 101 or self.conn.sock is None
                    or response.headers.get("Sec-WebSocket-Accept") != expected):
                raise OSError("Frame stream upgrade failed")

    def websocket_packet(self, opcode, packet):
        size = len(packet)
        if size < 126:
            header = bytes((0x80 | opcode, 0x80 | size))
        elif size <= 65535:
            header = struct.pack("!BBH", 0x80 | opcode, 0xfe, size)
        else:
            header = struct.pack("!BBQ", 0x80 | opcode, 0xff, size)
        mask = os.urandom(4)
        key = (mask * ((size + 3) // 4))[:size]
        data = (int.from_bytes(key, "little") ^ int.from_bytes(packet, "little")).to_bytes(size, "little")
        self.conn.sock.sendall(header + mask + data)

    def stream_packet(self, payload, length):
        self.websocket_packet(2, struct.pack("!I", length) + payload)

    def finish_stream(self):
        self.websocket_packet(8, b"\x03\xe8")

    def request(self, action, body=None, raw=False, delta=None, capture=None):
        headers = {"X-De-Secret": self.secret}
        if capture is not None:
            headers.update({"X-De-Frame-Lane": str(capture[0]), "X-De-Capture-Id": str(capture[1])})
        if delta is not None:
            headers.update({"X-De-Frame-Delta": str(delta[0]), "X-De-Frame-Length": str(delta[1])})
        if body is not None:
            headers["Content-Type"] = "image/jpeg" if raw else "application/json"
            if not raw:
                body = json.dumps(body).encode()
        self.conn.request("GET" if body is None else "POST", self.path(action), body, headers)
        answer = self.conn.getresponse()
        data = answer.read(131072)
        if answer.status in (408, 502, 503, 504):
            raise OSError("Temporary assistance transport error")
        if answer.status != 200:
            raise ValueError("Remote assistance ended")
        return json.loads(data)


class Assistance:
    def __init__(self, sid, login):
        self.sid = sid
        self.login = login
        self.stop = threading.Event()
        self.closed = threading.Event()
        self.frames = threading.Condition()
        self.frame = None
        self.frame_version = 0
        self.process = None
        self.active = False
        self.finished = "unavailable"

    def state(self, transport, **values):
        return transport.request("state-in", values)["status"]

    def read_output(self):
        transport = Transport(self.sid)
        try:
            while not self.stop.is_set():
                header = self.process.stdout.read(5)
                if len(header) != 5:
                    break
                kind, length = struct.unpack("!cI", header)
                if not 0 <= length <= MAX_FRAME or (length == 0 and kind != b"C"):
                    break
                data = self.process.stdout.read(length)
                if len(data) != length:
                    break
                if kind == b"F" and self.active:
                    with self.frames:
                        self.frame = (time.monotonic_ns(), data)
                        self.frames.notify()
                elif kind == b"S":
                    status = data.decode()
                    if status == "active":
                        self.active = self.state(transport, status=status) == "active"
                        if not self.active:
                            break
                        self.finished = "closed"
                    elif status in {"denied", "unavailable", "closed"}:
                        self.finished = status
                        break
                elif kind == b"C" and self.active:
                    try:
                        self.state(transport, clipboard=data.decode())
                    except (OSError, http.client.HTTPException):
                        transport.conn.close()
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            transport.conn.close()
            self.stop.set()

    def take_frame(self):
        with self.frames:
            self.frames.wait_for(lambda: self.frame is not None or self.stop.is_set(), timeout=.5)
            frame, self.frame = self.frame, None
            return frame

    def stream_frames(self, route):
        transport = Transport(self.sid)
        base = acknowledged = self.frame_version
        sent = 0
        deadline = time.monotonic() + 4
        previous = None
        frame = None
        confirmed = False
        try:
            while frame is None and not self.stop.is_set():
                frame = self.take_frame()
            if self.stop.is_set():
                return
            transport.open_stream(route)
            while not self.stop.is_set():
                now = time.monotonic()
                if self.frame_version > acknowledged:
                    acknowledged = self.frame_version
                    confirmed = True
                    deadline = now + 4
                if acknowledged < base + sent and now >= deadline:
                    break
                if frame is None:
                    transport.stream_packet(b"", 0)
                else:
                    if acknowledged >= base + sent:
                        deadline = now + 4
                    payload, length = pack_frame(frame[1], previous[1] if previous else b"")
                    transport.stream_packet(payload, length)
                    previous = frame
                    sent += 1
                frame = self.take_frame()
            if self.stop.is_set() and confirmed:
                transport.finish_stream()
        except (OSError, http.client.HTTPException):
            pass
        finally:
            transport.conn.close()
            with self.frames:
                if self.frame is None:
                    self.frame = frame or previous or None
        return confirmed

    def upload_frames(self, stream=False, route="", lanes=0):
        while stream and not self.stop.is_set():
            if self.stream_frames(route):
                self.stop.wait(.2)
            elif route:
                route = ""
            else:
                break
        if self.stop.is_set():
            return
        if lanes == 4:
            for lane in (2, 3, 4):
                threading.Thread(target=self.upload_lane, args=(lane,), daemon=True).start()
            self.upload_lane(1)
        else:
            self.upload_lane(None)

    def upload_lane(self, lane):
        transport = Transport(self.sid)
        previous, version = b"", None
        try:
            while not self.stop.is_set():
                sample = self.take_frame()
                if sample is None or self.stop.is_set():
                    continue
                stamp, frame = sample
                capture = (lane, stamp) if lane else None
                try:
                    candidate, length = pack_frame(frame, previous)
                    delta = (version, length) if length and version is not None else None
                    answer = transport.request("frame-in", candidate, raw=True, delta=delta, capture=capture)
                    if answer.get("need_full"):
                        answer = transport.request("frame-in", frame, raw=True, capture=capture)
                    version = answer.get("frame_version")
                    previous = frame if version is not None else b""
                except (OSError, http.client.HTTPException):
                    previous, version = b"", None
                    transport.conn.close()
                    continue
                if answer["status"] != "active":
                    self.stop.set()
        except (ValueError, KeyError):
            self.stop.set()
        finally:
            transport.conn.close()

    def launch(self, session):
        entry = pwd.getpwnam(self.login)
        field = "WAYLAND_DISPLAY" if session["Type"] == "wayland" else "DISPLAY"
        values = de_common.user_env(entry.pw_uid, field, **(
            {"wayland_runtime": "/run/user/%d" % entry.pw_uid} if field == "WAYLAND_DISPLAY" else {}
        )) or {}
        env = de_common.session_env(entry, values)
        if session["Type"] == "x11" and session.get("Display"):
            env["DISPLAY"] = session["Display"]
        if not env.get(field):
            raise OSError("No display for the active session")
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/{}/bus".format(entry.pw_uid))
        env.update(QT_QPA_PLATFORM="wayland" if session["Type"] == "wayland" else "xcb",
                   XDG_SESSION_TYPE=session["Type"],
                   LANG="ru_RU.UTF-8")
        self.process = subprocess.Popen(
            ["/usr/bin/setpriv", "--reuid", str(entry.pw_uid), "--regid", str(entry.pw_gid),
             "--init-groups", "--no-new-privs", "/usr/bin/python3", "-u", HELPER, session["Type"]],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, cwd="/", start_new_session=True,
        )

    def run(self):
        global CURRENT
        transport = None
        try:
            transport = Transport(self.sid)
            opening = transport.request("poll")
            if opening["status"] != "pending" or self.stop.is_set() or de_freeze.frozen():
                return
            session = de_common.screen_session()
            if (not available(session) or session.get("Name") != self.login
                    or de_common.session_has_sudo(self.login) is not False):
                self.finished = "unavailable"
                return
            self.launch(session)
            threading.Thread(target=self.read_output, daemon=True).start()
            stream = opening.get("frame_socket") == 1
            threading.Thread(target=self.upload_frames,
                             args=(stream, opening.get("frame_route", ""), opening.get("frame_lanes", 0)),
                             daemon=True).start()
            verify_privileges_at = time.monotonic() + 10
            disconnected_at = None
            while not self.stop.is_set():
                try:
                    reply = transport.request("poll")
                    self.frame_version = reply.get("frame_version", 0)
                    disconnected_at = None
                except (OSError, http.client.HTTPException):
                    transport.conn.close()
                    now = time.monotonic()
                    if disconnected_at is None:
                        disconnected_at = now
                        if self.active:
                            self.process.stdin.write(b'[{"kind":"release"}]\n')
                            self.process.stdin.flush()
                    if (now - disconnected_at >= 25 or de_freeze.frozen()
                            or de_common.read_file(de_common.SCREEN_ENABLED_FILE) == "0"
                            or not session_matches(de_common.screen_session(), session)):
                        break
                    self.stop.wait(.5)
                    continue
                if (reply["status"] not in {"active", "pending"} or self.stop.is_set() or de_freeze.frozen()
                        or de_common.read_file(de_common.SCREEN_ENABLED_FILE) == "0"
                        or not session_matches(de_common.screen_session(), session)):
                    break
                if time.monotonic() >= verify_privileges_at:
                    if de_common.session_has_sudo(self.login) is not False:
                        break
                    verify_privileges_at = time.monotonic() + 10
                if reply["events"] and self.active:
                    self.process.stdin.write(json.dumps(reply["events"]).encode() + b"\n")
                    self.process.stdin.flush()
        except (OSError, ValueError, KeyError, http.client.HTTPException) as error:
            de_common.log("de-support", "Подключение завершилось: " + type(error).__name__)
        finally:
            self.stop.set()
            if self.process is not None:
                try:
                    self.process.stdin.close()
                except OSError:
                    pass
                try:
                    self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(self.process.pid, signal.SIGTERM)
                        self.process.wait(timeout=1)
                    except ProcessLookupError:
                        pass
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(self.process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        self.process.wait()
            if transport is not None:
                try:
                    self.state(transport, status=self.finished)
                except (OSError, ValueError, http.client.HTTPException):
                    pass
                finally:
                    transport.conn.close()
            with LOCK:
                if CURRENT is self:
                    CURRENT = None
            self.closed.set()


def start(command):
    global CURRENT
    sid, login = command.get("session"), command.get("login")
    if not isinstance(sid, str) or not ID.fullmatch(sid) or not isinstance(login, str):
        return
    with LOCK:
        if CURRENT is None and not de_freeze.frozen():
            CURRENT = Assistance(sid, login)
            threading.Thread(target=CURRENT.run, daemon=True).start()


def close(wait=0):
    with LOCK:
        current = CURRENT
        if current is not None:
            current.stop.set()
    if current is not None and wait:
        current.closed.wait(wait)
