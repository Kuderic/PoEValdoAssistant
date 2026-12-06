"""Global hotkey. The `keyboard` callback runs on its hook thread and does
two cheap things only: check the PoE-running gate and hand off to the
asyncio loop. Everything else (alert consumption, the single click_travel,
window focus) happens on the loop via App.hotkey_pressed.

One physical press schedules exactly one hotkey_pressed() call; the
AlertStore's consume semantics guarantee at most one click per press.

The combo's trigger key (its last key) is hooked directly rather than through
`keyboard.add_hotkey`, for two reasons found in keyboard 0.13.5:
- add_hotkey only matches when the keys held are EXACTLY the combo, so a
  press while Shift, Ctrl, Alt or a skill key happened to be down (shift-
  clicking currency, moving items) was silently dropped - no log line at all.
  Here extra keys are ignored; the combo's own modifiers must still be held.
- add_hotkey fires on every auto-repeat key-down, so holding the key fired
  several presses (with `consume: top`, several alerts). Here only the first
  key-down counts until the key is released.

Mouse buttons (middle and the two side buttons; never left or right click,
or every click would travel) are READ, not hooked: one background thread
polls their state every 10 ms (GetAsyncKeyState) and fires on the press
edge, the same once-per-press rule. A low-level mouse hook would run Python
on every mouse movement system-wide and stutter the cursor in game whenever
the GIL is busy; polling three buttons costs nothing and adds at most
10 ms. Like a key, the button still reaches the game.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
import time
from collections.abc import Callable, Coroutine

import keyboard

from sniper.logging_setup import event


class HotkeyError(Exception):
    pass


# mouse button names -> virtual key. Middle and the side buttons only.
MOUSE_BUTTONS = {
    "mouse3": 0x04,  # VK_MBUTTON
    "middle": 0x04,
    "mmb": 0x04,
    "mouse4": 0x05,  # VK_XBUTTON1, the "back" side button
    "xbutton1": 0x05,
    "x1": 0x05,
    "mouse5": 0x06,  # VK_XBUTTON2, the "forward" side button
    "xbutton2": 0x06,
    "x2": 0x06,
}
# left and right click: every click (or every move) would fire it
MOUSE_REFUSED = {"mouse1", "mouse2", "lmb", "rmb", "leftclick", "rightclick"}
# what a mouse button can be combined with (any of each group held)
MODIFIER_VKS = {
    "ctrl": (0x11,),
    "control": (0x11,),
    "shift": (0x10,),
    "alt": (0x12,),
    "win": (0x5B, 0x5C),
    "windows": (0x5B, 0x5C),
}
MOUSE_POLL_S = 0.01


def mouse_combo(combo: str) -> tuple[int, tuple[tuple[int, ...], ...]] | None:
    """(button vk, modifier vk groups) when `combo` ends in a mouse button;
    None for a keyboard combo. Raises ValueError for left/right click, a
    mouse button that is not the last key, or a modifier other than
    ctrl/shift/alt/win."""
    parts = [p.strip().lower() for p in combo.split("+")]
    *mods, last = parts
    if last.replace(" ", "") in MOUSE_REFUSED:
        raise ValueError("left and right click can't be hotkeys: every click would fire it")
    if last not in MOUSE_BUTTONS:
        if any(p in MOUSE_BUTTONS for p in mods):
            raise ValueError("a mouse button must be the last key of a combo")
        return None
    groups = []
    for m in mods:
        if m not in MODIFIER_VKS:
            raise ValueError(
                f"a mouse button combines only with ctrl, shift, alt or win, not {m!r}"
            )
        groups.append(MODIFIER_VKS[m])
    return MOUSE_BUTTONS[last], tuple(groups)


def _key_down(vk: int) -> bool:
    """Is the key/button `vk` held right now (any window focused)? Reads
    state only; False off Windows."""
    if sys.platform != "win32":
        return False
    import ctypes

    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)


class _MouseWatch:
    """The one thread polling mouse-button hotkeys. Started on the first
    registration; a daemon that idles cheaply once all are removed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[int, list] = {}  # id -> [vk, groups, on_press, held]
        self._next = 0
        self._thread: threading.Thread | None = None

    def add(
        self, vk: int, groups: tuple[tuple[int, ...], ...], on_press: Callable[[], None]
    ) -> Callable[[], None]:
        # a button already held as it is bound is not a press
        entry = [vk, groups, on_press, _key_down(vk)]
        with self._lock:
            self._next += 1
            key = self._next
            self._entries[key] = entry
            self._start()

        def remove() -> None:
            with self._lock:
                self._entries.pop(key, None)

        return remove

    def _start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="mouse-hotkeys", daemon=True)
            self._thread.start()

    def poll_once(self) -> None:
        with self._lock:
            entries = list(self._entries.values())
        down: dict[int, bool] = {}
        for entry in entries:
            vk, groups, on_press, held = entry
            if vk not in down:
                down[vk] = _key_down(vk)
            if not down[vk]:
                entry[3] = False
                continue
            if held:
                continue  # still the same press
            entry[3] = True
            if all(any(_key_down(m) for m in group) for group in groups):
                on_press()

    def _run(self) -> None:
        while True:
            time.sleep(MOUSE_POLL_S)
            try:
                self.poll_once()
            except Exception as e:  # never let one bad callback end the watch
                with contextlib.suppress(Exception):
                    event("mouse_hotkey_error", reason=repr(e))


_mouse = _MouseWatch()


def check_combo(combo: str) -> None:
    """Raise ValueError unless `combo` can be bound (a key, a key combo, or
    a mouse button with modifiers)."""
    if mouse_combo(combo) is None:
        keyboard.parse_hotkey(combo)


