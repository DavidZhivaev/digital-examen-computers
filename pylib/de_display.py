import json
import re
import subprocess
import threading
import time


X11_GEOMETRY = threading.local()


def primary_x11(env=None):
    key = tuple((name, (env or {}).get(name)) for name in ("DISPLAY", "XAUTHORITY"))
    now = time.monotonic()
    cached = getattr(X11_GEOMETRY, "value", None)
    if cached and cached[0] == key and cached[1] > now:
        return cached[2]
    try:
        result = subprocess.run(["xrandr", "--query"], env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=3, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    box = xrandr_primary(result.stdout.decode("utf-8", "replace"))
    if box:
        X11_GEOMETRY.value = (key, now + 10, box)
    return box


def xrandr_primary(text):
    outputs = []
    for line in text.splitlines():
        match = re.match(r"^\S+ connected (primary )?(\d+)x(\d+)([+-]\d+)([+-]\d+)\b", line)
        if match:
            primary, width, height, x, y = match.groups()
            outputs.append((bool(primary), (int(x), int(y), int(width), int(height))))
    if not outputs:
        return None
    return next((box for primary, box in outputs if primary), outputs[0][1])


def kscreen_layout(text):
    outputs = []
    try:
        for output in json.loads(text)["outputs"]:
            if not output.get("connected") or not output.get("enabled"):
                continue
            mode = next((item for item in output.get("modes", [])
                         if item["id"] == output.get("currentModeId")), None)
            size = mode["size"] if mode else output["size"]
            scale = float(output.get("scale", 1))
            width, height = size["width"], size["height"]
            if mode and output.get("rotation", 1) in (2, 8):
                width, height = height, width
            if mode:
                width, height = round(width / scale), round(height / scale)
            x, y = output["pos"]["x"], output["pos"]["y"]
            outputs.append((output.get("primary") or output.get("priority") == 1,
                            (x, y, width, height)))
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    if not outputs:
        return None
    box = next((box for primary, box in outputs if primary), outputs[0][1])
    left = min(item[1][0] for item in outputs)
    top = min(item[1][1] for item in outputs)
    right = max(x + width for _, (x, y, width, height) in outputs)
    bottom = max(y + height for _, (x, y, width, height) in outputs)
    x, y, width, height = box
    return (x - left, y - top, width, height), (right - left, bottom - top)


def crop_primary(picture, layout):
    if not layout:
        return None
    (x, y, width, height), (total_width, total_height) = layout
    if min(width, height, total_width, total_height) <= 0:
        return None
    if (width, height) == (total_width, total_height):
        return picture
    sx, sy = picture.width / total_width, picture.height / total_height
    if abs(sx / sy - 1) > 0.05:
        return None
    return picture.crop((round(x * sx), round(y * sy), round((x + width) * sx), round((y + height) * sy)))
