"""The optional second teleport key: config, the one-press-one-travel path,
and the settings panel (refusing a key it would share, the rebind order)."""

from __future__ import annotations

import tkinter as tk
from dataclasses import replace

import pytest
from conftest import make_config
from test_hotkey_path import build_app, feed

from sniper import __main__ as main_mod
from sniper.bus import Bus
from sniper.config import (
    SCORING_OVERRIDES_NAME,
    ConfigError,
    load_config,
    load_extra_overrides,
    save_scoring_overrides,
)
from sniper.overlay import Overlay

# ------------------------------------------------------------------ config


def write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def test_no_second_key_by_default(tmp_path):
    cfg = write(tmp_path / "config.yaml", "")
    assert load_config(cfg).hotkey.secondary == ""


@pytest.mark.parametrize(("yaml", "want"), [('"f5"', "f5"), ('" f5 "', "f5"), ("", "")])
def test_the_second_key_is_read_from_the_config(tmp_path, yaml, want):
    cfg = write(tmp_path / "config.yaml", f"hotkey:\n  secondary: {yaml}\n")
    assert load_config(cfg).hotkey.secondary == want


def test_a_second_key_that_is_not_a_name_is_refused(tmp_path):
    cfg = write(tmp_path / "config.yaml", "hotkey:\n  secondary: [f5]\n")
    with pytest.raises(ConfigError, match="hotkey.secondary"):
        load_config(cfg)


def test_the_saved_second_key_wins(tmp_path):
    cfg = write(tmp_path / "config.yaml", 'hotkey:\n  secondary: "f5"\n')
    scoring = load_config(cfg).mod_scoring
    save_scoring_overrides(scoring, tmp_path / SCORING_OVERRIDES_NAME, hotkey_secondary="f6")
    assert load_config(cfg).hotkey.secondary == "f6"
    save_scoring_overrides(scoring, tmp_path / SCORING_OVERRIDES_NAME, hotkey_secondary="")
    assert load_config(cfg).hotkey.secondary == ""  # cleared in the panel


# --------------------------------------------------------- one press, one travel


async def test_the_second_key_travels_exactly_like_the_hotkey(monkeypatch):
    app, _bus, clicks, _focused = build_app(monkeypatch)
    logged = []
    monkeypatch.setattr(main_mod, "event", lambda name, **f: logged.append((name, f)))
    feed(app, "worse", 120)
    feed(app, "best", 60)
    await app.hotkey_pressed("secondary")
    assert clicks == ["best"]
    await app.hotkey_pressed("secondary")  # consume=all: nothing left
    assert clicks == ["best"]
    press = dict(logged)["hotkey_press"]
    assert press["slot"] == "secondary" and press["listing_id"] == "best"
    assert dict(logged)["hotkey_noop"]["slot"] == "secondary"


# ------------------------------------------------------------------ the panel


@pytest.fixture
def root():
    try:
        r = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    r.withdraw()
    yield r
    r.destroy()


@pytest.fixture
def make_ov(root, tmp_path):
    def build(secondary="", popup_key="esc"):
        calls: list[tuple] = []

        def on_settings(_scoring, _thr, combo, *_rest):
            calls.append(("hotkey", combo))

        def on_second(combo):
            calls.append(("second", combo))

        config = make_config()
        config = replace(config, hotkey=replace(config.hotkey, combo="`", secondary=secondary))
        config = replace(config, popup=replace(config.popup, dismiss_key=popup_key))
        ov = Overlay(
            root,
            Bus(),
            config,
            on_settings_change=on_settings,
            on_second_hotkey=on_second,
            on_popup_key=lambda k: calls.append(("popup", k)),
            overrides_path=tmp_path / SCORING_OVERRIDES_NAME,
        )
        ov._open_tuning()
        return ov, calls

    return build


def type_in(entry, text):
    entry.delete(0, "end")
    entry.insert(0, text)


def note_text(ov) -> str:
    texts = []

    def walk(w):
        for c in w.winfo_children():
            if isinstance(c, tk.Label):
                texts.append(c.cget("text"))
            walk(c)

    walk(ov._tune_window)
    return "\n".join(texts)


