import ctypes
import os
import threading
import time

SYNCFS = ctypes.CDLL(None, use_errno=True).syncfs
SYNCFS.argtypes = (ctypes.c_int,)
SYNCFS.restype = ctypes.c_int
CHANGED = threading.Condition()
PENDING = []
WORKER = None


def flush(path):
    descriptor = os.open(path, os.O_DIRECTORY)
    try:
        if SYNCFS(descriptor):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    finally:
        os.close(descriptor)


def run():
    while True:
        with CHANGED:
            CHANGED.wait_for(lambda: bool(PENDING))
        time.sleep(.05)
        with CHANGED:
            batch = PENDING[:]
            PENDING.clear()
        errors = {}
        for path in {item[0] for item in batch}:
            try:
                flush(path)
            except OSError as error:
                errors[path] = error
        for path, done, result in batch:
            result.append(errors.get(path))
            done.set()


def commit(path):
    global WORKER
    done = threading.Event()
    result = []
    with CHANGED:
        PENDING.append((path, done, result))
        if WORKER is None or not WORKER.is_alive():
            WORKER = threading.Thread(target=run, daemon=True)
            WORKER.start()
        CHANGED.notify()
    if not done.wait(15):
        raise OSError('превышено время подтверждения записи на диск')
    if result[0] is not None:
        raise result[0]
