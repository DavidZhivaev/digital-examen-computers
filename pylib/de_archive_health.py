import os
import time

import de_common

CAPTURE = os.path.join(de_common.RUN_DIR, "screen-archive-capture")
UPLOAD = os.path.join(de_common.RUN_DIR, "screen-archive-upload")
QUEUE = os.path.join(de_common.STATE_DIR, "screen-queue")


def mark_capture(session):
    de_common.write_file(CAPTURE, session, mode=0o600)


def mark_upload():
    de_common.write_file(UPLOAD, "1", mode=0o600)


def timestamp(path, session=None):
    try:
        with open(path) as source:
            if session is not None and source.read().strip() != session:
                return 0
            return os.fstat(source.fileno()).st_mtime
    except OSError:
        return 0


def has_pending():
    try:
        with os.scandir(QUEUE) as entries:
            return any(entry.name.endswith(".frame") and entry.is_file() for entry in entries)
    except OSError:
        return False


class ArchiveWatchdog:
    def __init__(self):
        self.session = None
        self.session_since = 0
        self.pending_since = 0
        self.last_restart = 0
        self.server_seen = 0

    def confirmed_server(self, now=None):
        self.server_seen = time.time() if now is None else now

    def check(self, session, enabled, now=None):
        now = time.time() if now is None else now
        if not enabled:
            self.session = None
            self.pending_since = 0
            return {"archive_expected": 0, "archive_pending": 0, "archive_stale": 0}
        if session != self.session:
            self.session = session
            self.session_since = now
        capture_age = max(0, now - max(self.session_since, timestamp(CAPTURE, session))) if session else 0
        pending = has_pending()
        if pending and not self.pending_since:
            self.pending_since = now
        elif not pending:
            self.pending_since = 0
        upload_age = max(0, now - max(self.pending_since, timestamp(UPLOAD))) if pending else 0
        stalled_capture = bool(session and capture_age >= 60)
        stalled_upload = pending and upload_age >= 120
        if (stalled_capture or (stalled_upload and now - self.server_seen < 30)) and now - self.last_restart >= 90:
            self.last_restart = now
            de_common.log("de-agent", "перезапуск архива: " + ("нет сохранённых кадров" if stalled_capture else "нет подтверждения загрузки"))
            de_common.run(["systemctl", "--no-block", "restart", "de-screen.service"], 5)
        return {"archive_expected": int(bool(session)), "archive_pending": int(pending),
                "archive_capture_age": round(capture_age), "archive_upload_age": round(upload_age),
                "archive_stale": int(stalled_capture or stalled_upload)}
