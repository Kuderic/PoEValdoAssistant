"""Mouse buttons as hotkeys: read by polling (never hooked), fired once on
the press edge, and never left or right click."""

from __future__ import annotations

import asyncio
import threading

import pytest

from sniper import hotkey as hotkey_mod
from sniper.hotkey import Hotkey, KeyHook, mouse_combo, trigger_key

MIDDLE, X1, X2 = 0x04, 0x05, 0x06
CTRL, SHIFT = 0x11, 0x10


@pytest.fixture
def buttons(monkeypatch):
    """A scripted set of held buttons/keys and a mouse watch stepped by
    hand (no thread)."""
    held: set[int] = set()
    monkeypatch.setattr(hotkey_mod, "_key_down", lambda vk: vk in held)
    watch = hotkey_mod._MouseWatch()
    monkeypatch.setattr(watch, "_start", lambda: None)
    monkeypatch.setattr(hotkey_mod, "_mouse", watch)

    class Buttons:
        def hold(self, *vks):
            held.update(vks)

        def press(self, *vks):
            held.update(vks)
            watch.poll_once()

        def release(self, *vks):
            held.difference_update(vks)
            watch.poll_once()

        def click(self, vk):
            self.press(vk)
            self.release(vk)

        def poll(self):
            watch.poll_once()

    return Buttons()


@pytest.fixture
def counted(monkeypatch):
    calls: list[object] = []
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", lambda coro, loop: calls.append(coro))
    running = threading.Event()
    running.set()

    def build(combo, name="press", slot="primary"):
        return Hotkey(combo, object(), lambda: name, running, slot=slot)

    return build, calls, running


# ---------------------------------------------------------------- the names


@pytest.mark.parametrize(
    ("combo", "vk"),
    [("mouse3", MIDDLE), ("middle", MIDDLE), ("mouse4", X1), ("Mouse4", X1), ("x2", X2)],
)
def test_mouse_buttons_are_recognised(combo, vk):
    assert mouse_combo(combo) == (vk, ())
    assert trigger_key(combo) == ("mouse", vk)


def test_a_keyboard_combo_is_not_a_mouse_combo():
    assert mouse_combo("ctrl+f5") is None
    assert mouse_combo("left") is None  # the arrow key, not a click


def test_modifiers_combine_with_a_mouse_button():
    assert mouse_combo("ctrl+shift+mouse5") == (X2, ((CTRL,), (SHIFT,)))


@pytest.mark.parametrize(
    ("combo", "error"),
    [
        ("mouse1", "left and right click"),
        ("ctrl+mouse2", "left and right click"),
        ("mouse4+f5", "must be the last key"),
        ("f5+mouse4", "combines only with ctrl, shift, alt or win"),
    ],
)
def test_unbindable_mouse_combos_are_refused(combo, error):
    with pytest.raises(ValueError, match=error):
        mouse_combo(combo)
    assert trigger_key(combo) is None


# ------------------------------------------------------------ one press, once


def test_a_side_button_fires_once_per_press(buttons, counted):
    build, calls, _running = counted
    hk = build("mouse4")
    buttons.press(X1)
    for _ in range(5):  # held across many polls: still one press
        buttons.poll()
    assert calls == ["press"]
    buttons.release(X1)
    buttons.click(X1)
    assert calls == ["press", "press"]
    buttons.click(X2)  # the other side button: not this key
    assert len(calls) == 2
    hk.unregister()
    buttons.click(X1)
    assert len(calls) == 2


def test_a_button_held_as_it_is_bound_is_not_a_press(buttons, counted):
    build, calls, _running = counted
    buttons.press(X1)
    hk = build("mouse4")
    buttons.poll()
    assert calls == []
    buttons.release(X1)
    buttons.click(X1)
    assert calls == ["press"]
    hk.unregister()


def test_a_mouse_combo_needs_its_modifier(buttons, counted):
    build, calls, _running = counted
    hk = build("ctrl+mouse5")
    buttons.click(X2)
    assert calls == []
    buttons.press(CTRL)
    buttons.click(X2)
    buttons.release(CTRL)
    assert calls == ["press"]
    hk.unregister()


def test_nothing_fires_while_poe_is_not_running(buttons, counted):
    build, calls, running = counted
    hk = build("mouse4")
    running.clear()
    buttons.click(X1)
    assert calls == []
    hk.unregister()


def test_both_teleport_keys_can_be_mouse_buttons(buttons, counted):
    build, calls, _running = counted
    first = build("mouse4", "first")
    second = build("mouse5", "second", slot="secondary")
    buttons.click(X2)
    buttons.click(X1)
    assert calls == ["second", "first"]
    first.unregister()
    second.unregister()


def test_rebinding_moves_between_keyboard_and_mouse(buttons, counted):
    build, calls, _running = counted
    hk = build("f9")
    assert hk.rebind("mouse4") is None
    buttons.click(X1)
    assert calls == ["press"]
    assert hk.rebind("mouse1") is not None  # refused: mouse4 stays
    buttons.click(X1)
    assert len(calls) == 2
    assert hk.rebind("") is None
    buttons.click(X1)
    assert len(calls) == 2
    hk.unregister()


def test_the_close_key_can_be_a_mouse_button(buttons):
    pressed: list[int] = []
    key = KeyHook("mouse5", lambda: pressed.append(1), name="popup_key")
    buttons.click(X2)
    assert pressed == [1]
    assert "left and right click" in key.rebind("mouse2")
    key.unregister()


def test_the_watch_survives_a_failing_callback(buttons, monkeypatch):
    logged = []
    monkeypatch.setattr(hotkey_mod, "event", lambda name, **f: logged.append(name))
    watch = hotkey_mod._mouse
    pressed: list[int] = []
    watch.add(X1, (), lambda: 1 / 0)
    watch.add(X2, (), lambda: pressed.append(1))
    # before each poll: 1st X1 goes down (its callback raises), 2nd X2 goes
    # down (fires if the loop lived on), 3rd ends the loop
    steps = iter([lambda: buttons.hold(X1), lambda: buttons.hold(X2)])

    def sleep(_s):
        step = next(steps, None)
        if step is None:
            raise SystemExit
        step()

    monkeypatch.setattr(hotkey_mod.time, "sleep", sleep)
    with pytest.raises(SystemExit):
        watch._run()
    assert logged == ["mouse_hotkey_error"]
    assert pressed == [1]  # still polling after the failure
