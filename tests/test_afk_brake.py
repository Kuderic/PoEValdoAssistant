"""The AFK brake: after auto_travel.max_unattended automatic travels with no
keyboard or mouse input from the player, auto travel switches itself off.
The app's own injected input (the focus ALT tap, the auto-buy clicks, the
typed /hideout) never counts as the player."""

from __future__ import annotations

import asyncio
import tkinter as tk
from dataclasses import replace

import pytest
from conftest import make_config
from test_autotravel import auto_app, feed

from sniper import playerinput
from sniper.auto import PendingPurchase
from sniper.bus import AutoAction, AutoSwitched, Bus
from sniper.config import (
    AutoTravelConfig,
    ConfigError,
    auto_travel_from_mapping,
    auto_travel_to_mapping,
    load_extra_overrides,
)
from sniper.gamewindow import GameRect
from sniper.overlay import Overlay

# ------------------------------------------------------------- input watch


class FakeReader:
    def __init__(self):
        self.reading: tuple[int, float] | None = (1, 0.0)

    def __call__(self):
        return self.reading


def test_new_input_is_seen_once_and_the_first_poll_is_the_baseline():
    reader = FakeReader()
    watch = playerinput.InputWatch(reader)
    assert watch.poll() is False  # nothing since the baseline
    reader.reading = (2, playerinput.time.monotonic())
    assert watch.poll() is True
    assert watch.poll() is False  # the same input is not news twice


def test_the_apps_own_injected_input_is_not_the_player():
    reader = FakeReader()
    watch = playerinput.InputWatch(reader)
    with playerinput.injecting():
        reader.reading = (2, playerinput.time.monotonic())
    assert watch.poll() is False
    # and just after it ends, still the injection (keybd_event lands late)
    reader.reading = (3, playerinput.time.monotonic())
    assert watch.poll() is False


def test_input_well_after_an_injection_is_the_player():
    reader = FakeReader()
    watch = playerinput.InputWatch(reader)
    with playerinput.injecting():
        pass
    reader.reading = (2, playerinput.time.monotonic() + playerinput.INJECT_PAD_S + 0.5)
    assert watch.poll() is True


def test_no_reading_means_no_input():
    reader = FakeReader()
    reader.reading = None
    watch = playerinput.InputWatch(reader)
    reader.reading = (5, 0.0)
    assert watch.poll() is False  # the first real reading is the baseline
    reader.reading = None
    assert watch.poll() is False


def test_the_real_reader_works_here():
    reading = playerinput.last_input()
    if reading is None:
        pytest.skip("not Windows")
    stamp, t = reading
    assert isinstance(stamp, int)
    assert t <= playerinput.time.monotonic()


# --------------------------------------------------------------------- config


def test_two_unattended_travels_by_default():
    assert AutoTravelConfig().max_unattended == 2
    assert auto_travel_to_mapping(AutoTravelConfig())["max_unattended"] == 2


@pytest.mark.parametrize(("raw", "want"), [(3, 3), (0, 0), (2.0, 2), ("4", 4)])
def test_max_unattended_takes_a_whole_number(raw, want):
    assert auto_travel_from_mapping({"max_unattended": raw}).max_unattended == want


@pytest.mark.parametrize("raw", [2.5, -1, 21, True, "lots"])
def test_a_bad_max_unattended_is_refused(raw):
    with pytest.raises(ConfigError, match="max_unattended"):
        auto_travel_from_mapping({"max_unattended": raw})


# ------------------------------------------------------------------------ App


def notes(bus):
    events = bus.drain()
    return (
        [e for e in events if isinstance(e, AutoSwitched)],
        [e.text for e in events if isinstance(e, AutoAction)],
    )


async def test_two_unattended_travels_switch_auto_travel_off(monkeypatch):
    app, bus, clicks = auto_app(monkeypatch, delay_s=0.0, cooldown_s=0.0)
    feed(app, "jp1", 40)
    await asyncio.sleep(0.05)
    assert app.auto.enabled
    feed(app, "jp2", 40)
    await asyncio.sleep(0.05)
    assert clicks == ["jp1", "jp2"]
    assert app.auto.enabled is False
    switched, texts = notes(bus)
    assert switched == [AutoSwitched(enabled=False, reason="unattended")]
    assert any("AUTO OFF" in t for t in texts)
    feed(app, "jp3", 40)  # nothing travels by itself any more
    await asyncio.sleep(0.05)
    assert clicks == ["jp1", "jp2"]


async def test_input_from_the_player_starts_the_count_over(monkeypatch):
    app, bus, clicks = auto_app(monkeypatch, delay_s=0.0, cooldown_s=0.0)
    feed(app, "jp1", 40)
    await asyncio.sleep(0.05)
    app._player_active("input")
    feed(app, "jp2", 40)
    await asyncio.sleep(0.05)
    assert app.auto.enabled  # one travel since the input
    feed(app, "jp3", 40)
    await asyncio.sleep(0.05)
    assert clicks == ["jp1", "jp2", "jp3"]
    assert app.auto.enabled is False