def _hook_combo(combo: str, on_press: Callable[[], None]) -> Callable[[], None]:
    """Hook `combo`; returns the function that removes the hook. Raises
    ValueError for a combo keyboard cannot parse or a multi-step one."""
    mouse = mouse_combo(combo)
    if mouse is not None:
        return _mouse.add(*mouse, on_press)
    steps = keyboard.parse_hotkey(combo)
    if len(steps) != 1:
        raise ValueError("multi-step hotkeys (keys separated by a comma) are not supported")
    *modifiers, trigger = steps[0]
    held = {"down": False}

    def on_key(e) -> None:
        if e.event_type == keyboard.KEY_UP:
            held["down"] = False
            return
        if held["down"]:
            return  # auto-repeat while the key is held: still the same press
        held["down"] = True
        if all(any(keyboard.is_pressed(code) for code in codes) for codes in modifiers):
            on_press()

    return keyboard.hook_key(tuple(trigger), on_key)


class Hotkey:
    """The teleport key. There can be two (the hotkey and an optional second
    one): each is its own Hotkey with its own hook, and a press of either is
    one user input driving one `coro_factory()` call. `slot` only names the
    key in the logs. An empty combo hooks nothing (the second key unset);
    the primary is never empty (config and the settings panel refuse it)."""

    def __init__(
        self,
        combo: str,
        loop: asyncio.AbstractEventLoop,
        coro_factory: Callable[[], Coroutine],
        poe_running: threading.Event,
        slot: str = "primary",
    ):
        self._combo = combo.strip()
        self._loop = loop
        self._coro_factory = coro_factory
        self._poe_running = poe_running
        self._slot = slot
        self._remove: Callable[[], None] | None = None
        if not self._combo:
            return
        try:
            self._remove = _hook_combo(self._combo, self._on_press)
        except Exception as e:  # registration can fail without elevation
            raise HotkeyError(
                f"could not register global hotkey {combo!r}: {e}. "
                "Try running from an elevated terminal."
            ) from e
        event("hotkey_registered", combo=self._combo, slot=slot)

    def _on_press(self) -> None:
        """Keyboard hook thread. Keep this tiny and non-blocking."""
        if not self._poe_running.is_set():
            event("hotkey_ignored", reason="poe_not_running", combo=self._combo, slot=self._slot)
            return
        asyncio.run_coroutine_threadsafe(self._coro_factory(), self._loop)

    def rebind(self, combo: str) -> str | None:
        """Swap the hotkey combo live (settings panel); "" unhooks it.
        Returns an error message on failure (old combo stays active), None
        on success."""
        combo = combo.strip()
        if combo == self._combo:
            return None
        if combo:
            try:
                check_combo(combo)  # reject a bad name before unhooking
            except Exception as e:
                return f"invalid hotkey {combo!r}: {e}"
        # Old hook off BEFORE the new one goes on: keyboard keys its removal
        # bookkeeping by key, so two live hooks on the same trigger key (a
        # rebind from ` to ctrl+`) would break the second removal.
        self.unregister()
        try:
            if combo:
                self._remove = _hook_combo(combo, self._on_press)
        except Exception as e:
            if self._combo:
                self._remove = _hook_combo(self._combo, self._on_press)
            return f"invalid hotkey {combo!r}: {e}"
        self._combo = combo
        event("hotkey_rebound", combo=combo, slot=self._slot)
        return None

    @property
    def combo(self) -> str:
        return self._combo

    def unregister(self) -> None:
        if self._remove is not None:
            self._remove()
            self._remove = None


def trigger_key(combo: str) -> tuple | None:
    """The scan codes of a combo's trigger (last) key - ("mouse", vk) for a
    mouse button; None if it does not parse. Two hooks must never share
    one: keyboard keys a hook's removal by its trigger, so removing the
    second would fail (see Hotkey.rebind); and one button driving two
    teleport keys would be two travels from one press."""
    try:
        mouse = mouse_combo(combo)
        if mouse is not None:
            return ("mouse", mouse[0])
        steps = keyboard.parse_hotkey(combo)
    except Exception:
        return None
    return tuple(steps[0][-1]) if len(steps) == 1 else None


class KeyHook:
    """A global key for a LOCAL action - closing the alert pop-up - never a
    server action. The key is not swallowed: the game still gets it (Esc
    still closes its panels). `on_press` runs on keyboard's hook thread, so
    it must be tiny and non-blocking. An empty combo hooks nothing."""

    def __init__(self, combo: str, on_press: Callable[[], None], name: str = "key"):
        self._name = name
        self._on_press = on_press
        self._combo = ""
        self._remove: Callable[[], None] | None = None
        error = self.rebind(combo)
        if error:
            raise ValueError(error)

    @property
    def combo(self) -> str:
        return self._combo

    def rebind(self, combo: str) -> str | None:
        """Swap the key live. Returns an error (the old key stays) or None."""
        combo = combo.strip()
        if combo == self._combo and (self._remove is not None or not combo):
            return None
        if combo:
            try:
                check_combo(combo)
            except Exception as e:
                return f"invalid key {combo!r}: {e}"
        old = self._combo
        self.unregister()  # off before on: the same trigger may be re-hooked
        try:
            if combo:
                self._remove = _hook_combo(combo, self._on_press)
        except Exception as e:
            if old:
                self._remove = _hook_combo(old, self._on_press)
            return f"invalid key {combo!r}: {e}"
        self._combo = combo
        event(f"{self._name}_bound", combo=combo)
        return None

    def unregister(self) -> None:
        if self._remove is not None:
            self._remove()
            self._remove = None
