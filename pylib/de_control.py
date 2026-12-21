import json
import os
from pathlib import Path
import pwd
import socket
import socketserver
import struct
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import de_block_history
import de_common
import de_diagnostics
import de_integrity
import de_freeze
import de_lesson_activity
import de_support
import de_telegram

RUN = Path(de_common.RUN_DIR)
SOCKET = RUN / "control.sock"


class Control(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        try:
            peer = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            _, uid, _ = struct.unpack("3i", peer)
            message = json.loads(self.rfile.readline(8193))
            if de_freeze.frozen() and message.get("action") not in ("logs", "remove-authorize"):
                raise ValueError("Компьютер заморожен")
            action = message.get("action")
            if action == "traffic-snapshot":
                result = {"traffic": de_support.TRAFFIC.snapshot()}
            elif action == "history":
                rows = de_block_history.read()
                if not de_common.is_admin(pwd.getpwuid(uid).pw_name):
                    rows = [[stamp, urlsplit(url).netloc, reason, group, trigger]
                            for stamp, url, reason, group, trigger in rows]
                result = {"history": rows}
            elif action == "tg" and message.get("mode") in ("on", "off"):
                mode = message["mode"]
                if mode == "on":
                    host = de_common.setting("DE_API_URL").rstrip("/")
                    if urlsplit(host).scheme != "https":
                        raise ValueError("Нужен HTTPS-сайт")
                    request = Request(host + "/api/computers/device/tg-proxy", data=b"{}")
                    request.add_unredirected_header("Authorization", "Bearer " + message["token"])
                    request.add_unredirected_header("X-De-Computer", de_common.computer())
                    request.add_unredirected_header("X-De-Secret", de_common.secret("proxy"))
                    with urlopen(request, timeout=5) as answer:
                        proxy = json.load(answer)["proxy"]
                    de_telegram.parse_proxy(proxy)
                    de_common.write_file(str(de_telegram.STATE), proxy, mode=0o600)
                else:
                    de_telegram.STATE.unlink(missing_ok=True)
                result = {"mode": mode}
            elif action in ("lesson-login", "logs", "remove-authorize") or (action in ("block", "screen") and message.get("mode") in ("on", "off")):
                host = de_common.setting("DE_API_URL").rstrip("/")
                if urlsplit(host).scheme != "https":
                    raise ValueError("Вход оператора требует настроенный HTTPS-сайт")
                hostname = socket.gethostname().split(".", 1)[0]
                request = Request(host + "/api/computers/cli/computers/" + hostname)
                request.add_unredirected_header("Authorization", "Bearer " + message["token"])
                with urlopen(request, timeout=5) as answer:
                    if json.load(answer).get("hostname") != hostname:
                        raise ValueError("Сайт не подтвердил этот компьютер")
                if action not in ("logs", "remove-authorize"):
                    de_lesson_activity.mark_privileged()
                result = {"ok": True}
                if action == "remove-authorize":
                    de_integrity.authorize_removal()
                elif action == "logs":
                    result = {"logs": de_diagnostics.collect()}
                elif action != "lesson-login":
                    flag = RUN / (action + "-off")
                    if message["mode"] == "off":
                        flag.touch(mode=0o600)
                    else:
                        flag.unlink(missing_ok=True)
                    result = {"mode": message["mode"]}
            else:
                raise ValueError("Неизвестная команда")
        except (OSError, ValueError, KeyError, AttributeError):
            result = {"error": "Операция не выполнена. Проверьте доступность сайта и права оператора."}
        self.wfile.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")


def listen():
    RUN.mkdir(mode=0o755, parents=True, exist_ok=True)
    SOCKET.unlink(missing_ok=True)
    with socketserver.UnixStreamServer(str(SOCKET), Control) as server:
        os.chmod(SOCKET, 0o666)
        server.serve_forever()
