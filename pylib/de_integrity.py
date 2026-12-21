"""Report privileged commands that target Digital Examen on this host."""
import json
import fcntl
from pathlib import Path
import re
import shlex
import sys
import time

import de_common

STATE = Path(de_common.STATE_DIR) / "integrity-seen.json"
TAG = "de-integrity:v1:"
ACTIONS = {"stop", "disable", "mask", "kill", "restart", "try-restart", "freeze"}


def intervention(message, installed):
    actor, sep, command = message.partition("COMMAND=")
    login = actor.strip().split(" ", 1)[0]
    if not sep or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", login):
        return None, None, []
    try:
        words = shlex.split(command)
    except ValueError:
        return None, None, []
    if not words:
        return None, None, []
    program = Path(words[0]).name
    args = [word for word in words[1:] if not word.startswith("-")]
    units = set()
    action = program
    if program == "systemctl" and args and args[0] in ACTIONS:
        if any(word in {"--user", "--global", "-H", "--host", "-M", "--machine"}
               or word.startswith(("--host=", "--machine=")) for word in words[1:]):
            return None, None, []
        action = "systemctl " + args[0]
        units = {(arg if "." in arg else arg + ".service") for arg in args[1:]} & installed
    elif program in {"killall", "pkill"}:
        units = {arg + ".service" for arg in args} & installed
    elif program == "nft" and args in (["flush", "ruleset"], ["delete", "table", "inet", "de_agent"],
                                       ["flush", "table", "inet", "de_agent"]):
        units = {"de-net.service"} & installed
        action = "nft " + " ".join(args)
    elif program in {"rm", "mv", "chmod", "chown", "truncate", "unlink"}:
        for arg in args:
            path = Path(arg)
            if path.parent == Path("/etc/systemd/system") and path.name in installed:
                units.add(path.name)
            elif path.is_absolute() and any(
                path == root or root in path.parents
                for root in map(Path, ("/opt/digital-examen-computers", "/etc/digital-examen",
                                       "/usr/local/lib/digital-examen"))
            ):
                units.update({"de-agent.service"} & installed)
    return login, action, sorted(units)


def authorize_removal():
    payload = {'boot': 0, 'action': 'удаление подтверждено оператором сайта',
               'units': ['de-agent.service', 'de-health.timer'], 'unrecovered': []}
    answer = de_common.send_json(de_common.setting('DE_API_URL').rstrip('/') + '/api/computers/device/traffic', {
        'computer': de_common.computer(), 'login': 'root',
        'entries': [{'kind': 'alarm', 'at': int(time.time()),
                     'value': TAG + json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}],
    }, seconds=8)
    if answer.get('ok') is not True:
        raise ValueError('Не удалось зарегистрировать удаление агента')