async def test_the_input_watch_feeds_the_count(monkeypatch):
    app, bus, clicks = auto_app(monkeypatch, delay_s=0.0, cooldown_s=0.0)
    monkeypatch.setattr("sniper.__main__.INPUT_POLL_S", 0.01)
    seen = iter([True])
    monkeypatch.setattr(app._input_watch, "poll", lambda: next(seen, False))
    app._auto_unattended = 1
    task = asyncio.create_task(app.input_watch_loop())
    await asyncio.sleep(0.05)
    task.cancel()
    assert app._auto_unattended == 0


async def test_a_hotkey_press_is_the_player_too(monkeypatch):
    app, bus, clicks = auto_app(monkeypatch, delay_s=0.0, cooldown_s=0.0)
    app._auto_unattended = 1
    await app.hotkey_pressed()
    assert app._auto_unattended == 0


async def test_zero_never_switches_off(monkeypatch):
    app, bus, clicks = auto_app(monkeypatch, delay_s=0.0, cooldown_s=0.0, max_unattended=0)
    for lid in ("jp1", "jp2", "jp3"):
        feed(app, lid, 40)
        await asyncio.sleep(0.05)
    assert clicks == ["jp1", "jp2", "jp3"]
    assert app.auto.enabled


async def test_switching_it_back_on_starts_the_count_over(monkeypatch):
    app, bus, clicks = auto_app(monkeypatch, delay_s=0.0, cooldown_s=0.0)
    for lid in ("jp1", "jp2"):
        feed(app, lid, 40)
        await asyncio.sleep(0.05)
    assert app.auto.enabled is False
    app.set_auto_travel(replace(app.auto, enabled=True))
    feed(app, "jp3", 40)
    await asyncio.sleep(0.05)
    assert clicks == ["jp1", "jp2", "jp3"]
    assert app.auto.enabled  # one since the player switched it on


async def test_the_last_travels_purchase_still_finishes(monkeypatch):
    clicked: list[tuple[int, int]] = []
    app, bus, clicks = auto_app(
        monkeypatch,
        delay_s=0.0,
        cooldown_s=0.0,
        buy=True,
        buy_delay_s=0.0,
        return_after_s=0.0,
    )
    monkeypatch.setattr("sniper.__main__.BUY_MIN_DELAY_S", 0.02)
    monkeypatch.setattr(
        "sniper.__main__.game_client_rect",
        lambda title: GameRect(x=0, y=0, w=2048, h=1152, pw=2560, ph=1440),
    )
    monkeypatch.setattr("sniper.__main__.click_screen", lambda x, y: clicked.append((x, y)) or True)
    feed(app, "jp1", 40, stash={"name": "7", "x": 1, "y": 1})
    await asyncio.sleep(0.05)
    app.area_entered("HideoutTemplarLab")
    await asyncio.sleep(0.4)  # _purchase_point settles 0.12 s before clicking
    feed(app, "jp2", 40, stash={"name": "7", "x": 8, "y": 9})
    await asyncio.sleep(0.05)
    assert app.auto.enabled is False  # braked
    assert isinstance(app._auto_purchase, PendingPurchase)  # still armed
    app.area_entered("HideoutTemplarLab")
    await asyncio.sleep(0.4)  # _purchase_point settles 0.12 s before clicking
    assert len(clicked) == 2  # the second shop was bought from too
    assert app._auto_finish_id is None  # and that was the last of it


async def test_the_player_switching_off_wins_over_the_last_purchase(monkeypatch):
    app, bus, clicks = auto_app(monkeypatch, delay_s=0.0, cooldown_s=0.0, buy=True)
    for lid in ("jp1", "jp2"):
        feed(app, lid, 40, stash={"name": "7", "x": 1, "y": 1})
        await asyncio.sleep(0.05)
    assert app._auto_finish_id == "jp2"
    app.set_auto_travel(replace(app.auto, enabled=False, buy=True))
    assert app._buy_allowed("jp2") is False


# -------------------------------------------------------------------- overlay


@pytest.fixture
def root():
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    yield root
    root.destroy()


def test_the_overlay_shows_and_saves_the_switch_off(root, tmp_path):
    path = tmp_path / "scoring_overrides.yaml"
    changes = []
    config = replace(make_config(), auto_travel=AutoTravelConfig(enabled=True))
    ov = Overlay(root, Bus(), config, overrides_path=path, on_auto_change=changes.append)
    assert ov._auto_btn.cget("text") == "AUTO ON"
    ov._bus.put(AutoSwitched(enabled=False, reason="unattended"))
    ov._drain_once()
    assert ov._auto_btn.cget("text") == "AUTO OFF"
    assert load_extra_overrides(path)["auto_travel"]["enabled"] is False
    assert changes == []  # the app switched it; nothing is sent back
    ov._toggle_auto()  # the player turns it back on: that is sent
    assert changes[-1].enabled is True


def test_the_panel_edits_the_limit(root, tmp_path):
    path = tmp_path / "scoring_overrides.yaml"
    changes = []
    ov = Overlay(root, Bus(), make_config(), overrides_path=path, on_auto_change=changes.append)
    ov._open_tuning()
    card = next(s for s in ov._settings_sections if s["name"] == "Auto travel & buy")
    box = next(w[1] for t, w in card["rows"] if t.startswith("turn off after n unattended"))
    assert box.get() == "2"
    box.delete(0, "end")
    box.insert(0, "3")
    ov._apply_settings_now()
    assert changes[-1].max_unattended == 3
    assert load_extra_overrides(path)["auto_travel"]["max_unattended"] == 3
