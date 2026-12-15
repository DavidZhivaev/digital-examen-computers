"""In-memory routes for a single, locally approved desktop assistance session."""
from collections import deque
import base64
import hashlib
import json
import os
import re
import secrets
import struct
import threading
import time
import zlib

ID = re.compile(r"[0-9a-f]{64}")
FRAME_LIMIT = 4 * 1024 * 1024
LEASE = 20
BACKGROUND_LIMIT = 10 * 60
PROMPT_LIMIT = 65
SESSION_LIMIT = 30 * 60
FRAME_ROUTE = os.environ.get("DE_SUPPORT_FRAME_ROUTE", "")


class Session:
    def __init__(self, computer, owner, request_id, h264=False):
        self.computer = computer
        self.owner = owner
        self.request_id = request_id
        self.h264 = h264
        self.video = deque(maxlen=16)
        self.previous_requests = deque(maxlen=32)
        self.started = self.touched = time.monotonic()
        self.status = "pending"
        self.background_since = None
        self.frame = self.previous_frame = b""
        self.delta = b""
        self.upload = None
        self.lanes = {}
        self.last_capture = 0
        self.version = 0
        self.events = deque()
        self.input_seq = 0
        self.clipboard = None

    def finish(self, status="closed"):
        self.status = status
        self.events.clear()
        self.upload = None
        self.video.clear()
        self.frame = self.previous_frame = b""
        self.delta = b""
        self.lanes.clear()
        self.clipboard = None

    def expire(self, now):
        if self.status not in {"pending", "active"}:
            return
        limit = PROMPT_LIMIT if self.status == "pending" else SESSION_LIMIT
        if self.background_since is not None and now - self.background_since >= BACKGROUND_LIMIT:
            self.finish("inactive")
        elif now - self.touched > LEASE or now - self.started > limit:
            self.finish("expired")


CHANGED = threading.Condition()
SESSIONS = {}
LIVE = {"pending", "active"}


def open_session(computer, owner, request_id="", notify=None, h264=False):
    now = time.monotonic()
    for sid, state in list(SESSIONS.items()):
        state.expire(now)
        if state.status not in LIVE and now - state.touched > LEASE * 2:
            del SESSIONS[sid]
        elif state.computer == computer:
            if state.owner == owner and (state.status in LIVE or
                                         request_id and (state.request_id == request_id
                                                         or request_id in state.previous_requests)):
                if request_id and request_id in state.previous_requests:
                    return sid
                if state.status in LIVE:
                    if state.h264 and not h264:
                        raise ValueError("Текущий сеанс использует H.264")
                    state.touched = now
                    if request_id and state.request_id != request_id:
                        state.events.clear()
                        state.background_since = None
                        if state.status == "active":
                            state.events.append({"kind": "release"})
                        if state.request_id:
                            state.previous_requests.append(state.request_id)
                        state.request_id = request_id
                        CHANGED.notify_all()
                return sid
            if state.status not in LIVE:
                continue
            raise ValueError("На компьютере уже есть запрос помощи или открытое подключение")
    if len(SESSIONS) >= 128:
        raise ValueError("Слишком много запросов помощи")
    sid = secrets.token_hex(32)
    SESSIONS[sid] = Session(computer, owner, request_id, h264)
    if notify is not None:
        notify(sid)
    return sid


def busy_owner(computer):
    with CHANGED:
        for state in SESSIONS.values():
            if state.computer == computer:
                state.expire(time.monotonic())
                if state.status in LIVE:
                    return state.owner
    return ""


def computer_restarted(computer, reported_at):
    with CHANGED:
        for state in SESSIONS.values():
            if state.computer == computer and state.started <= reported_at and state.status in LIVE:
                state.finish()
        CHANGED.notify_all()


def frame_after(state, after):
    if state.video:
        for version, frame in state.video:
            if after and state.version - after <= 5 and version == after + 1:
                return version, frame
        for version, frame in reversed(state.video):
            if version > after and frame.startswith(b"AVC\x01"):
                return version, frame
        return after, b""
    return state.version, state.frame if state.version > after else b""


