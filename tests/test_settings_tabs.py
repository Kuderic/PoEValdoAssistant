"""The settings window in tabs, and the Watching panel that replaced the
Watching line at the top of the overlay."""

from __future__ import annotations

import time
import tkinter as tk

import pytest
from conftest import make_config

from sniper.bus import Bus, RewardPrice, RewardPrices, TabsChanged
from sniper.config import load_extra_overrides
from sniper.overlay import Overlay


@pytest.fixture
def root():
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    yield root
    root.destroy()


def shown(ov) -> list[str]:
    ov._tune_window.update_idletasks()
    return [s["name"] for s in ov._settings_sections if s["card"].winfo_manager()]


def walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from walk(child)


def search_box(ov) -> tk.Entry:
    return next(w for w in walk(ov._tune_window) if isinstance(w, tk.Entry))


def test_settings_open_on_the_alerts_tab_and_switch(root):
    ov = Overlay(root, Bus(), make_config())
    ov._open_tuning()
    assert shown(ov) == ["When to alert", "Alert tiers", "Sounds"]
    ov._settings_select("Travel")
    assert shown(ov) == ["Hotkeys", "Auto travel & buy", "Shop marker (in game)"]
    ov._settings_select("Map scoring")
    # (the test config has no risks or pairings, so costs + the difficulty cards)
    assert shown(ov) == ["Costs", "Base difficulty", "Difficulty multipliers"]
    ov._settings_select("Searches")
    assert shown(ov) == ["Live searches", "Reward prices"]
    ov._settings_select("General")
    assert shown(ov) == ["Window", "Files"]


def test_the_tabs_run_alerts_travel_scoring_searches_general(root):
    ov = Overlay(root, Bus(), make_config())
    ov._open_tuning()
    tabs = list(dict.fromkeys(s["tab"] for s in ov._settings_sections))
    assert tabs == ["Alerts", "Travel", "Map scoring", "Searches", "General"]


def test_the_alert_and_jackpot_bars_are_one_table(root):
    ov = Overlay(root, Bus(), make_config())
    ov._open_tuning()
    card = next(s for s in ov._settings_sections if s["name"] == "When to alert")
    names = [w[0].cget("text").rstrip(" ⓘ") for _t, w in card["rows"]]
    assert names == [
        "Alert",
        "Jackpot",
        "Super jackpot",
        "Super mega jackpot",
        "Void maps: alert at EV ≥",
    ]
    (_name, ev_box, score_box) = card["rows"][0][1]
    assert (ev_box.get(), score_box.get()) == ("0", "20")  # min_net, min_yield


def test_the_last_tab_is_remembered_when_reopened(root):
    ov = Overlay(root, Bus(), make_config())
    ov._open_tuning()
    ov._settings_select("Searches")
    ov._tune_window.destroy()
    ov._open_tuning()
    assert shown(ov) == ["Live searches", "Reward prices"]


def test_search_looks_through_every_tab(root):
    ov = Overlay(root, Bus(), make_config())
    ov._open_tuning()
    search_box(ov).insert(0, "volume")
    (card,) = [s for s in ov._settings_sections if s["card"].winfo_manager()]
    assert card["name"] == "Sounds"
    assert card["title_label"].cget("text") == "Sounds   ·   Alerts"
    # clearing it goes back to the tab that was open
    search_box(ov).delete(0, "end")
    assert shown(ov) == ["When to alert", "Alert tiers", "Sounds"]


def test_a_search_with_no_match_says_so(root):
    ov = Overlay(root, Bus(), make_config())
    ov._open_tuning()
    search_box(ov).insert(0, "zzzz")
    assert shown(ov) == []
    texts = [w.cget("text") for w in walk(ov._tune_window) if isinstance(w, tk.Label)]
    assert "No setting matches “zzzz”." in texts


def test_editing_a_super_jackpot_bar_saves_it(root, tmp_path):
    """Both super jackpot boxes used to be left out of the auto-save."""
    path = tmp_path / "scoring_overrides.yaml"
    ov = Overlay(root, Bus(), make_config(), overrides_path=path)
    ov._open_tuning()
    jackpots = next(s for s in ov._settings_sections if s["name"] == "When to alert")
    (_name, net_box, _yield_box) = next(w for t, w in jackpots["rows"] if t.startswith("super"))
    net_box.delete(0, "end")
    net_box.insert(0, "77")
    # Tk delivers a generated key event to the focused widget
    net_box.focus_force()
    root.update()
    net_box.event_generate("<KeyRelease>", keysym="7")
    deadline = time.monotonic() + 3
    while not path.exists() and time.monotonic() < deadline:
        root.update()
        time.sleep(0.02)
    assert load_extra_overrides(path)["super_jackpot_min_net"] == 77.0


