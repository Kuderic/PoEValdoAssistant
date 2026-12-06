"""The opt-in automatic travel / purchase path.

The default posture stays one input = one action; these tests pin the
exception's gates: off unless explicitly enabled, matching by tier or EV,
one travel per cooldown, and a single purchase click after a hideout load.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace

import pytest
from conftest import make_config, make_listing_frame

from sniper import margin
from sniper.__main__ import App
from sniper.auto import (
    PendingPurchase,
    auto_priority,
    auto_travel_reason,
    cell_click_screen,
    is_hideout,
)
from sniper.bus import Bus
from sniper.config import (
    SCORING_OVERRIDES_NAME,
    AutoTravelConfig,
    ConfigError,
    auto_travel_to_mapping,
    load_config,
    load_extra_overrides,
    save_scoring_overrides,
)
from sniper.gamewindow import GameRect
from sniper.models import parse_frame
from sniper.modrules import ModRules
from sniper.shopgrid import DEFAULT_GRID, cell_box


def auto(**kw) -> AutoTravelConfig:
    base = {"enabled": True, "tiers": ("jackpot", "super", "mega"), "cooldown_s": 0.0}
    base.update(kw)
    return AutoTravelConfig(**base)


# ------------------------------------------------------------------ matching


def test_auto_travel_is_off_by_default():
    assert load_config("config.yaml").auto_travel.enabled is False
    assert AutoTravelConfig().enabled is False


def test_disabled_never_matches():
    assert auto_travel_reason(AutoTravelConfig(), tier="mega", net_div=999, generic=False) == ""


def test_a_tier_match_travels():
    reason = auto_travel_reason(auto(), tier="jackpot", net_div=0, generic=False)
    assert reason == "tier:jackpot"


def test_the_ev_bar_matches_a_tier_that_is_not_ticked():
    cfg = auto(tiers=("mega",), min_ev=40)
    assert auto_travel_reason(cfg, tier="normal", net_div=40, generic=False) == "ev:40.0"
    assert auto_travel_reason(cfg, tier="normal", net_div=39.9, generic=False) == ""


def test_zero_ev_means_no_ev_rule():
    cfg = auto(tiers=(), min_ev=0)
    assert auto_travel_reason(cfg, tier="mega", net_div=999, generic=False) == ""


def test_generic_hits_are_excluded_unless_asked_for():
    assert auto_travel_reason(auto(), tier="normal", net_div=None, generic=True) == ""
    included = auto(include_generic=True)
    assert auto_travel_reason(included, tier="normal", net_div=None, generic=True) == "generic"


def test_a_better_tier_wins_the_priority_tiebreak():
    assert auto_priority("mega", 10, 100) > auto_priority("jackpot", 100, 100)
    # same tier: the better yield wins
    assert auto_priority("jackpot", 20, 50) > auto_priority("jackpot", 20, 100)


# ------------------------------------------------------------------ geometry


def test_the_purchase_click_lands_in_the_cells_middle():
    rect = GameRect(x=100, y=50, w=2048, h=1152, pw=2560, ph=1440)
    x0, y0, x1, y1 = cell_box(DEFAULT_GRID, rect.pw, rect.ph, 8, 9)
    want = rect.to_tk((x0 + x1) / 2, (y0 + y1) / 2)
    assert cell_click_screen(rect, DEFAULT_GRID, 8, 9) == (round(want[0]), round(want[1]))


def test_only_hideout_area_ids_count():
    assert is_hideout("HideoutTemplarLab")
    assert is_hideout("HideoutBackstreet")
    assert not is_hideout("MapWorldsStrand")
    assert not is_hideout("1_2_Town")


# ------------------------------------------------------------------- config


def test_bad_auto_travel_config_is_rejected(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("auto_travel:\n  tiers: [nonsense]\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="auto_travel"):
        load_config(path)
    path.write_text("auto_travel:\n  min_ev: -5\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="auto_travel"):
        load_config(path)
    path.write_text("auto_travel:\n  buy_click_interval_s: 0.01\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="auto_travel"):
        load_config(path)


def test_saved_auto_travel_overrides_are_loaded(tmp_path):
    path = tmp_path / SCORING_OVERRIDES_NAME
    save_scoring_overrides(
        make_config().mod_scoring,
        path,
        auto_travel=auto_travel_to_mapping(auto(min_ev=55, buy=True)),
    )
    saved = load_extra_overrides(path)["auto_travel"]
    assert saved["enabled"] is True
    assert saved["min_ev"] == 55.0
    assert saved["buy"] is True
    assert saved["buy_click_interval_s"] == 0.5
    assert saved["return_after_s"] == 8.0

    loaded = load_config(tmp_path / "missing.yaml", defaults="config.yaml", state_dir=tmp_path)
    assert loaded.auto_travel.enabled is True
    assert loaded.auto_travel.min_ev == 55.0
    assert loaded.auto_travel.buy is True
    assert loaded.auto_travel.buy_click_interval_s == 0.5
    assert loaded.auto_travel.return_after_s == 8.0
    assert loaded.auto_travel.tiers == ("jackpot", "super", "mega")


# --------------------------------------------------------------------- App


def feed(app: App, listing_id: str, amount: float, **frame) -> None:
    raw = make_listing_frame(
        listing_id=listing_id,
        price={"amount": amount, "currency": "divine"},
        **frame,
    )
    listing = parse_frame(raw)
    decision = margin.evaluate(listing, app.book, app.config.thresholds, ModRules([]))
    app._on_decision(decision)
    assert decision.verdict == "alert"


def auto_app(monkeypatch, **auto_kw) -> tuple[App, Bus, list[str]]:
    config = replace(make_config(), auto_travel=auto(**auto_kw))
    app = App(config, Bus())
    app.watcher.running.set()
    clicks: list[str] = []

    async def fake_send(listing_id: str, retravel: bool = False) -> bool:
        clicks.append(listing_id)
        return True

    monkeypatch.setattr(app.server, "send_click_travel", fake_send)
    monkeypatch.setattr("sniper.__main__.focus_poe_window", lambda title: True)
    return app, app.bus, clicks


async def test_an_enabled_tier_travels_without_a_hotkey(monkeypatch):
    app, _bus, clicks = auto_app(monkeypatch, delay_s=0.0)
    feed(app, "jp", 40)  # 160d profit: a jackpot at the test config
    await asyncio.sleep(0.05)
    assert clicks == ["jp"]
    assert app._auto_last_at > 0


async def test_a_disabled_auto_travel_never_clicks(monkeypatch):
    app, _bus, clicks = auto_app(monkeypatch, enabled=False, delay_s=0.0)
    feed(app, "jp", 40)
    await asyncio.sleep(0.05)
    assert clicks == []


async def test_auto_travel_respects_the_cooldown(monkeypatch):
    app, _bus, clicks = auto_app(monkeypatch, delay_s=0.0, cooldown_s=999)
    app._auto_last_at = time.monotonic()
    feed(app, "jp", 40)
    await asyncio.sleep(0.05)
    assert clicks == []


async def test_a_better_alert_preempts_one_still_queued(monkeypatch):
    app, _bus, clicks = auto_app(monkeypatch, delay_s=0.2)
    feed(app, "jack", 160)  # a jackpot, queued first
    await asyncio.sleep(0.02)
    feed(app, "mega", 80)  # a mega jackpot: preempts
    await asyncio.sleep(0.35)
    assert clicks == ["mega"]


async def test_auto_travel_arms_one_purchase_at_the_hideout(monkeypatch):
    clicked: list[tuple[int, int]] = []
    app, _bus, _clicks = auto_app(
        monkeypatch, delay_s=0.0, buy=True, buy_delay_s=0.0, return_after_s=0.0
    )
    # the production minimum is 1.5s; shorten it so the test does not sleep
    monkeypatch.setattr("sniper.__main__.BUY_MIN_DELAY_S", 0.05)
    monkeypatch.setattr(
        "sniper.__main__.game_client_rect",
        lambda title: GameRect(x=0, y=0, w=2048, h=1152, pw=2560, ph=1440),
    )
    monkeypatch.setattr(
        "sniper.__main__.click_screen",
        lambda x, y: clicked.append((x, y)) or True,
    )
    feed(app, "jp", 40, stash={"name": "7", "x": 8, "y": 9})
    await asyncio.sleep(0.05)
    assert isinstance(app._auto_purchase, PendingPurchase)
    assert app._auto_purchase.x == 8 and app._auto_purchase.y == 9

    app.area_entered("HideoutTemplarLab")
    await asyncio.sleep(0.35)
    assert clicked and clicked[0] == cell_click_screen(
        GameRect(x=0, y=0, w=2048, h=1152, pw=2560, ph=1440), DEFAULT_GRID, 8, 9
    )
    assert app._auto_purchase is None


async def test_a_map_load_does_not_trigger_the_purchase(monkeypatch):
    app, _bus, _clicks = auto_app(
        monkeypatch, delay_s=0.0, buy=True, buy_delay_s=0.0, return_after_s=0.0
    )
    feed(app, "jp", 40, stash={"name": "7", "x": 8, "y": 9})
    await asyncio.sleep(0.05)
    app.area_entered("MapWorldsStrand")
    await asyncio.sleep(0.05)
    assert app._auto_purchase is not None  # still waiting for a hideout


async def test_a_failed_travel_cancels_the_armed_purchase(monkeypatch):
    from sniper.models import ClickResult

    app, _bus, _clicks = auto_app(
        monkeypatch, delay_s=0.0, buy=True, buy_delay_s=0.0, return_after_s=0.0
    )
    feed(app, "jp", 40, stash={"name": "7", "x": 8, "y": 9})
    await asyncio.sleep(0.05)
    assert app._auto_purchase is not None
    app._on_click_result(ClickResult(listing_id="jp", ok=False, reason="item_no_longer_available"))
    assert app._auto_purchase is None


async def test_a_late_sold_result_cancels_the_scheduled_click(monkeypatch):
    """The userscript reports a sold row up to ~3s after its optimistic ok,
    so the hideout may already have scheduled the purchase click."""
    from sniper.models import ClickResult

    clicked: list[tuple[int, int]] = []
    app, _bus, _clicks = auto_app(
        monkeypatch, delay_s=0.0, buy=True, buy_delay_s=0.2, return_after_s=0.0
    )
    monkeypatch.setattr("sniper.__main__.BUY_MIN_DELAY_S", 0.2)
    monkeypatch.setattr(
        "sniper.__main__.game_client_rect",
        lambda title: GameRect(x=0, y=0, w=2048, h=1152, pw=2560, ph=1440),
    )
    monkeypatch.setattr(
        "sniper.__main__.click_screen",
        lambda x, y: clicked.append((x, y)) or True,
    )
    feed(app, "jp", 40, stash={"name": "7", "x": 8, "y": 9})
    await asyncio.sleep(0.05)
    app.area_entered("HideoutTemplarLab")  # the buy click is now scheduled
    await asyncio.sleep(0.03)
    app._on_click_result(ClickResult(listing_id="jp", ok=False, reason="item_no_longer_available"))
    await asyncio.sleep(0.35)
    assert clicked == []  # the click was cancelled before it fired


async def test_buy_spams_ctrl_clicks_then_types_hideout(monkeypatch):
    clicked: list[tuple[int, int]] = []
    commands: list[str] = []
    app, _bus, _clicks = auto_app(
        monkeypatch,
        delay_s=0.0,
        buy=True,
        buy_delay_s=0.0,
        buy_click_interval_s=0.1,
        return_after_s=0.35,
    )
    monkeypatch.setattr("sniper.__main__.BUY_MIN_DELAY_S", 0.02)
    monkeypatch.setattr(
        "sniper.__main__.game_client_rect",
        lambda title: GameRect(x=0, y=0, w=2048, h=1152, pw=2560, ph=1440),
    )
    monkeypatch.setattr(
        "sniper.__main__.click_screen",
        lambda x, y: clicked.append((x, y)) or True,
    )
    monkeypatch.setattr(
        "sniper.__main__.type_chat_command",
        lambda command: commands.append(command) or True,
    )
    feed(app, "jp", 40, stash={"name": "7", "x": 8, "y": 9})
    await asyncio.sleep(0.05)
    app.area_entered("HideoutTemplarLab")
    await asyncio.sleep(0.8)
    # clicks at 0, .1, .2 and .3 after the first one
    assert len(clicked) >= 4
    assert commands == ["/hideout"]