def send_frame(handler, state, after, delta=False, attachment=""):
    with CHANGED:
        deadline = time.monotonic() + 2
        version, frame = frame_after(state, after)
        while (state.status in LIVE and not frame
               and (not attachment or state.request_id == attachment)):
            left = deadline - time.monotonic()
            if left <= 0:
                break
            CHANGED.wait(left)
            state.expire(time.monotonic())
            version, frame = frame_after(state, after)
        status = state.status
        if attachment and state.request_id != attachment:
            status, frame = "superseded", b""
        video = frame.startswith(b"AVC")
        previous = state.previous_frame if delta and not video and after == version - 1 else b""
        packed = state.delta if previous else b""
    headers = {}
    if frame and previous:
        if not packed:
            size = max(len(frame), len(previous))
            changed = int.from_bytes(frame, "little") ^ int.from_bytes(previous, "little")
            packed = zlib.compress(changed.to_bytes(size, "little"), 1)
        if len(packed) < len(frame):
            headers = {"X-De-Frame-Delta": str(after), "X-De-Frame-Length": str(len(frame))}
            frame = packed
    handler.send_response(200)
    media_type = "video/h264" if video else "image/jpeg" if frame else "application/octet-stream"
    if video:
        frame = frame[3:]
    handler.send_header("Content-Type", media_type)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-De-Support-Status", status)
    handler.send_header("X-De-Frame-Version", str(version))
    for name, value in headers.items():
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(frame)))
    handler.end_headers()
    handler.wfile.write(frame)


def uploaded_frame(headers, previous, version, payload):
    base = headers.get("X-De-Frame-Delta")
    if base is None:
        return payload
    if not previous or base != str(version):
        return b""
    try:
        length = int(headers.get("X-De-Frame-Length", ""))
        if not 1 <= length <= FRAME_LIMIT:
            return b""
        limit = max(length, len(previous))
        decoder = zlib.decompressobj()
        changed = decoder.decompress(payload, limit + 1)
        if not decoder.eof or len(changed) != limit:
            return b""
        restored = int.from_bytes(changed, "little") ^ int.from_bytes(previous, "little")
        return restored.to_bytes(limit, "little")[:length]
    except (ValueError, zlib.error):
        return b""


def valid_frame(frame):
    return frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9")


def store_frame(state, frame, delta):
    if (state.h264 and not delta and frame[:4] in (b"AVC\x00", b"AVC\x01")
            and frame[4:].startswith((b"\x00\x00\x01", b"\x00\x00\x00\x01"))):
        if not state.video and frame[3] != 1:
            return False
        state.frame = state.previous_frame = state.delta = b""
        state.version += 1
        state.video.append((state.version, frame))
        while len(state.video) > 1 and sum(len(unit) for _, unit in state.video) > FRAME_LIMIT:
            state.video.popleft()
        return True
    if state.video or not valid_frame(frame):
        return False
    state.previous_frame, state.frame = state.frame, frame
    state.delta = delta
    state.version += 1
    return True


def accept_upload(headers, state, payload, answer):
    lane = headers.get("X-De-Frame-Lane")
    delta = bool(headers.get("X-De-Frame-Delta"))
    if lane is None:
        frame = uploaded_frame(headers, state.frame, state.version, payload)
        if store_frame(state, frame, payload if delta else b""):
            state.upload = None
            answer["frame_version"] = state.version
        elif delta:
            answer["need_full"] = True
        return
    capture_id = headers.get("X-De-Capture-Id", "")
    if lane not in {"1", "2", "3", "4"} or not re.fullmatch(r"[0-9]{1,19}", capture_id):
        raise ValueError("Invalid assistance frame lane")
    capture = int(capture_id)
    version, previous = state.lanes.get(lane, (0, b""))
    if capture <= version:
        return
    frame = uploaded_frame(headers, previous, version, payload)
    if not valid_frame(frame):
        answer["need_full"] = delta
        return
    state.lanes[lane] = (capture, frame)
    answer["frame_version"] = capture
    if capture > state.last_capture:
        store_frame(state, frame, payload if delta and state.frame is previous else b"")
        state.last_capture = capture
        state.upload = None


def stream_packets(source):
    buffer = bytearray()
    while True:
        line = source.readline(128)
        if not line.endswith(b"\r\n"):
            raise ValueError("Incomplete frame stream")
        size = int(line.split(b";", 1)[0], 16)
        if not 0 <= size <= FRAME_LIMIT + 8:
            raise ValueError("Invalid frame stream chunk size")
        if size == 0:
            return
        chunk = source.read(size)
        if len(chunk) != size or source.read(2) != b"\r\n":
            raise ValueError("Incomplete frame stream chunk")
        buffer.extend(chunk)
        while len(buffer) >= 8:
            length, restored = struct.unpack_from("!II", buffer)
            if length > FRAME_LIMIT or restored > FRAME_LIMIT or (restored and not length):
                raise ValueError("Invalid frame stream packet size")
            end = length + 8
            if len(buffer) < end:
                break
            payload = bytes(buffer[8:end])
            del buffer[:end]
            yield payload, restored