# ------------------------------------------------------- Watching panel


def panel_texts(ov) -> list[str]:
    return [w.cget("text") for w in walk(ov._price_panel) if isinstance(w, tk.Label)]


def test_the_watching_panel_lists_rewards_and_other_tabs(root):
    ov = Overlay(root, Bus(), make_config())
    tabs = (
        {"search_reward": "Foil Nimis"},
        {"search_reward": "Foil Mageblood"},  # tab open, no price pushed yet
        {"search_reward": None, "search_kind": "any"},
        {"search_reward": None},
    )
    for ev in (
        TabsChanged(tabs),
        RewardPrices((RewardPrice("Foil Nimis", 160.5, "divine", "trade", 240),)),
    ):
        ov._bus.put(ev)
    ov._drain_once()
    texts = panel_texts(ov)
    assert "WATCHING" in texts
    assert "Nimis" in texts and "160.5d" in texts and "4m ago" in texts
    assert "Mageblood" in texts and "pricing…" in texts  # shows before its price
    assert "⚡ 1 other live search (not Valdo maps)" in texts
    assert "1 tab still loading its search…" in texts
    assert not hasattr(ov, "_searches_label")  # the old Watching line is gone


def test_the_super_mega_bars_are_in_the_panel_and_save(root, tmp_path):
    path = tmp_path / "scoring_overrides.yaml"
    bars: list[tuple] = []
    ov = Overlay(
        root,
        Bus(),
        make_config(),
        overrides_path=path,
        on_jackpot_change=lambda *b: bars.append(b),
    )
    ov._open_tuning()
    jackpots = next(s for s in ov._settings_sections if s["name"] == "When to alert")
    (_name, net_box, yield_box) = next(w for t, w in jackpots["rows"] if t.startswith("super mega"))
    assert (net_box.get(), yield_box.get()) == ("60", "10")
    net_box.delete(0, "end")
    net_box.insert(0, "90")
    ov._apply_settings_now()
    assert load_extra_overrides(path)["mega_jackpot_min_net"] == 90.0
    assert bars[-1][4:] == (90.0, 10.0)  # handed to the alert store too


# ------------------------------------------------ opt-in auto travel / buy


def test_the_auto_travel_card_is_off_by_default_and_saves_its_edits(root, tmp_path):
    from sniper.config import AutoTravelConfig

    path = tmp_path / "scoring_overrides.yaml"
    changes: list[AutoTravelConfig] = []
    ov = Overlay(
        root,
        Bus(),
        make_config(),
        overrides_path=path,
        on_auto_change=changes.append,
    )
    ov._open_tuning()
    card = next(s for s in ov._settings_sections if s["name"] == "Auto travel & buy")
    (auto_btn, toggle_auto) = ov._auto_toggle
    assert auto_btn.cget("text") == "☐ Off"  # off by default

    toggle_auto()
    ov._apply_settings_now()
    saved = load_extra_overrides(path)["auto_travel"]
    assert saved["enabled"] is True
    assert saved["tiers"] == ["jackpot", "super", "mega"]
    assert changes[-1].enabled is True

    (_label, ev_box) = next(w for t, w in card["rows"] if t.startswith("auto travel at ev"))
    ev_box.delete(0, "end")
    ev_box.insert(0, "42")
    (_buy_btn, toggle_buy) = ov._auto_buy_toggle
    toggle_buy()
    (_tier_btns, toggle_tier) = ov._auto_tier_toggles
    toggle_tier("normal")  # tick Normal on top of the default three
    (_label, interval_box) = next(
        w for t, w in card["rows"] if t.startswith("auto buy click interval")
    )
    interval_box.delete(0, "end")
    interval_box.insert(0, "0.3")
    (_label, return_box) = next(
        w for t, w in card["rows"] if t.startswith("return to hideout after")
    )
    return_box.delete(0, "end")
    return_box.insert(0, "4")
    ov._apply_settings_now()
    saved = load_extra_overrides(path)["auto_travel"]
    assert saved["min_ev"] == 42.0
    assert saved["buy"] is True
    assert saved["buy_click_interval_s"] == 0.3
    assert saved["return_after_s"] == 4.0
    assert saved["tiers"] == ["normal", "jackpot", "super", "mega"]
    assert changes[-1].min_ev == 42.0
    assert changes[-1].buy is True
    assert changes[-1].buy_click_interval_s == 0.3
    assert changes[-1].return_after_s == 4.0


