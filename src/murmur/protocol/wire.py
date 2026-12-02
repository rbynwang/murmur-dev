"""The wire log: one JSON line per signed message a service sends or receives, for a person to read the evening back.

A service that plays the same days again and again would fill the disk with it, so a log over MAX_WIRE_BYTES is cut down to its end,
KEEP_WIRE_BYTES from a line's start on: when it is opened, and again every CHECK_EVERY lines written. The new file is written whole beside
the old one and takes its name in one step, so whoever reads the log's end (agents/community/conductor_waits.py) finds whole lines either way.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

MAX_WIRE_BYTES = 16_000_000                    # a wire log over this is cut down
KEEP_WIRE_BYTES = 2_000_000                    # what stays of it, from its end: far more than a reader takes (conductor_waits.TAIL)
CHECK_EVERY = 200                              # the lines written between two looks at the log's size

_path: str | None = None
_lock = threading.Lock()
_writes = 0


def open_log(path: str) -> None:
    global _path, _writes
    with _lock:
        _path, _writes = path, 0
        try:
            _cut()
        except OSError:                        # a log that can't be cut down is still a log to write to
            pass


def _cut() -> None:
    """Cuts the open log down to its end if it is over its size. Called with _lock held."""
    if not _path or not os.path.exists(_path):
        return
    size = os.path.getsize(_path)
    if size <= MAX_WIRE_BYTES:
        return
    with open(_path, "rb") as f:
        f.seek(max(0, size - KEEP_WIRE_BYTES))
        end = f.read()
    tmp = _path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(end[end.find(b"\n") + 1:])    # from the first whole line on
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, _path)


def note(direction: str, frm: str, to: str, action: str, body: dict[str, Any], ok: bool = True,
         sim: str | None = None) -> None:
    global _writes
    if not _path:
        return
    try:
        ctx = body.get("context") or {}
        rec = {"t": round(time.time(), 3), "dir": direction, "from": frm, "to": to, "action": action, "ok": ok,
               "sim": sim, "mid": ctx.get("messageId"), "signer": str(body.get("signer") or "")[:16],
               "sig": str(body.get("sig") or "")[:16], "sent": ctx.get("sentWall"), "message": body.get("message")}
        line = json.dumps(rec, separators=(",", ":"), default=str) + "\n"
        with _lock:
            with open(_path, "a") as f:
                f.write(line)
            _writes += 1
            if _writes % CHECK_EVERY == 0:
                _cut()
    except Exception:
        pass
