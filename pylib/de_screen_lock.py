import pwd
import socket
import subprocess
import threading
import time

import de_common
import de_freeze

HELPER = "/usr/local/lib/digital-examen/de_screen_lock_window.py"


def eligible_session(computer):
    hostname = socket.gethostname().casefold()
    place = de_common.hostname_place(hostname)
    if (de_freeze.frozen() or not place or place[2] <= 0 or hostname.startswith("p")
            or computer.casefold().startswith("p") or de_common.place_name(place) != computer):
        return None
    session = de_common.screen_session()
    if (not session or session.get("Seat") != "seat0" or session.get("Class") not in {"user", "user-early"}
            or session.get("LockedHint") == "yes" or not session.get("Id") or not session.get("Name")):
        return None
    try:
        user = pwd.getpwnam(session["Name"])
    except KeyError:
        return None
    if str(user.pw_uid) != session.get("User") or de_common.session_has_sudo(user.pw_name) is not False:
        return None
    return session


def session_identity(session):
    return tuple(session[key] for key in ("Id", "User", "Type")) if session else None


def launch(session):
    user = pwd.getpwnam(session["Name"])
    wayland = session["Type"] == "wayland"
    field = "WAYLAND_DISPLAY" if wayland else "DISPLAY"
    kw = {"wayland_runtime": "/run/user/%d" % user.pw_uid} if wayland else {}
    env = de_common.session_env(user, de_common.user_env(user.pw_uid, field, **kw))
    if not wayland and session.get("Display"):
        env["DISPLAY"] = session["Display"]
    if not env.get(field):
        raise OSError("No display for the active session")
    env.update(QT_QPA_PLATFORM="wayland" if wayland else "xcb",
               XDG_SESSION_TYPE=session["Type"], LANG="ru_RU.UTF-8")
    return subprocess.Popen(
        ["/usr/bin/setpriv", "--reuid", str(user.pw_uid), "--regid", str(user.pw_gid),
         "--init-groups", "--no-new-privs", "/usr/bin/python3", HELPER, session["Type"]],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=env, cwd="/", start_new_session=True,
    )


class ScreenLock:
    def __init__(self, computer):
        self.computer = computer
        self.lock = threading.RLock()
        self.process = None
        self.identity = None
        self.retry_at = 0

    def close(self):
        with self.lock:
            process = self.process
            self.process = None
            self.identity = None
            self.retry_at = 0
            if process is None:
                return
            process.stdin.close()
            try:
                process.wait(timeout=.8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def monitor(self, process, identity):
        while True:
            try:
                process.wait(timeout=1)
                return
            except subprocess.TimeoutExpired:
                pass
            with self.lock:
                if self.process is not process:
                    return
            current = session_identity(eligible_session(self.computer))
            with self.lock:
                if self.process is not process:
                    return
                if current != identity:
                    self.close()
                    return

    def receive(self, answer, probe):
        if (not probe or answer.get("ok") is not True or answer.get("computer") != self.computer
                or answer.get("screen_lock_probe") != probe or type(answer.get("screen_locked")) is not bool):
            return
        with self.lock:
            if not answer["screen_locked"] or de_freeze.frozen():
                self.close()
                return
            session = eligible_session(self.computer)
            identity = session_identity(session)
            if self.process is not None:
                if self.process.poll() is None and self.identity == identity:
                    return
                self.close()
            if not session or time.monotonic() < self.retry_at:
                return
            self.retry_at = time.monotonic() + 10
            try:
                self.process = launch(session)
            except (OSError, KeyError) as error:
                de_common.log("de-screen-lock", type(error).__name__)
                return
            self.identity = identity
            threading.Thread(target=self.monitor, args=(self.process, identity), daemon=True).start()
