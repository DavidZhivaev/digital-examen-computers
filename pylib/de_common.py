import glob
import fcntl
import struct
import grp
import http.client
import json
import os
import pwd
import re
import shutil
import ssl
import stat
import subprocess
import tempfile
import time
import urllib.request

CONFIG_FILE = "/etc/digital-examen/computers.conf"
RUN_DIR = "/run/digital-examen"
STATE_DIR = "/var/lib/digital-examen"
SCREEN_ENABLED_FILE = os.path.join(STATE_DIR, "screen-enabled")
LOG_FILE = "/var/log/digital-examen-computers.log"


def read_config():
    values = {}
    if not os.path.exists(CONFIG_FILE):
        return values
    for line in open(CONFIG_FILE):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        value = value.strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name.strip()] = value
    return values


CONFIG = read_config()


def setting(name, default=""):
    return CONFIG.get(name, default)


def log(who, message):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        out = open(LOG_FILE, "a")
        out.write(stamp + " " + who + " " + message + "\n")
        out.close()
    except IOError:
        pass


def read_file(path):
    try:
        return open(path).read().strip()
    except (IOError, OSError):
        return ""


def write_file(path, text, mode=0o644):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=folder or ".", prefix=".de-")
    try:
        with os.fdopen(descriptor, "w") as out:
            out.write(text)
            os.fchmod(out.fileno(), mode)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def computer():
    return setting("DE_COMPUTER_ID")


def hostname_place(hostname):
    match = re.fullmatch(r"([a-z])1580-([0-9]{1,2})-([a-z0-9]{1,16})-([0-9]{1,3})", hostname)
    if match:
        prefix, corpus, room, number = match.groups()
        if room.isdecimal():
            room = room.lstrip("0")
        if int(corpus) and room:
            return int(corpus), room, int(number), "" if prefix == "m" else prefix
    return None


def place_name(place):
    corpus, room, number, prefix = place
    return f"{prefix}{corpus}k-{room}-{number}"


def write_place(name, place, **settings):
    corpus, room, number, _prefix = place
    values = read_config()
    values.update(settings, DE_COMPUTER_ID=name, DE_COMPUTER_CORPUS=corpus,
                  DE_COMPUTER_ROOM=room, DE_COMPUTER_NUMBER=number)
    lines = ['%s="%s"\n' % (key, value) for key, value in values.items()]
    write_file(CONFIG_FILE, "".join(lines), 0o640)


def secret(kind):
    return read_file("/etc/digital-examen/%s.secret" % kind)


def run(command, seconds=10, env=None):
    try:
        done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=seconds, env=env)
    except subprocess.TimeoutExpired:
        return 124, "превышено время"
    except OSError as error:
        return 127, str(error)
    return done.returncode, done.stdout.decode("utf-8", "replace")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HeartbeatRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if getattr(req, "heartbeat_no_redirect", False):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class HeartbeatHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self):
        super().__init__()
        self.context = ssl.create_default_context()
        self.connection = None
        self.route = None

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def https_open(self, request):
        if not request.host:
            raise urllib.error.URLError("no host given")

        headers = dict(request.header_items())
        tunnel = request._tunnel_host
        proxy_auth = headers.pop("Proxy-authorization", None) if tunnel else None
        route = (request.host, request.timeout, tunnel, proxy_auth)
        if self.connection is None or self.route != route:
            self.close()
            self.connection = http.client.HTTPSConnection(request.host, timeout=request.timeout,
                                                          context=self.context)
            if tunnel:
                tunnel_headers = {"Proxy-Authorization": proxy_auth} if proxy_auth else {}
                self.connection.set_tunnel(tunnel, headers=tunnel_headers)
            self.route = route
        try:
            self.connection.request(request.get_method(), request.selector, request.data, headers)
            response = self.connection.getresponse()
        except (OSError, http.client.HTTPException) as error:
            self.close()
            raise urllib.error.URLError(error) from error
        response.url = request.full_url
        response.msg = response.reason
        return response


