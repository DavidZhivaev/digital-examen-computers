"""In-memory routes for a single, locally approved desktop assistance session."""
from collections import deque
import json
import re
import secrets
import threading
import time

ID = re.compile(r"[0-9a-f]{64}")
FRAME_LIMIT = 4 * 1024 * 1024
LEASE = 9
PROMPT_LIMIT = 65
SESSION_LIMIT = 30 * 60


class Session:
    def __init__(self, computer, owner, request_id):
        self.computer = computer
        self.owner = owner
        self.request_id = request_id
        self.started = self.touched = time.monotonic()
        self.status = "pending"
        self.frame = b""
        self.version = 0
        self.events = deque()
        self.input_seq = 0
        self.clipboard = None

    def finish(self, status="closed"):
        self.status = status
        self.events.clear()
        self.frame = b""
        self.clipboard = None

    def expire(self, now):
        if self.status not in {"pending", "active"}:
            return
        limit = PROMPT_LIMIT if self.status == "pending" else SESSION_LIMIT
        if now - self.touched > LEASE or now - self.started > limit:
            self.finish("expired")


CHANGED = threading.Condition()
SESSIONS = {}
LIVE = {"pending", "active"}


def open_session(computer, owner, request_id="", notify=None):
    now = time.monotonic()
    for sid, state in list(SESSIONS.items()):
        state.expire(now)
        if state.status not in LIVE and now - state.touched > LEASE * 2:
            del SESSIONS[sid]
        elif state.computer == computer:
            if request_id and state.request_id == request_id and state.owner == owner:
                if state.status in LIVE:
                    state.touched = now
                return sid
            if state.status not in LIVE:
                continue
            raise ValueError("На компьютере уже есть запрос помощи или открытое подключение")
    if len(SESSIONS) >= 128:
        raise ValueError("Слишком много запросов помощи")
    sid = secrets.token_hex(32)
    SESSIONS[sid] = Session(computer, owner, request_id)
    if notify is not None:
        notify(sid)
    return sid


def send_frame(handler, state, after):
    with CHANGED:
        deadline = time.monotonic() + 2
        while state.status in LIVE and state.version <= after:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            CHANGED.wait(left)
            state.expire(time.monotonic())
        frame = state.frame if state.version > after else b""
        status, version = state.status, state.version
    handler.send_response(200)
    handler.send_header("Content-Type", "image/jpeg" if frame else "application/octet-stream")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-De-Support-Status", status)
    handler.send_header("X-De-Frame-Version", str(version))
    handler.send_header("Content-Length", str(len(frame)))
    handler.end_headers()
    handler.wfile.write(frame)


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
    return dict(status=state.status, events=events)


def push_input(state, payload):
    if state.status != "active":
        raise ValueError("Пользователь ещё не разрешил управление")
    seq, events = payload.get("seq"), payload.get("events")
    if type(seq) is not int or not isinstance(events, list) or not 1 <= len(events) <= 64:
        raise ValueError("Некорректный ввод")
    if seq <= state.input_seq:
        return
    if seq != state.input_seq + 1 or len(state.events) + len(events) > 160:
        state.finish()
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
    agent = action in {"poll", "frame-in", "state-in"}
    computer, owner, sid = param("computer"), param("owner"), param("session")
    allowed = device_allowed(computer) if agent else handler.allowed(True)
    if not safe_name(computer) or computer != safe_name(computer) or not allowed:
        handler.close_connection = True
        handler.reply(403, {"error": "Нет доступа к подключению"})
        return True
    try:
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
                def notify(sid):
                    queue_command(computer, dict(name="support-open", session=sid, login=login))
                sid = open_session(computer, owner, request_id, notify)
                answer = dict(session=sid)
            else:
                state = SESSIONS.get(sid) if ID.fullmatch(sid) else None
                if state is None or state.computer != computer or (not agent and state.owner != owner):
                    raise KeyError()
                now = time.monotonic()
                state.expire(now)
                if state.status in LIVE and not agent:
                    state.touched = now
                answer = dict(status=state.status)
                if action == "poll" and not post:
                    answer = get_events(state)
                elif action == "frame-out" and not post:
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
                    if state.status == "active" and payload.startswith(b"\xff\xd8") and payload.endswith(b"\xff\xd9"):
                        state.frame = payload
                        state.version += 1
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
            send_frame(handler, state, int(param("after", "0")))
        else:
            handler.reply(200, answer)
    except KeyError:
        handler.reply(404, {"error": "Подключение завершилось"})
    except (ValueError, TypeError) as error:
        handler.reply(409, {"error": str(error)})
    except (BrokenPipeError, ConnectionResetError):
        pass
    return True
