"""Has the player touched the keyboard or mouse? Used by the opt-in auto
travel's brake: after `auto_travel.max_unattended` automatic travels with no
input from the player, auto travel switches itself off.

Windows keeps the time of the last keyboard or mouse input in the session
(GetLastInputInfo); a mouse move counts. Input the app synthesizes itself
updates that time too: the ALT tap that lets it focus the game, the auto-buy
Ctrl+clicks and the typed /hideout. Every such injection runs inside
`injecting()`, and an input time that falls inside one (plus a short pad) is
the app's own, not the player's.

Polled (`InputWatch.poll`), never hooked: a low-level mouse hook would make
the cursor stutter (see sniper.hotkey). Cheap: one syscall per poll.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager

# an input stamped this soon after an injection ended is still the injection
# (GetTickCount ticks every ~16 ms; keybd_event can land a little late)
INJECT_PAD_S = 0.3

_lock = threading.Lock()
# [start, end] monotonic of each recent injection; end is None while running
_injections: deque[list] = deque(maxlen=64)


@contextmanager
def injecting() -> Iterator[None]:
    """Wrap any synthesized keyboard/mouse input, so the input watch does not
    mistake it for the player."""
    entry: list = [time.monotonic(), None]
    with _lock:
        _injections.append(entry)
    try:
        yield
    finally:
        entry[1] = time.monotonic()


def is_ours(t: float) -> bool:
    """Whether an input at monotonic time `t` was one the app injected."""
    now = time.monotonic()
    with _lock:
        spans = list(_injections)
    for start, end in spans:
        if start - 0.05 <= t <= (now if end is None else end) + INJECT_PAD_S:
            return True
    return False


def last_input() -> tuple[int, float] | None:
    """(stamp, monotonic time) of the session's last keyboard/mouse input.
    `stamp` (GetLastInputInfo's tick count) changes only on new input, so it
    is what tells input apart; the time is estimated from the idle span.
    None off Windows or on a Win32 failure."""
    if sys.platform != "win32":
        return None

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    try:
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        now_tick = ctypes.windll.kernel32.GetTickCount()
    except (AttributeError, OSError):
        return None
    idle_ms = (now_tick - info.dwTime) & 0xFFFFFFFF  # the tick count wraps at 49.7 days
    return info.dwTime, time.monotonic() - idle_ms / 1000


class InputWatch:
    """Reports player input since the previous poll. The first poll only
    takes the baseline."""

    def __init__(self, read: Callable[[], tuple[int, float] | None] = last_input):
        self._read = read
        reading = read()
        self._stamp = None if reading is None else reading[0]

    def poll(self) -> bool:
        reading = self._read()
        if reading is None:
            return False
        stamp, t = reading
        if stamp == self._stamp:
            return False
        first = self._stamp is None
        self._stamp = stamp
        return not first and not is_ours(t)
