"""TELEPORT AGAIN: a travel pressed inside a map does not go off, and the
trade site disables that listing's Travel button. While the traveled listing
stays on the card, the button offers to travel to it again (the app has the
tab refresh the row and click Travel once) - after the double-tap window,
never before."""

from __future__ import annotations

import time
import tkinter as tk

import pytest
from conftest import make_config
from test_jackpot_sound import view

from sniper import overlay as overlay_mod
from sniper.alerts import RETRAVEL_GAP_S
from sniper.bus import AlertsChanged, Bus, Traveled
from sniper.overlay import Overlay


@pytest.fixture
def ov():
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    o = Overlay(root, Bus(), make_config())
    o._play_sound = lambda kind="valdo": None
    o.travels = []
    o._on_travel = o.travels.append
    yield o
    root.destroy()


def drain(ov, *events) -> None:
    for ev in events:
        ov._bus.put(ev)
    ov._drain_once()


def traveled(ov, lid="L1") -> None:
    v = view(lid)
    drain(ov, AlertsChanged((v,), new_alert=True, new_view=v))
    drain(ov, AlertsChanged((), new_alert=False), Traveled(v))


def let_the_double_tap_window_pass(ov) -> None:
    ov._pinned_at -= RETRAVEL_GAP_S + 0.1
    ov._render_alerts()


def click_button(ov) -> None:
    """What the button's <Button-1> binding runs (a synthetic event does not
    reliably reach a widget of a withdrawn test window)."""
    if ov._travel_enabled:
        ov._click_top()


def test_just_traveled_the_button_is_inert(ov):
    traveled(ov)
    assert ov._travel_text.cget("text") == "TRAVELING…"
    click_button(ov)
    assert ov.travels == []


def test_then_it_offers_to_teleport_again_with_the_hotkey(ov):
    traveled(ov)
    let_the_double_tap_window_pass(ov)
    assert ov._travel_text.cget("text") == "TELEPORT AGAIN"
    assert ov._travel_key.winfo_manager() == "pack"  # the hotkey does it too
    click_button(ov)
    assert ov.travels == ["L1"]  # the app re-travels it (refresh + one click)


def test_the_button_flips_by_itself_after_the_window(ov, monkeypatch):
    monkeypatch.setattr(overlay_mod, "RETRAVEL_GAP_S", 0.05)
    traveled(ov)
    assert ov._travel_text.cget("text") == "TRAVELING…"
    end = time.monotonic() + 1.0
    while ov._travel_text.cget("text") != "TELEPORT AGAIN" and time.monotonic() < end:
        ov._root.update()
        time.sleep(0.01)
    assert ov._travel_text.cget("text") == "TELEPORT AGAIN"


def test_with_a_live_alert_queued_the_hotkey_is_not_shown_on_it(ov):
    traveled(ov)
    nxt = view("L2")
    drain(ov, AlertsChanged((nxt,), new_alert=True, new_view=nxt))
    let_the_double_tap_window_pass(ov)
    assert ov._travel_text.cget("text") == "TELEPORT AGAIN"
    assert ov._travel_key.winfo_manager() == ""  # the hotkey takes L2
    click_button(ov)
    assert ov.travels == ["L1"]


def test_a_fresh_alert_reads_teleport_with_its_key(ov):
    v = view("L1")
    drain(ov, AlertsChanged((v,), new_alert=True, new_view=v))
    assert ov._travel_text.cget("text") == "TELEPORT"
    assert ov._travel_key.winfo_manager() == "pack"
