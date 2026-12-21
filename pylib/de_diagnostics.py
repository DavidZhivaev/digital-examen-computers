import os
from pathlib import Path
import re
import socket
import time

import de_common

UNITS = ('de-agent.service', 'de-screen.service', 'de-net.service', 'de-inspect.service',
         'de-health.timer', 'de-update.timer')


def redact(text):
    for kind in ('proxy', 'screen'):
        try:
            value = de_common.secret(kind)
        except (OSError, KeyError):
            value = ''
        if value:
            text = text.replace(value, '[СКРЫТО]')
    text = re.sub(r'(?i)(authorization\s*[:=]\s*bearer\s+)\S+', r'\1[СКРЫТО]', text)
    text = re.sub(r'(?i)(\b[\w-]*(?:password|passwd|token|secret)[\w-]*[ \t=:]+)(?:"[^"]*"|\x27[^\x27]*\x27|[^\s;]+)', r'\1[СКРЫТО]', text)
    return re.sub(r'(://)[^\s/@:]+:[^\s/@]+@', r'\1[СКРЫТО]@', text)


def collect():
    lines = [socket.gethostname(), time.strftime('%Y-%m-%d %H:%M:%S %z'),
             'Версия: ' + de_common.read_file(os.path.join(de_common.STATE_DIR, 'installed-revision')),
             'Видимая консоль: ' + de_common.read_file('/sys/class/tty/tty0/active')]
    for title, command in (
        ('Службы', ['systemctl', 'show', '--property=Id,ActiveState,SubState,NRestarts', *UNITS]),
        ('Сеансы', [de_common.loginctl(), 'list-sessions', '--no-legend']),
        ('Журнал systemd', ['journalctl', '--no-pager', '-n', '250', '-o', 'short-iso',
                              *[arg for unit in UNITS for arg in ('-u', unit)]]),
    ):
        code, output = de_common.run(command, 4)
        lines.extend(['\n=== ' + title + ' ===', output[-70000:]])
    queue = Path(de_common.STATE_DIR) / 'screen-queue'
    try:
        files = list(queue.glob('*.frame'))
        size = sum(path.stat().st_size for path in files)
        lines.append('\nОчередь архива: %d кадров, %d байт' % (len(files), size))
    except OSError:
        lines.append('\nНе удалось прочитать очередь архива')
    try:
        with open(de_common.LOG_FILE, 'rb') as source:
            source.seek(max(0, os.fstat(source.fileno()).st_size - 32000))
            lines.extend(['\n=== Журнал агента ===', source.read().decode('utf-8', 'replace')])
    except OSError:
        lines.append('\nЖурнал агента ещё не создан')
    return redact('\n'.join(lines))
