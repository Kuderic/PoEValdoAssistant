"""The "Always on top" setting: off, the overlay is an ordinary window that
goes behind whatever is clicked; an alert or the hotkey still brings it
forward once, without taking the game's focus."""

from __future__ import annotations

import tkinter as tk
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import make_config

from sniper import overlay as overlay_mod
from sniper.bus import Bus, HotkeyPressed
from sniper.config import (
    WindowConfig,
    load_config,
    load_extra_overrides,
    save_scoring_overrides,
)
from sniper.overlay import Overlay

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def make_ov(monkeypatch):
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    raises: list[bool] = []

    def raise_stub(hwnd, topmost=True):
        raises.append(topmost)
        return True

    monkeypatch.setattr(overlay_mod, "raise_without_focus", raise_stub)

    def build(always_on_top=True, overrides_path=None):
        config = make_config()
        config = replace(
            config,
            hotkey=replace(config.hotkey, raise_overlay=True),
            window=WindowConfig(always_on_top=always_on_top),
        )
        ov = Overlay(root, Bus(), config, overrides_path=overrides_path)
        ov.raises = raises
        return ov

    yield build
    root.destroy()


def topmost(win) -> bool:
    return bool(int(win.attributes("-topmost")))


def press(ov) -> None:
    ov._bus.put(HotkeyPressed())
    ov._drain_once()


def test_on_by_default_and_the_panel_choice_is_saved(tmp_path):
    assert WindowConfig().always_on_top is True
    assert load_config(ROOT / "config.yaml", state_dir=tmp_path).window.always_on_top is True
    path = tmp_path / "scoring_overrides.yaml"
    save_scoring_overrides(make_config().mod_scoring, path, always_on_top=False)
    assert load_extra_overrides(path) == {"always_on_top": False}
    assert load_config(ROOT / "config.yaml", state_dir=tmp_path).window.always_on_top is False


def test_on_the_window_is_topmost_and_so_is_every_raise(make_ov):
    ov = make_ov(always_on_top=True)
    assert topmost(ov._root)
    press(ov)
    assert ov.raises == [True]


def test_off_the_window_is_ordinary_and_a_raise_is_only_once(make_ov):
    ov = make_ov(always_on_top=False)
    assert not topmost(ov._root)
    press(ov)
    assert ov.raises == [False]
    assert not topmost(ov._root)


def test_the_settings_toggle_applies_saves_and_covers_the_settings_window(make_ov, tmp_path):
    path = tmp_path / "scoring_overrides.yaml"
    ov = make_ov(always_on_top=True, overrides_path=path)
    ov._open_tuning()
    assert topmost(ov._tune_window)
    button, click = ov._top_toggle
    assert button.cget("text") == "☑ On"
    click()
    assert button.cget("text") == "☐ Off"
    assert not topmost(ov._root)
    assert not topmost(ov._tune_window)
    assert load_extra_overrides(path)["always_on_top"] is False
    press(ov)
    assert ov.raises == [False]
    click()  # and back on
    assert topmost(ov._root) and topmost(ov._tune_window)
    assert load_extra_overrides(path)["always_on_top"] is True


def test_the_settings_window_opens_ordinary_when_it_is_off(make_ov):
    ov = make_ov(always_on_top=False)
    ov._open_tuning()
    assert not topmost(ov._tune_window)