class HeartbeatClient:
    def __init__(self):
        self.https = HeartbeatHTTPSHandler()
        self.opener = urllib.request.build_opener(self.https, HeartbeatRedirectHandler())

    def close(self):
        self.https.close()

    def send(self, url, payload, seconds, identity=None, direct=False):
        request = json_request(url, payload, "proxy", identity)
        request.heartbeat_no_redirect = direct
        try:
            with self.opener.open(request, timeout=seconds) as answer:
                return json.loads(answer.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            error.close()
            self.close()
            raise
        except http.client.HTTPException as error:
            self.close()
            raise urllib.error.URLError(error) from error
        except OSError:
            self.close()
            raise


def json_request(url, payload, kind, identity):
    request = urllib.request.Request(url, data=json.dumps(payload).encode())
    request.add_header("Content-Type", "application/json")
    request.add_header("X-De-Computer", identity or computer())
    request.add_header("X-De-Secret", secret(kind))
    return request


def send_json(url, payload, kind="proxy", seconds=20, identity=None, direct=False):
    request = json_request(url, payload, kind, identity)
    opener = urllib.request.build_opener(NoRedirect()).open if direct else urllib.request.urlopen
    with opener(request, timeout=seconds) as answer:
        return json.loads(answer.read().decode("utf-8"))


def loginctl():
    for path in (shutil.which("loginctl"), "/usr/bin/loginctl", "/bin/loginctl"):
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return "loginctl"


def session_fields(session):
    code, output = run([loginctl(), "show-session", session, "-p", "Name", "-p", "Active",
                        "-p", "Type", "-p", "Display", "-p", "Class", "-p", "Seat",
                        "-p", "Leader", "-p", "User", "-p", "State", "-p", "LockedHint"], 5)
    values = {}
    if code != 0:
        return values
    for line in output.splitlines():
        if "=" in line:
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip()
    values["Id"] = session
    return values


def sessions():
    code, output = run([loginctl(), "list-sessions", "--no-legend"], 5)
    if code != 0:
        return []
    out = []
    for line in output.splitlines():
        parts = line.split()
        if parts:
            out.append(session_fields(parts[0]))
    return out


def text_console():
    vt = read_file('/sys/class/tty/tty0/active')
    if not re.fullmatch(r'tty[1-9][0-9]*', vt):
        return False
    try:
        descriptor = os.open('/dev/' + vt, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            return struct.unpack('I', fcntl.ioctl(descriptor, 0x4B3B, bytes(4)))[0] == 0
        finally:
            os.close(descriptor)
    except OSError:
        return False


def screen_session():
    if text_console():
        return None
    code, seat = run([loginctl(), "show-seat", "seat0", "-p", "ActiveSession", "--value"], 3)
    if code == 0 and seat.strip():
        active = graphical_session(session_fields(seat.strip()))
        if active is not None:
            return active
    for values in sessions():
        if graphical_session(values) is not None:
            return values
    return None


def graphical_session(values):
    if values.get("Active") == "yes" and values.get("Type") in ("x11", "wayland"):
        return values
    return None


def current_user():
    values = screen_session()
    if values is None or values.get("Class") == "greeter":
        return ""
    return values.get("Name", "")


def process_env(pid):
    try:
        data = open("/proc/%s/environ" % pid, "rb").read()
    except (IOError, OSError):
        return {}
    values = {}
    for item in data.split(b"\0"):
        if b"=" not in item:
            continue
        name, value = item.split(b"=", 1)
        values[name.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return values


def user_env(uid, need="DBUS_SESSION_BUS_ADDRESS", wayland_runtime=None):
    best = {}
    for path in glob.glob("/proc/[0-9]*"):
        try:
            if os.stat(path).st_uid != uid:
                continue
        except OSError:
            continue
        values = process_env(path[6:])
        if not values.get(need):
            continue
        if wayland_runtime is not None:
            if values.get("XDG_RUNTIME_DIR") != wayland_runtime:
                continue
            display = values.get("WAYLAND_DISPLAY", "")
            if not display or os.path.basename(display) != display:
                continue
            try:
                if not stat.S_ISSOCK(os.stat(os.path.join(wayland_runtime, display)).st_mode):
                    continue
            except OSError:
                continue
        if values.get("WAYLAND_DISPLAY") or values.get("DISPLAY"):
            if len(values) > len(best):
                best = values
    return best


def session_env(entry, values):
    names = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS")
    env = {name: values[name] for name in names if values.get(name)}
    env.update(HOME=entry.pw_dir, XDG_RUNTIME_DIR="/run/user/%d" % entry.pw_uid,
               PATH="/usr/bin:/bin")
    return env


def groups_of(login):
    names = []
    try:
        entry = pwd.getpwnam(login)
        names.append(grp.getgrgid(entry.pw_gid).gr_name)
    except KeyError:
        pass
    for group in grp.getgrall():
        if login in group.gr_mem:
            names.append(group.gr_name)
    return names


def is_admin(login):
    try:
        entry = pwd.getpwnam(login)
    except KeyError:
        return False
    if entry.pw_uid == 0 or set(groups_of(login)) & {"wheel", "sudo", "admin", "root"}:
        return True
    return False


def session_has_sudo(login):
    if is_admin(login):
        return True
    code, output = run(["sudo", "-n", "-l", "-U", login], 2, env=dict(os.environ, LC_ALL="C"))
    for line in output.splitlines():
        if line.startswith(f"User {login} is not allowed to run sudo on "):
            return False
        if code == 0 and line.startswith(f"User {login} may run the following commands on "):
            return True
    return None


def people():
    with open("/etc/shells") as source:
        shells = {line.strip() for line in source if line.startswith("/")}
    out = []
    for entry in pwd.getpwall():
        if entry.pw_shell not in shells or entry.pw_shell.endswith(("nologin", "false")):
            continue
        if is_admin(entry.pw_name):
            continue
        privileges = subprocess.run(
            ["sudo", "-n", "-l", "-U", entry.pw_name],
            env=dict(os.environ, LC_ALL="C"), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        if not any(line.startswith("User " + entry.pw_name + " may run the following commands")
                   for line in privileges.stdout.splitlines()):
            out.append(entry)
    return out