def test_turning_on_buy_enables_the_auto_travel_master(root, tmp_path):
    """Buy is meaningless with auto travel off, and a user who enables it has
    clearly asked for the automation."""
    path = tmp_path / "scoring_overrides.yaml"
    ov = Overlay(root, Bus(), make_config(), overrides_path=path)
    ov._open_tuning()
    (_btn, toggle_buy) = ov._auto_buy_toggle
    toggle_buy()
    ov._apply_settings_now()
    saved = load_extra_overrides(path)["auto_travel"]
    assert saved["enabled"] is True
    assert saved["buy"] is True


def test_fast_chrome_toggle_saves_and_applies(root, tmp_path):
    path = tmp_path / "scoring_overrides.yaml"
    ov = Overlay(root, Bus(), make_config(), overrides_path=path)
    ov._open_tuning()
    (btn, toggle) = ov._fast_toggle
    assert btn.cget("text") == "☐ Off"  # opt-in
    toggle()
    ov._apply_settings_now()
    assert ov._fast_chrome is True
    assert load_extra_overrides(path)["fast_chrome"] is True


# ------------------------------------- the AUTO switch in the status strip


def strip_auto(ov) -> tuple[str, str]:
    return ov._auto_btn.cget("text"), ov._auto_btn.cget("bg")


def test_the_strip_shows_auto_travel_off_by_default(root):
    ov = Overlay(root, Bus(), make_config())
    assert ov._auto_btn.cget("text") == "AUTO OFF"


def test_the_strip_switch_applies_saves_and_turns_red(root, tmp_path):
    from sniper import overlay as overlay_mod

    path = tmp_path / "scoring_overrides.yaml"
    changes = []
    ov = Overlay(root, Bus(), make_config(), overrides_path=path, on_auto_change=changes.append)
    ov._toggle_auto()
    assert strip_auto(ov) == ("AUTO ON", overlay_mod.BAD_FILL)
    assert changes[-1].enabled is True  # handed to the app at once
    assert load_extra_overrides(path)["auto_travel"]["enabled"] is True
    ov._toggle_auto()
    assert ov._auto_btn.cget("text") == "AUTO OFF"
    assert changes[-1].enabled is False
    assert load_extra_overrides(path)["auto_travel"]["enabled"] is False


def test_the_strip_save_keeps_every_other_setting(root, tmp_path):
    """The strip saves without the panel open: the rest of the saved
    settings must survive it, not just the switch."""
    path = tmp_path / "scoring_overrides.yaml"
    ov = Overlay(root, Bus(), make_config(), overrides_path=path)
    ov._open_tuning()
    combo, _second = ov._hotkey_fields
    combo.delete(0, "end")
    combo.insert(0, "f8")
    ov._apply_settings_now()
    ov._tune_window.destroy()
    ov._toggle_auto()
    saved = load_extra_overrides(path)
    assert saved["hotkey_combo"] == "f8"
    assert saved["auto_travel"]["enabled"] is True


def test_the_strip_and_the_panel_switch_stay_in_step(root, tmp_path):
    path = tmp_path / "scoring_overrides.yaml"
    ov = Overlay(root, Bus(), make_config(), overrides_path=path)
    ov._open_tuning()
    (panel_btn, toggle_panel) = ov._auto_toggle
    ov._toggle_auto()  # strip -> panel
    assert panel_btn.cget("text") == "☑ On"
    toggle_panel()  # panel -> strip
    assert ov._auto_btn.cget("text") == "AUTO OFF"
    ov._apply_settings_now()  # a later save from the panel keeps it off
    assert load_extra_overrides(path)["auto_travel"]["enabled"] is False


def test_ticking_an_auto_travel_tier_reaches_the_app_at_once(root, tmp_path):
    """The tier tick changed the overlay's copy first, so the save compared
    it with itself and never told the app: it waited for a restart."""
    changes = []
    ov = Overlay(
        root,
        Bus(),
        make_config(),
        overrides_path=tmp_path / "scoring_overrides.yaml",
        on_auto_change=changes.append,
    )
    ov._open_tuning()
    (_btns, toggle_tier) = ov._auto_tier_toggles
    toggle_tier("mega")  # untick one of the defaults: nothing else changes
    assert changes and changes[-1].tiers == ("jackpot", "super")