def test_setting_a_second_key_hooks_saves_and_shows_it(make_ov, tmp_path):
    ov, calls = make_ov()
    _combo, second = ov._hotkey_fields
    assert second.get() == ""
    type_in(second, "f5")
    ov._apply_settings_now()
    assert ("second", "f5") in calls
    assert ov._second_combo == "f5"
    assert load_extra_overrides(tmp_path / SCORING_OVERRIDES_NAME)["hotkey_secondary"] == "f5"
    assert ov._travel_keys() == "` / f5"  # the TELEPORT keycap and its help


def test_an_unchanged_second_key_is_left_alone(make_ov):
    ov, calls = make_ov(secondary="f5")
    ov._apply_settings_now()
    assert [c for c in calls if c[0] == "second"] == []


def test_keys_trading_places_come_off_before_going_on(make_ov):
    ov, calls = make_ov(secondary="f5")
    combo, second = ov._hotkey_fields
    type_in(combo, "f5")
    type_in(second, "`")
    ov._apply_settings_now()
    assert calls == [("second", ""), ("hotkey", "f5"), ("second", "`")]
    assert ov._current_combo == "f5" and ov._second_combo == "`"


@pytest.mark.parametrize(
    ("second", "popup", "error"),
    [
        ("`", "esc", "Second hotkey must not be the hotkey's key"),
        ("ctrl+`", "esc", "Second hotkey must not be the hotkey's key"),  # same trigger
        ("notakey", "esc", "is not a key"),
        ("f5", "f5", "Close pop-up key must not be the second hotkey"),
        ("mouse1", "esc", "Second hotkey: left and right click can't be hotkeys"),
        ("mouse4", "mouse4", "Close pop-up key must not be the second hotkey"),
        ("mouse4", "rmb", "Close pop-up key: left and right click"),
    ],
)
def test_the_panel_refuses_a_second_key_it_cannot_hook(make_ov, second, popup, error):
    ov, calls = make_ov()
    _combo, box = ov._hotkey_fields
    type_in(box, second)
    type_in(ov._popup_fields[1], popup)
    ov._apply_settings_now()
    assert error in note_text(ov)
    assert calls == [] and ov._second_combo == ""


def test_a_failed_hotkey_change_puts_the_old_second_key_back(make_ov):
    ov, calls = make_ov(secondary="f5")
    ov._on_settings_change = lambda *a: calls.append(("hotkey", a[2])) or "invalid hotkey"
    combo, second = ov._hotkey_fields
    type_in(combo, "f7")
    type_in(second, "f6")
    ov._apply_settings_now()
    assert calls == [("second", ""), ("hotkey", "f7"), ("second", "f5")]
    assert ov._second_combo == "f5"


def test_a_second_key_that_will_not_hook_leaves_none(make_ov, tmp_path):
    ov, calls = make_ov()
    ov._on_second_hotkey = lambda k: calls.append(("second", k)) or ("nope" if k else None)
    _combo, second = ov._hotkey_fields
    type_in(second, "f5")
    ov._apply_settings_now()
    assert ov._second_combo == ""
    assert "Second hotkey: nope" in note_text(ov)
    assert load_extra_overrides(tmp_path / SCORING_OVERRIDES_NAME)["hotkey_secondary"] == ""


def test_a_mouse_button_can_be_the_second_key(make_ov, tmp_path):
    ov, calls = make_ov()
    _combo, second = ov._hotkey_fields
    type_in(second, "mouse4")
    ov._apply_settings_now()
    assert ("second", "mouse4") in calls and ov._second_combo == "mouse4"
    assert ov._travel_keys() == "` / mouse4"


def test_one_mouse_button_cannot_be_both_teleport_keys(make_ov):
    ov, calls = make_ov()
    combo, second = ov._hotkey_fields
    type_in(combo, "mouse5")
    type_in(second, "ctrl+mouse5")  # same button: one press, two travels
    ov._apply_settings_now()
    assert "Second hotkey must not be the hotkey's key" in note_text(ov)
    assert calls == []