def ensure_guard():
    import de_freeze
    if de_freeze.frozen():
        return
    with open(Path(de_common.RUN_DIR) / 'update.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        changed = False
        root = Path('/opt/digital-examen-computers')
        for source, target, mode in (
            (root / 'bin/de-health', Path('/usr/local/sbin/de-health'), 0o750),
            (root / 'systemd/de-health.service', Path('/etc/systemd/system/de-health.service'), 0o644),
            (root / 'systemd/de-health.timer', Path('/etc/systemd/system/de-health.timer'), 0o644),
        ):
            try:
                expected = source.read_text()
            except OSError:
                continue
            if de_common.read_file(str(target)) != expected.strip():
                de_common.write_file(str(target), expected, mode=mode)
                changed = True
        unit = 'de-health.timer'
        enabled = de_common.run(['systemctl', 'is-enabled', '--quiet', unit], 5)[0] == 0
        active = de_common.run(['systemctl', 'is-active', '--quiet', unit], 5)[0] == 0
        if not changed and enabled and active:
            return
        de_common.log('de-agent', 'восстановление проверки целостности')
        de_common.run(['systemctl', 'unmask', unit, 'de-health.service'], 5)
        if changed:
            de_common.run(['systemctl', 'daemon-reload'], 5)
        de_common.run(['systemctl', 'enable', '--now', unit], 5)
        report_recovery([unit])


def report_recovery(units):
    path = Path(de_common.STATE_DIR) / 'integrity-pending.json'
    try:
        pending = json.loads(path.read_text())
    except (OSError, ValueError):
        pending = None
    if units:
        pending = {'at': pending['at'] if pending else int(time.time()),
                   'units': sorted(set(units) | set(pending['units'] if pending else []))[:20]}
        de_common.write_file(str(path), json.dumps(pending), mode=0o600)
    if not pending:
        return
    installed = pending['units'][:5]
    unrecovered = [unit for unit in installed
                   if de_common.run(['systemctl', 'is-active', '--quiet', unit], 5)[0] != 0
                   or de_common.run(['systemctl', 'is-enabled', '--quiet', unit], 5)[0] != 0]
    payload = {'boot': 0, 'action': 'контроль целостности и восстановление',
               'units': installed, 'unrecovered': unrecovered}
    try:
        answer = de_common.send_json(de_common.setting('DE_API_URL').rstrip('/') + '/api/computers/device/traffic', {
            'computer': de_common.computer(), 'login': 'root',
            'entries': [{'kind': 'alarm', 'at': pending['at'], 'value': TAG + json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}],
        }, seconds=8)
        if answer.get('ok') is True:
            path.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def main():
    api = de_common.setting("DE_API_URL").rstrip("/")
    name = de_common.computer()
    if not api.startswith("https://") or not name:
        return
    report_recovery(sys.argv[1:])
    installed = {path.name for path in Path("/opt/digital-examen-computers/systemd").glob("de-*")}
    since = "-1day"
    try:
        seen = json.loads(STATE.read_text())
    except (OSError, ValueError):
        since = "-5min"
        try:
            seen = json.loads((Path(de_common.RUN_DIR) / STATE.name).read_text())
        except (OSError, ValueError):
            seen = []
        de_common.write_file(str(STATE), json.dumps(seen), mode=0o600)
    cursor_file = Path(de_common.STATE_DIR) / 'integrity-journal-cursor'
    cursor = de_common.read_file(str(cursor_file))
    selector = ['--after-cursor=' + cursor] if cursor else ['--since=' + since]
    command = ['journalctl', '-t', 'sudo', '-o', 'json', '--no-pager']
    code, rows = de_common.run(command + selector, 10)
    if code and cursor:
        code, rows = de_common.run(command + ['--since=-5min'], 10)
    if code != 0:
        return
    boot = next((int(line.split()[1]) for line in de_common.read_file("/proc/stat").splitlines()
                 if line.startswith("btime ")), 0)
    complete = True
    last_cursor = cursor
    for row in rows.splitlines():
        try:
            event = json.loads(row)
            identifier = event["__CURSOR"]
            last_cursor = identifier
            stamp = int(event["__REALTIME_TIMESTAMP"]) // 1_000_000
            login, action, units = intervention(event["MESSAGE"], installed)
        except (ValueError, KeyError, TypeError):
            continue
        if not login or not units or identifier in seen:
            continue
        unrecovered = [unit for unit in units[:5]
                       if (de_common.run(["systemctl", "is-active", "--quiet", unit], 5)[0] != 0
                           or de_common.run(["systemctl", "is-enabled", "--quiet", unit], 5)[0] != 0)]
        payload = json.dumps({"boot": boot if stamp >= boot else 0, "action": action,
                              "units": units[:5], "unrecovered": unrecovered},
                             separators=(",", ":"))
        try:
            answer = de_common.send_json(api + "/api/computers/device/traffic", {
                "computer": name, "login": login,
                "entries": [{"kind": "alarm", "at": stamp, "value": TAG + payload}],
            }, seconds=8)
        except (OSError, ValueError):
            complete = False
            continue
        if answer.get("ok") is True:
            seen.append(identifier)
            de_common.write_file(str(STATE), json.dumps(seen[-4096:]), mode=0o600)
        else:
            complete = False
    if complete and last_cursor and last_cursor != cursor:
        de_common.write_file(str(cursor_file), last_cursor, mode=0o600)


if __name__ == "__main__":
    main()
