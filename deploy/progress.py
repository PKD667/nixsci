"""Progress for `nixsci deploy -v`: one line per phase on stderr, a spinner on a terminal.

Off by default: `enable()` is called only when -v is given, and every `step()` is a no-op
otherwise, so stdout (the JSON a command prints) is never touched. On a terminal the active
steps are redrawn in place with a spinner; elsewhere (a pipe, a log, NO_COLOR set) each step
prints a plain `start` and `done` line, with no escape codes.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
from typing import Iterator

FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_enabled = False
_lock = threading.Lock()
_active: dict[int, tuple[str, float]] = {}
_drawn = 0  # lines of the active block currently on screen
_next = 0
_thread: threading.Thread | None = None
_stop = threading.Event()


def _tty() -> bool:
    return sys.stderr.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"


def enable() -> None:
    global _enabled, _thread
    _enabled = True
    if _tty() and _thread is None:
        _thread = threading.Thread(target=_spin, daemon=True)
        _thread.start()


def _write(text: str) -> None:
    sys.stderr.write(text)
    sys.stderr.flush()


def _block(frame: str) -> str:
    """Redraw the active steps in place: move up over the last block, print each active step."""
    global _drawn
    out = ""
    if _drawn:
        out += f"\x1b[{_drawn}A"
    lines = [
        f"  \x1b[36m{frame}\x1b[0m {label} \x1b[2m{time.monotonic() - t0:5.1f}s\x1b[0m\x1b[K"
        for label, t0 in _active.values()
    ]
    for line in lines:
        out += line + "\n"
    _drawn = len(lines)
    return out


def _spin() -> None:
    i = 0
    while not _stop.wait(0.1):
        with _lock:
            if _active:
                _write(_block(FRAMES[i % len(FRAMES)]))
        i += 1


def _clear() -> None:
    global _drawn
    if _drawn:
        _write(f"\x1b[{_drawn}A" + "\x1b[J")
        _drawn = 0


@contextlib.contextmanager
def step(label: str) -> Iterator[None]:
    """Show `label` while the block runs; print it as done (with its time) when it returns."""
    if not _enabled:
        yield
        return
    global _next
    with _lock:
        key = _next
        _next += 1
        t0 = time.monotonic()
        if _tty():
            _active[key] = (label, t0)
        else:
            _write(f"  … {label}\n")
    ok = False
    try:
        yield
        ok = True
    finally:
        elapsed = time.monotonic() - t0
        with _lock:
            if _tty():
                _active.pop(key, None)
                _clear()
                mark = "\x1b[32m✓\x1b[0m" if ok else "\x1b[31m✗\x1b[0m"
                _write(f"  {mark} {label} \x1b[2m{elapsed:.1f}s\x1b[0m\n")
                if _active:
                    _write(_block(FRAMES[0]))
            else:
                mark = "done" if ok else "failed"
                _write(f"  {mark} {label} ({elapsed:.1f}s)\n")


def disable() -> None:
    """Stop the spinner and leave the cursor below the last block."""
    global _enabled, _thread
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=1)
    _thread = None
    _stop.clear()
    _enabled = False
    with _lock:
        _active.clear()
        _clear()