def websocket_packets(source):
    while True:
        header = source.read(2)
        if not header or header[0] == 0x88:
            return
        if len(header) != 2 or header[0] != 0x82 or not header[1] & 0x80:
            raise ValueError("Invalid frame stream message")
        size = header[1] & 0x7f
        if size >= 126:
            width = 2 if size == 126 else 8
            field = source.read(width)
            if len(field) != width:
                raise ValueError("Incomplete frame stream message size")
            size = int.from_bytes(field, "big")
        if not 4 <= size <= FRAME_LIMIT + 4:
            raise ValueError("Invalid frame stream message size")
        mask = source.read(4)
        data = source.read(size)
        if len(mask) != 4 or len(data) != size:
            raise ValueError("Incomplete frame stream message")
        key = (mask * ((size + 3) // 4))[:size]
        restored = (int.from_bytes(key, "little") ^ int.from_bytes(data, "little")).to_bytes(size, "little")
        length = int.from_bytes(restored[:4], "big")
        if length > FRAME_LIMIT or (length and size == 4):
            raise ValueError("Invalid frame stream image size")
        yield restored[4:], length


def receive_stream(handler, computer, sid, upgraded):
    marker = object()
    handler.close_connection = True
    key = None
    if upgraded:
        key = handler.headers.get("Sec-WebSocket-Key", "")
        if (handler.headers.get("Upgrade", "").lower() != "websocket"
                or handler.headers.get("Sec-WebSocket-Version") != "13"
                or len(base64.b64decode(key, validate=True)) != 16):
            raise ValueError("Invalid frame stream upgrade")
    elif handler.headers.get("Transfer-Encoding", "").lower() != "chunked":
        raise ValueError("Frame stream requires chunked transfer")
    with CHANGED:
        state = SESSIONS.get(sid)
        if state is None or state.computer != computer or state.status != "active":
            raise KeyError()
        state.upload = marker
    handler.connection.settimeout(8)
    base = None
    try:
        if upgraded:
            accept = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
            handler.send_response(101)
            handler.send_header("Upgrade", "websocket")
            handler.send_header("Connection", "Upgrade")
            handler.send_header("Sec-WebSocket-Accept", base64.b64encode(accept).decode())
            handler.end_headers()
        packets = websocket_packets(handler.rfile) if upgraded else stream_packets(handler.rfile)
        for payload, restored in packets:
            with CHANGED:
                state.expire(time.monotonic())
                if state.status != "active" or state.upload is not marker:
                    break
                if not payload:
                    continue
                frame = payload
                if restored:
                    headers = {"X-De-Frame-Delta": str(base), "X-De-Frame-Length": str(restored)}
                    frame = uploaded_frame(headers, state.frame, state.version, payload)
                if not store_frame(state, frame, payload if restored else b""):
                    raise ValueError("Invalid frame stream image")
                base = state.version
                CHANGED.notify_all()
        if upgraded:
            handler.wfile.write(b"\x88\x02\x03\xe8")
    except (OSError, ValueError):
        if not upgraded:
            raise
    finally:
        with CHANGED:
            if state.upload is marker:
                state.upload = None
    if not upgraded:
        handler.reply(200, {"status": state.status})


def get_events(state):
    deadline = time.monotonic() + 1
    while state.status in LIVE and not state.events:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        CHANGED.wait(left)
        state.expire(time.monotonic())
    events = list(state.events)
    state.events.clear()
    return dict(status=state.status, events=events, frame_stream=1, frame_socket=1, frame_lanes=4,
                frame_version=state.version, frame_route=FRAME_ROUTE)


def push_input(state, payload):
    if state.status != "active":
        raise ValueError("Пользователь ещё не разрешил управление")
    seq, events = payload.get("seq"), payload.get("events")
    if type(seq) is not int or not isinstance(events, list) or not 1 <= len(events) <= 64:
        raise ValueError("Некорректный ввод")
    if seq <= state.input_seq:
        return
    if seq != state.input_seq + 1 or len(state.events) + len(events) > 160:
        state.events.clear()
        state.events.append({"kind": "release"})
        CHANGED.notify_all()
        raise ValueError("Потеряна последовательность ввода")
    if any(not isinstance(event, dict) for event in events):
        raise ValueError("Некорректный ввод")
    state.input_seq = seq
    for event in events:
        if event.get("kind") == "move" and state.events and state.events[-1].get("kind") == "move":
            state.events.pop()
        state.events.append(event)


def handle(handler, route, query, post, queue_command, safe_name, device_allowed):
    if not route.startswith("/support/"):
        return False

    def param(key, default=""):
        return query.get(key, [default])[0]

    action = route[len("/support/"):]
    agent = action in {"poll", "frame-in", "frame-stream", "state-in"}
    computer, owner, sid = param("computer"), param("owner"), param("session")
    allowed = device_allowed(computer) if agent else handler.allowed(True)
    if not safe_name(computer) or computer != safe_name(computer) or not allowed:
        handler.close_connection = True
        handler.reply(403, {"error": "Нет доступа к подключению"})
        return True
    attachment = "" if agent else param("attachment", "")
    try:
        if action == "frame-stream":
            receive_stream(handler, computer, sid, upgraded=not post)
            return True
        # Read socket bodies before acquiring the shared state lock.
        payload = None
        if post and action in {"open", "input", "state-in", "frame-in"}:
            limit = FRAME_LIMIT if action == "frame-in" else 65536
            length = int(handler.headers.get("Content-Length", "0"))
            if not 0 < length <= limit:
                handler.close_connection = True
                raise ValueError("Некорректный размер запроса")
            raw = handler.rfile.read(length)
            payload = raw if action == "frame-in" else json.loads(raw)
            if action != "frame-in" and not isinstance(payload, dict):
                raise ValueError("Некорректный запрос")
        with CHANGED:
            if action == "open" and post and ID.fullmatch(owner):
                login = payload.get("login")
                if not isinstance(login, str) or not 1 <= len(login) <= 128:
                    raise ValueError("Активный пользователь не определён")
                request_id = payload.get("request_id", "")
                if not isinstance(request_id, str) or (request_id and not re.fullmatch(r"[a-f0-9]{32}", request_id)):
                    raise ValueError("Некорректный идентификатор запроса помощи")
                h264 = payload.get("h264") is True

                def notify(sid):
                    queue_command(computer, dict(name="support-open", session=sid, login=login, h264=h264))

                sid = open_session(computer, owner, request_id, notify, h264=h264)
                answer = dict(session=sid, input_seq=SESSIONS[sid].input_seq)
            else:
                state = SESSIONS.get(sid) if ID.fullmatch(sid) else None
                if state is None or state.computer != computer or (not agent and state.owner != owner):
                    raise KeyError()
                if action != "frame-out" and attachment and state.request_id != attachment:
                    raise KeyError()
                now = time.monotonic()
                state.expire(now)
                if state.status in LIVE and not agent and (not attachment or state.request_id == attachment):
                    state.touched = now
                answer = dict(status=state.status)
                if action == "poll" and not post:
                    answer = get_events(state)
                elif action == "frame-out" and not post:
                    if state.status in LIVE and (not attachment or state.request_id == attachment):
                        if param("background") != "1":
                            state.background_since = None
                        elif state.background_since is None:
                            state.background_since = now
                    # Wait and write outside this outer lock.
                    answer = None
                elif action == "state" and not post:
                    answer["clipboard"] = state.clipboard
                    state.clipboard = None
                elif action == "input" and post:
                    push_input(state, payload)
                elif action == "close" and post:
                    state.finish()
                    answer["status"] = state.status
                elif action == "frame-in" and post:
                    if state.status == "active":
                        accept_upload(handler.headers, state, payload, answer)
                elif action == "state-in" and post:
                    value = payload.get("status")
                    text = payload.get("clipboard")
                    if state.status == "pending" and value == "active":
                        state.status = "active"
                    elif state.status == "active" and isinstance(text, str) and len(text) <= 8192:
                        state.clipboard = text
                    elif state.status in LIVE and value in {"closed", "denied", "unavailable"}:
                        state.finish(value)
                    answer["status"] = state.status
                else:
                    raise ValueError("Неизвестная операция помощи")
                CHANGED.notify_all()
        if answer is None:
            send_frame(handler, state, int(param("after", "0")), param("delta") == "1", attachment)
        else:
            handler.reply(200, answer)
    except KeyError:
        handler.reply(404, {"error": "Подключение завершилось"})
    except (ValueError, TypeError) as error:
        handler.reply(409, {"error": str(error)})
    except (BrokenPipeError, ConnectionResetError, TimeoutError):
        pass
    return True
