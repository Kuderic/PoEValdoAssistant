"""Always-on-top tkinter overlay. Runs on the MAIN thread only; all state
arrives as immutable events from the bus. Each publish wakes the drain via
a <<BusWake>> Tk event, sent from a small waker thread so the asyncio thread
never blocks on Tcl (see _wake_loop); a DRAIN_MS root.after poll remains as
safety net. The decision -> render delay is event-driven, not
poll-quantized.

Latency contract: sound + render happen inside the same drain pass that
delivers AlertsChanged(new_alert=True); the frame->UI delta is logged as
`alert_shown` for the <100 ms acceptance check.
"""

from __future__ import annotations

import os
import re
import threading
import time
import tkinter as tk
from collections import deque
from dataclasses import dataclass, replace
from tkinter import font as tkfont

from sniper import __version__, browser, paths, presets
from sniper import icon as app_icon
from sniper.alerts import RETRAVEL_GAP_S, AlertView, alert_sound
from sniper.bus import (
    AlertsChanged,
    AreaEntered,
    AutoAction,
    AutoSwitched,
    Bus,
    ClickOutcome,
    ClientLogStatus,
    GameStatus,
    HotkeyPressed,
    ListingSeen,
    PopupKeyPressed,
    PriceStatus,
    PricingHealth,
    RewardPrices,
    TabsChanged,
    Traveled,
    UpdateStatus,
    WarmupStatus,
)
from sniper.config import (
    ALERT_TIERS,
    POPUP_MIN_OPACITY,
    AutoTravelConfig,
    Config,
    auto_travel_to_mapping,
    save_scoring_overrides,
)
from sniper.gamewindow import (
    game_client_rect,
    minimize_without_focus,
    mouse_state,
    primary_button_vk,
    raise_without_focus,
)
from sniper.hotkey import mouse_combo, trigger_key
from sniper.logging_setup import event
from sniper.margin import net_yield
from sniper.server import EXPECTED_USERSCRIPT_VERSION, INSTALL_PATH
from sniper.shopgrid import (
    DEFAULT_GRID,
    SAME_SELLER_S,
    SHOP_OVERLAY_NAME,
    ShopGrid,
    ShopMarker,
    ShopSpot,
)
from sniper.shopgrid import save as save_shop_settings
from sniper.shopoverlay import Calibrator, ShopMarkerWindow, box_colour
from sniper.sound import (
    GENERIC_WAV,
    JACKPOT_PLAYS,
    JACKPOT_WAV,
    MEGA_JACKPOT_PLAYS,
    MEGA_JACKPOT_WAV,
    SUPER_JACKPOT_PLAYS,
    SUPER_JACKPOT_WAV,
    SoundCommand,
    SoundWorker,
    alert_wav_path,
    builtin_wav,
    wav_seconds,
)

try:
    import winsound
except ImportError:  # non-Windows dev machine
    winsound = None

DRAIN_MS = 50  # fallback poll only; <<BusWake>> makes the drain event-driven
TICK_MS = 100
FEED_MIN_HEIGHT = 150  # px floor for the scrollable history area
# where a history row's AGE column starts, in characters: PRICE 8 + EV 9 +
# SCORE 9 + DIFF 12 (see the column header and _render_feed)
FEED_AGE_COL = 38
SCROLLBAR_HIDE_MS = 900  # overlay scrollbar lingers this long after scrolling

# The headline numbers, left to right. The price caption is rewritten per
# listing to name the currency (a hard requirement: price AND currency must
# be prominent), the rest are fixed.
STAT_COLUMNS = (
    ("price", "PRICE · DIVINE"),
    ("profit", "EV"),
    ("ratio", "SCORE"),
    ("difficulty", "DIFFICULTY"),
)
# SCORE (internally "yield"/"ratio"; NET is now shown as EV) is the number
# the alert decision and the hotkey's pick both turn on, so its cell is
# tinted where the other three are plain.
TINTED_STAT = "ratio"
# Difficulty colouring, tiered off the reference difficulty of 100 that the
# threshold is calibrated for: at or under it is an easy map, 3x it is brutal.
DIFF_WARN, DIFF_BAD = 100.0, 300.0
# Head start (ms) other snipers had on a listing before it reached us. The
# cutoffs come from this app's own logs: travels clicked within ~2s of
# detection lost ~26% of the time, 4-10s lost ~52%.
LAG_OK_MS, LAG_BAD_MS = 2000.0, 5000.0
# A listing cannot reach us before the trade site indexed it, so a negative
# lag is never real: it means detected_at and indexed_at came off clocks that
# disagree. GGG truncates indexed_at to whole seconds, so up to ~1s negative
# is just rounding; past that it is genuine skew.
#
# This matters far beyond the ugly number. While the clocks disagree EVERY
# latency reading is wrong by the offset, in whichever direction the drift
# runs - and a PC clock running fast would make stale listings read as fresh,
# which is the one error that costs travels. Measured 2026-08-14: an ~19s
# Windows clock drift ran for 8 hours and rendered as "latency -18000ms" in
# GREEN, i.e. "we saw this the instant it listed, go race it".
CLOCK_SKEW_MS = -1000.0
# Hover help: what each part of the overlay means, as (title, body). Shown
# the instant the pointer arrives (a delay read as a sluggish UI); parts
# whose numbers can be worked through for the listing on screen add a third,
# live line (see the _*_help methods).
HELP_WRAP = 340
HELP = {
    "tabs": (
        "Live-search tabs",
        "Chrome tabs on the trade site running the Valdo Sniper script. Each one is a "
        "live search: the trade site pushes new listings into the tab and the script "
        "forwards them here the same instant. Green = connected. “stale: Mageblood” = "
        "that tab stopped checking in (reload it). “update script: …” = those tabs run "
        "an old script; click to reinstall, then reload them. Amber with a RELOAD bar "
        "below = a tab has fallen behind. Red = none connected; click to install the "
        "script.",
    ),
    "stopped": (
        "Live search stopped",
        "This tab's live search is down: its connection to the trade site closed and "
        "has not come back for 20 seconds (an expired session, a dropped connection, "
        "or, with many live tabs open, Chrome holding a background tab back until you "
        "look at it), or the site showed “Live Search retry limit exceeded” or "
        "“Rate-limiting is active for your account”. The tab stays open and still "
        "talks to the app, but no new listings arrive from it. Click that Chrome tab "
        "to bring it to the front; if the bar stays, press F5 in it. The bar clears "
        "once the live search is back.",
    ),
    "reload": (
        "Reload this tab",
        "This tab's listings now reach you seconds later than they did when the page "
        "was freshly loaded: the figure in brackets is that extra delay, the median "
        "of its recent listings. A busy live search slows down as its results pile up "
        "over hours. Reloading the tab (F5) makes it fast again; the bar clears once "
        "it is.",
    ),
    "game": (
        "Game client",
        "Whether Path of Exile is running. The teleport hotkey only works while it "
        "is, so a stray key press can never travel you.",
    ),
    "prices": (
        "Reward prices",
        "Reward values are the average of the cheapest instant-buyout listings on "
        "the trade site. Green = all priced. “Est.” = some rewards fell back to "
        "poe.ninja's median, which can be well off. RATE LIMITED = the trade site "
        "asked us to slow down; prices resume by themselves.",
    ),
    "mute": ("Sound", "Mute or unmute alert sounds, jackpot alarms included."),
    "auto": (
        "Auto travel",
        "The auto travel master switch (Settings > Travel > Auto travel & buy). "
        "ON: matching alerts travel without a key press, and buy at Faustus if "
        "that is set up. OFF: nothing travels by itself. Click to switch; saved. "
        "It turns itself OFF after 2 automatic travels with no keyboard or mouse "
        "input from you (Turn off after N unattended, in the same card).",
    ),
    "version": (
        "Version",
        "The Valdo Sniper version you are running. A green bar appears at the "
        "top when a newer one is out.",
    ),
    "settings": (
        "Settings",
        "Alert bars, hotkey, how hard each mod is, deadly pairings and reward prices.",
    ),
    "latency": (
        "Listing delay",
        "How long this listing had already been up when your Chrome tab received it: "
        "from the moment the trade site indexed the seller's listing to the moment the "
        "live search delivered it. It is the head start every other sniper had, not "
        "your reaction time. Green under 2s is worth racing, amber 2-5s, red over 5s "
        "is probably already sold.",
    ),
    "price": (
        "Asking price",
        "What the seller wants, in the currency they listed it in. You pay it at "
        "Faustus in their hideout. Turns red when that currency is not the one the "
        "reward is priced in, a common bait (e.g. 20 exalted read as 20 divine). "
        "Chaos and alchemy prices are never flagged: they only ever mean a cheaper map.",
    ),
    "net": (
        "EV (expected value)",
        "Divine you expect to keep after buying: what the reward sells for, minus the "
        "asking price, minus the flat running cost per map. With a failure risk "
        "(the % FAIL beside EV) only the share of maps that succeed counts, so it "
        "is an average over many buys, not a guaranteed profit.",
    ),
    "yield": (
        "Score",
        "EV per unit of difficulty: EV ÷ difficulty × 100. This is what decides "
        "an alert and which listing the hotkey takes, so an easy map with modest "
        "profit can beat a brutal one with more. Same number as the SCORE column in "
        "the list below.",
    ),
    "difficulty": (
        "Difficulty",
        "How hard and risky the map's mods make it; 100 is a typical map. It starts "
        "from the base of the toughest encounter mod (or the clean-map default), then "
        "every dangerous mod and deadly pairing multiplies it. Each mod's part is "
        "shown beside it below. Amber over 100, red over 300.",
    ),
    "price_panel": (
        "Watching",
        "The reward of each Valdo live search you have open, what it sells for and "
        "how long ago that price was fetched - so you know before an alert whether "
        "its EV can be trusted. The dot says how far:\n"
        "Green: a fresh trade price.\n"
        "Amber: overdue for a re-check, from your last session, a poe.ninja "
        "estimate, or a price you pinned - check it before travelling.\n"
        "Red: no buyable listings found, so this reward cannot be priced.\n"
        "Click ↻ to re-price a reward now instead of waiting for its scheduled "
        "refresh; a ↻ before the price means it is being re-fetched right now.",
    ),
    "reward_value": (
        "Map and reward value",
        "The map's layout (its Map Area, e.g. Strand), then what its reward unique "
        "sells for and how long ago that price was checked on the trade site. EV is "
        "worked out from that price.",
    ),
    "feed": (
        "Recent listings",
        "Every listing your searches caught, newest first. Bright rows alerted; dim "
        "rows did not clear the score bar.\n"
        "PRICE  asking price\n"
        "EV  expected profit, in divine\n"
        "SCORE  EV per 100 difficulty\n"
        "DIFF  difficulty (100 = a typical map)\n"
        "AGE  how long ago it arrived\n"
        "Hover a row for its mods; click it to teleport.",
    ),
    "pairing": (
        "Deadly pairing",
        "These mods together are far worse than either one alone, so difficulty is "
        "multiplied again on top of their own multipliers.",
    ),
    "stash": (
        "Where it is in the shop",
        "The item's spot in the seller's stash tab, so you can click it in Faustus' "
        "shop the moment the hideout loads. The grid marks the cell; col and row "
        "count from the top left. The trade site does not say how big the tab is, so "
        "a 12×12 tab is assumed unless the position only fits a quad (24×24) tab. "
        "Unknown for listings caught from the page instead of the network. When "
        "the in-game marker draws two or more boxes in one shop, 'Box N' and its "
        "colour match the numbered box over the game.",
    ),
    "risk": (
        "Failure risk",
        "Chance the map cannot be completed with these mods. A failed map pays nothing "
        "back, so EV already counts only the share of maps that succeed.",
    ),
    "ESTIMATED PRICE": (
        "Estimated price",
        "The reward value is poe.ninja's median, not live trade listings, and can be "
        "well off. Worth a look before travelling.",
    ),
    "CACHED PRICE": (
        "Cached price",
        "The reward value is from your last session and has not been re-checked yet this run.",
    ),
    "YOUR PRICE": (
        "Your price",
        "The reward value is one you pinned in ⚙ Settings, not the market's.",
    ),
}
# reference sources as the reward-value line names them
SOURCE_WORDS = {
    "cached": "last session",
    "live": "poe.ninja estimate",
    "stale": "poe.ninja estimate",
    "override": "your price",
    "manual": "config price",
}
# Reference sources that are poe.ninja's per-map median - the documented
# INACCURATE fallback. Anything priced from these is flagged so a rate-limited
# session can never look like a healthy one.
FALLBACK_SOURCES = frozenset({"live", "stale"})
# A price restored from the previous session: real trade data, but not yet
# reconfirmed this run, so it is flagged more gently than the ninja fallback.
CACHED_SOURCE = "cached"
# A price the user pinned in the settings panel. Flagged for the same reason
# as the two above: the profit on screen came from a number the user typed,
# not from the market, and that is worth knowing before travelling on it.
OVERRIDE_SOURCE = "override"


def _fmt(value) -> str:
    return "" if value is None else f"{value:g}"


def _parse(text: str) -> float | None:
    text = text.strip()
    return None if not text else float(text)


def _ago(seconds: float | None) -> str:
    """How long ago a price was calculated, at the coarsest useful unit.
    Empty when unknown (manual overrides and poe.ninja have no fetch time)."""
    if seconds is None:
        return ""
    if seconds < 60:
        return f"{seconds:.0f}s ago"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m ago"
    return f"{seconds / 3600:.0f}h ago"


def _stash_spot(x: int, y: int) -> tuple[int, str]:
    """(grid side, "bottom right") for a 0-based cell in the seller's tab.

    The trade data gives the cell but not the tab's size, so a normal 12×12
    tab is assumed unless the cell only fits a quad tab (24×24). The words
    split the tab into thirds each way."""
    side = 12 if max(x, y) < 12 else 24
    row = ("top", "middle", "bottom")[min(2, y * 3 // side)]
    col = ("left", "centre", "right")[min(2, x * 3 // side)]
    if row == "middle" and col == "centre":
        return side, "centre"
    return side, f"{row} {col}"


def _display_name(key: str) -> str:
    """Reward keys keep their 'Foil ' prefix internally; the UI drops it."""
    return key.removeprefix("Foil ")


def _shop_spot(view: AlertView) -> ShopSpot | None:
    """The shop marker's spot for an alert, None when its cell is unknown."""
    if view.stash is None:
        return None
    tab, x, y = view.stash
    tier = _tier(view)
    return ShopSpot(
        view.listing_id,
        tab,
        x,
        y,
        caption=_display_name(view.key or view.item_name),
        price=_shop_price(view),
        stats=_shop_stats(view),
        title=" ".join(tier.title.split()) if tier else "",
        colour=tier.accent if tier else "",
    )


def _shop_price(view: AlertView) -> str:
    return f"{view.amount:g}d" if view.currency == "divine" else f"{view.amount:g} {view.currency}"


def _shop_stats(view: AlertView) -> str:
    """The card's second line in game: EV, Score and difficulty, as the
    alert card shows them. Empty for a non-Valdo listing (none apply)."""
    if view.generic:
        return ""
    ev = "?d" if view.net_div is None else f"{view.net_div:+.0f}d"
    ratio = net_yield(view.net_div, view.difficulty)
    score = "?" if ratio is None else f"{ratio:+.0f}"
    return f"EV {ev}  ·  Score {score}  ·  Diff {view.difficulty:g}"


def _tab_names(picked, total: int) -> str:
    """Which tabs a pill warning means: 'Mageblood, Headhunter ×2', or
    'all' when it is every tab (the names would only repeat the list)."""
    if len(picked) == total and total > 1:
        return "all"
    counts: dict[str, int] = {}
    for t in picked:
        if t.get("search_reward"):
            name = _display_name(t["search_reward"])
        elif t.get("search_kind") == "any":
            name = "other search"
        else:
            name = "unknown tab"
        counts[name] = counts.get(name, 0) + 1
    return ", ".join(n if c == 1 else f"{n} ×{c}" for n, c in sorted(counts.items()))


def _reload_notes(tabs) -> list[str]:
    """'Mageblood (+2.7s lag)' for each tab sniper.tablag judged slow: how
    much later its listings now arrive than they would after a reload.

    The extra delay is the tab's recent median minus what the same page
    managed freshly loaded; a page first seen already old has no fresh
    figure, so the other healthy tabs' median stands in for it."""
    healthy = sorted(t["lag_ms"] for t in tabs if not t.get("slow") and t.get("lag_ms"))
    others = healthy[len(healthy) // 2] if healthy else None
    notes = []
    for t in tabs:
        if not t.get("slow"):
            continue
        name = _display_name(t.get("search_reward") or "a tab")
        recent, base = t.get("lag_ms"), t.get("fresh_lag_ms") or others
        if recent is not None and base is not None and recent > base:
            notes.append(f"{name} (+{(recent - base) / 1000:.1f}s lag)")
        else:
            notes.append(name)
    return sorted(notes)


def _num(value: float) -> str:
    """A number for a worked example: one decimal at most, no trailing .0."""
    return f"{value:.1f}".rstrip("0").rstrip(".")


def _money(amount: float, currency: str) -> str:
    """160d / 40c / 3 exalted: the compact form the feed already uses."""
    short = {"divine": "d", "chaos": "c"}.get(currency)
    return f"{amount:g}{short}" if short else f"{amount:g} {currency}"


def _price_status(entry, state: str | None, age_s: float | None, refresh_s: float):
    """One reward's price as the price panel shows it: (price, note, level).

    entry: RewardPrice or None; state: the warm-up state ("done", "working",
    "queued", "pending", "unpriced") or None ("queued" = a recheck the user
    asked for, not started yet). level says how far to trust the price:
    "good" a fresh trade price, "warn" anything to double-check (overdue,
    last session, a poe.ninja estimate, a pinned price), "bad" unpriceable,
    "dim" not priced yet or a fixed config price.
    """
    if entry is None or entry.amount is None:
        note = {
            "working": "fetching…",
            "queued": "queued",
            "pending": "queued",
            "unpriced": "no listings",
        }.get(state or "", "pricing…")
        return ("—", note, "bad" if state == "unpriced" else "dim")
    price = _money(entry.amount, entry.currency)
    ago = _ago(age_s)
    if entry.override_div is not None:
        note, level = "your price", "warn"
    elif entry.source == "manual":
        note, level = "config price", "dim"
    elif entry.source in ("live", "stale"):
        note, level = "poe.ninja estimate", "warn"
    elif entry.source == "cached":
        note, level = "last session" + (f" · {ago}" if ago else ""), "warn"
    elif age_s is not None and age_s > 1.5 * refresh_s:
        # overdue: the scheduled re-price should have replaced it by now
        # (rate limited, or the trade site is struggling)
        note, level = f"{ago} · overdue", "warn"
    else:
        note, level = ago, "good"
    if state == "working":
        price, note = f"↻ {price}", "fetching…"
    elif state == "queued":
        note = "recheck queued"
    return (price, note, level)


def _ev_caption(fail_chance: float) -> dict:
    """The EV cell's caption: 'EV', or 'EV · 15% FAIL' in the risk colour
    when the EV already counts a chance of the map failing."""
    if fail_chance <= 0:
        return {"text": "EV", "fg": DIM}
    return {
        "text": f"EV · {fail_chance:.0%} FAIL",
        "fg": BAD if fail_chance >= 1.0 else RISK_FG,
    }


def _net_breakdown(view, running_cost: float) -> str:
    """NET worked through for this listing, e.g. '160 worth − 52 price − 1
    running = +107d'. Empty when it cannot be shown exactly: another currency
    is involved (the conversion is not on screen), or the parts do not add up
    to the net shown - a sum that disagrees with the number above it would
    explain nothing."""
    if view.generic or view.net_div is None:
        return ""
    if view.currency != "divine" or view.reference_currency != "divine":
        return ""
    keep = 1.0 - view.fail_chance
    if abs(view.reference_amount * keep - view.amount - running_cost - view.net_div) > 0.5:
        return ""
    worth = f"{_num(view.reference_amount)} worth"
    if view.fail_chance:
        worth += f" × {keep:.0%} succeed"
    return (
        f"{worth} − {_num(view.amount)} price − {_num(running_cost)} running\n"
        f"= {view.net_div:+.1f}d"
    )


def _yield_breakdown(net_div: float | None, difficulty: float, bar: float) -> str:
    ratio = net_yield(net_div, difficulty)
    if ratio is None or net_div is None:
        return ""
    verdict = "alerts" if ratio >= bar else "below the bar"
    return (
        f"{net_div:+.1f} EV ÷ {_num(difficulty)} difficulty × 100 = {ratio:+.1f}\n"
        f"alert bar is ≥ {bar:g}, so this {verdict}"
    )


def _difficulty_breakdown(view, base_default: float) -> str:
    """Difficulty rebuilt from the notes beside each mod: max(default, mod
    bases) × every multiplier × every pairing. Empty unless it reproduces the
    score shown (a mod matching two lines notes its multiplier on both)."""
    bases: list[float] = []
    mults: list[float] = []
    try:
        for _text, note, _level in view.mods:
            for part in note.split(" · ") if note else ():
                if part.startswith("base "):
                    bases.append(float(part[5:]))
                elif part.startswith("×"):
                    mults.append(float(part[1:]))
    except ValueError:
        return ""
    mults += [mult for _label, _note, mult in view.pairings]
    base = max([base_default, *bases])
    score = base
    for mult in mults:
        score *= mult
    if abs(score - view.difficulty) > max(0.5, 0.01 * view.difficulty):
        return ""
    start = f"base {_num(base)}" if base in bases else f"clean map {_num(base)}"
    steps = "".join(f" × {m:g}" for m in mults if m != 1)
    return f"{start}{steps} = {view.difficulty:.0f}"


# The stash mini grid's size in pixels (square): 4px per cell on a 12x12 tab
STASH_GRID_PX = 48

# Palette - design A, "Refined". One slate ground, one surface for the alert
# card, 1px hairlines instead of boxes. Colour is kept for meaning only:
# green = good, amber = warning/estimated, red = danger, magenta = jackpot.
BG = "#0f1216"
STRIP = "#0b0e11"  # status strip and mod panel: one step darker than the ground
SURFACE = "#161b21"  # the alert card and runner-up rows
HAIR = "#262e38"  # dividers and card outlines
STASH_BG = "#0b0e11"  # the stash mini grid's tab, one step darker than the card
FG = "#e6eaef"
DIM = "#9aa5b1"
FAINT = "#7d8894"  # diminished: feed rows that did not reach the threshold
ZEBRA = "#12161b"  # every other feed row
GOOD = "#5fd069"
WARN = "#e5b84b"
BAD = "#f06a6a"  # red TEXT on the dark ground
BAD_FILL = "#b23a3a"  # red BACKGROUND under white text (BAD is too light for it)
RELOAD_FG = "#1c1606"  # near-black text on the amber reload bar
PRICE = "#ffffff"
BOX = "#2a323c"  # neutral chip fill
YIELD_BG, YIELD_CAP, YIELD_FG = "#1b2a20", "#a9d8b0", "#6fe07b"
PAIR_BG, PAIR_FG = "#4a1c1c", "#ffd2d2"  # deadly-pairing rows
RISK_BG, RISK_FG = "#3d2f12", "#ffe2a8"  # failure-risk rows: amber, not red
# Runner-up alerts are travel targets too, so each one is a raised band that
# reads as a button rather than a dim line of text, and lifts under the
# pointer to confirm what a click would hit.
RUNNER_BG = SURFACE
RUNNER_BG_HOVER = "#1f2730"
GOOD_BRIGHT = "#7ee089"  # travel button, hovered
BTN_FG = "#0b1a0e"  # dark text on the green travel button
BTN_OFF = "#1d242c"  # travel button with nothing to travel to
MODS_BG = STRIP  # darker panel behind the mod list
DOT_NONE = "#3a434e"  # mod-row marker for a mod that does not score
COUNTDOWN_BG = "#222a33"
# Latency badge outline per state, a darker shade of the text colour.
BADGE_EDGE = {GOOD: "#2d4a33", WARN: "#5c4a1e", BAD: "#5a2626"}
# Jackpot (big net AND big yield). Magenta because every other colour is
# taken, and it must not be readable as any of them at a glance.
JACKPOT = "#d65cff"
JACKPOT_SOFT = "#e7a8ff"  # name and numbers on the dark card
JACKPOT_BANNER = "#a634d1"  # banner fill: dark enough for white text
JACKPOT_YIELD_BG = "#2c1838"
JACKPOT_BTN_FG = "#1c0626"
# super jackpot: gold, the tier above magenta
SUPER = "#ffc233"
SUPER_SOFT = "#ffe08a"
SUPER_BANNER = "#8a5c00"  # dark enough for white text
SUPER_YIELD_BG = "#33280f"
SUPER_BTN_FG = "#2a1d00"
# super mega jackpot: electric cyan, the top tier (no other colour on the
# card is anywhere near it)
MEGA = "#3de8ff"
MEGA_SOFT = "#a8f3ff"
MEGA_BANNER = "#00708a"  # dark enough for white text
MEGA_YIELD_BG = "#0d2a33"
MEGA_BTN_FG = "#00222b"


@dataclass(frozen=True)
class _Tier:
    """Everything that styles one jackpot tier, so each painter picks the
    tier once instead of branching on two flags."""

    accent: str  # frame, countdown, feed row, button
    soft: str  # name and numbers on the dark card
    banner: str  # banner fill
    yield_bg: str  # tinted yield cell
    cap: str  # caption on the tinted cell
    btn_fg: str  # text on the accent-coloured button
    title: str  # banner text
    feed_note: str


JACKPOT_TIER = _Tier(
    JACKPOT,
    JACKPOT_SOFT,
    JACKPOT_BANNER,
    JACKPOT_YIELD_BG,
    "#d9b8e8",
    JACKPOT_BTN_FG,
    "★  JACKPOT",
    "  ★ JACKPOT",
)
SUPER_TIER = _Tier(
    SUPER,
    SUPER_SOFT,
    SUPER_BANNER,
    SUPER_YIELD_BG,
    "#ecd9a8",
    SUPER_BTN_FG,
    "★★  SUPER JACKPOT",
    "  ★★ SUPER",
)
MEGA_TIER = _Tier(
    MEGA,
    MEGA_SOFT,
    MEGA_BANNER,
    MEGA_YIELD_BG,
    "#b3e6f0",
    MEGA_BTN_FG,
    "★★★  SUPER MEGA JACKPOT",
    "  ★★★ MEGA",
)


def _tier(item) -> _Tier | None:
    """The jackpot tier of an AlertView or FeedEntry; None for neither."""
    if getattr(item, "mega_jackpot", False):
        return MEGA_TIER
    if getattr(item, "super_jackpot", False):
        return SUPER_TIER
    return JACKPOT_TIER if item.jackpot else None


TITLE = "Valdo Sniper"
TRADE_URL = "https://www.pathofexile.com/trade/search"
# A jackpot's alarm plays SOUND_PLAYS times - once each, currently (any
# repeats are baked into the WAV, see sound.repeat_wav). Until it has finished, a
# routine alert sound is skipped rather than cut it off.
SOUND_PLAYS = {"jackpot": JACKPOT_PLAYS, "super": SUPER_JACKPOT_PLAYS, "mega": MEGA_JACKPOT_PLAYS}
# one play's length if the WAV cannot be read: the default alarms run
# 3.75 s (Alarm02) and 4.0 s (Alarm03)
JACKPOT_SOUND_S = 4.0
# A failed travel shows in a red bar at the top for this long (or until the
# next press / a travel that works), then clears.
TRAVEL_FAIL_S = 10.0
# the settings panel's alert sound choices (sound.SOUND_STYLES), in order
SOUND_STYLE_LABELS = {"short": "Short", "jingle": "Soft jingle", "windows": "Windows"}
# the settings panel's alert tier toggles (config.ALERT_TIERS)
TIER_NAMES = {"normal": "Normal", "jackpot": "Jackpot", "super": "Super", "mega": "Super mega"}
# the settings panel's Test button shows the shop grid over the game this long
SHOP_TEST_S = 10.0
# while the marker is up, the mouse is read this often for the purchase
# click in a box (a click is held ~60-120ms, so none slips between reads)
BUY_POLL_MS = 15
# the mods panel's font sizes are given in the app's point sizes (9 = mod
# text); at a 1440-high game this many pixels per point
PANEL_PX_PER_PT = 15 / 9
# the main window's smallest size; the alert pop-up lifts the height limit
MIN_SIZE = (470, 380)
# space kept under the alert card in the pop-up, so its border shows
POPUP_GAP = 8
# while the pop-up shows, how often to check whether it was minimized
POPUP_WATCH_MS = 100
# a window resize is logged once it has been still this long (see
# _window_configured): a drag fires a <Configure> per pixel
SIZE_LOG_SETTLE_MS = 700
# plain words for the userscript's click_result reasons
FAIL_TEXT = {
    "row_gone": "listing is gone from the trade page",
    "item_no_longer_available": "item already sold",
    "already_clicked": "already traveled - press TELEPORT again to re-travel",
    "button_missing": "no Travel button on that listing",
    # re-travel (a traveled listing clicked again): refresh the row, click once
    "retravel_busy": "still refreshing that listing",
    "refresh_missing": "no Refresh button on that listing",
    "refresh_timeout": "listing did not refresh in time - click again to retry",
}
# click_result reasons meaning the listing is gone (sold or delisted): a
# jackpot alarm still ringing for it has nothing left to announce
GONE_REASONS = frozenset({"row_gone", "item_no_longer_available"})
# a preset clicked again this soon is ignored: its tabs are still loading
PRESET_REPEAT_S = 30.0
# Font roles -> the first installed family. Every _font() call names a role,
# so a machine without (say) Bahnschrift degrades instead of rendering Tk's
# fallback serif.
FONT_ROLES = {
    "ui": ("Segoe UI", "Arial"),
    "semi": ("Segoe UI Semibold", "Segoe UI", "Arial"),
    "num": ("Bahnschrift SemiBold", "Bahnschrift", "Segoe UI Semibold", "Arial"),
    "mono": ("Cascadia Mono", "Consolas", "Courier New"),
    "icon": ("Segoe Fluent Icons", "Segoe MDL2 Assets"),
}
# Header glyphs: Segoe icon-font codepoints, or plain symbols without one.
ICON_GLYPHS = {"settings": "", "volume": "", "mute": "", "refresh": "", "search": ""}
PLAIN_GLYPHS = {"settings": "⚙", "volume": "🔊", "mute": "🔇", "refresh": "↻", "search": "⌕"}


# How long "Updated to vX" stays in the strip after a restart into it
UPDATED_NOTICE_MS = 120_000


def _update_pill(status: UpdateStatus) -> tuple[str, str, str]:
    """(pill text, dot colour, text colour) for a self-update state."""
    v = f"v{status.version}"
    return {
        "available": (f"↑ {v} out", GOOD, GOOD),
        "downloading": (f"↑ {v} downloading…", FAINT, DIM),
        "ready": (f"↑ {v} · restart", GOOD, GOOD),
        "failed": (f"↑ {v} failed", WARN, WARN),
        "installed": (f"✓ updated to {v}", GOOD, DIM),
    }.get(status.state, (f"↑ {v}", FAINT, DIM))


def _update_banner(status: UpdateStatus, packaged: bool) -> tuple[str, str, str] | None:
    """(headline, hint, background) for the update bar at the top of the
    window, or None when there is nothing to announce (just installed)."""
    v = f"v{status.version}"
    if status.state == "ready":
        return (
            f"↑  UPDATE {v} READY",
            f"Click to restart into it now (you have v{__version__}). "
            "Otherwise it installs the next time you start Valdo Sniper.",
            GOOD,
        )
    if status.state == "downloading":
        return (
            f"↑  NEW VERSION {v}",
            "Downloading in the background. Nothing changes until you restart.",
            GOOD,
        )
    if status.state == "failed":
        return (
            f"↑  NEW VERSION {v}: download failed",
            "Click to open the release page and download it by hand.",
            WARN,
        )
    if status.state == "available":
        how = (
            "Click to open the release page."
            if packaged
            else "Running from source: git pull and restart. Click for what changed."
        )
        return (f"↑  NEW VERSION {v} IS OUT", f"You have v{__version__}. {how}", GOOD)
    return None


def _update_help(status: UpdateStatus, packaged: bool) -> tuple[str, str]:
    v = f"v{status.version}"
    if status.state == "ready":
        return (
            f"Update {v} is ready",
            f"Downloaded and verified. Click to restart into {v} now (takes a few "
            "seconds; live alerts on screen are dropped, open trade tabs reconnect by "
            "themselves). Or keep going: it installs the next time you start Valdo "
            f"Sniper. You are on v{__version__}.",
        )
    if status.state == "downloading":
        return (
            f"Downloading {v}",
            "A newer version is downloading in the background. Nothing changes until you restart.",
        )
    if status.state == "failed":
        return (
            f"Update {v} did not download",
            f"The download failed or did not verify ({status.detail or 'unknown error'}). "
            "It is retried later by itself. Click to open the release page and "
            "download it by hand.",
        )
    if status.state == "installed":
        return (
            f"Updated to {v}",
            "Valdo Sniper restarted into the new version. Click to see what changed.",
        )
    how = (
        "Updates download by themselves when auto_download is on."
        if packaged
        else "You are running from source: git pull (or download the ZIP again) and "
        "restart start.bat."
    )
    return (
        f"Version {v} is out",
        f"You are on v{__version__}. {how} Click to open the release page.",
    )


class _Pill:
    """Status-strip item: a coloured square and a short label.

    `config(text=, fg=)` mirrors the tk.Label calls the drain loop already
    makes: `fg` colours the square, and the text stays quiet unless the
    state is a problem worth reading (amber/red)."""

    def __init__(self, parent: tk.Widget, font):
        self.frame = tk.Frame(parent, bg=STRIP)
        self._dot = tk.Frame(self.frame, bg=FAINT, width=7, height=7)
        self._dot.pack(side="left", padx=(0, 6))
        self._label = tk.Label(self.frame, text="", bg=STRIP, fg=DIM, font=font)
        self._label.pack(side="left")
        self.widgets = (self.frame, self._dot, self._label)  # for hover help

    def config(
        self, text: str | None = None, fg: str | None = None, text_fg: str | None = None
    ) -> None:
        if text is not None:
            self._label.config(text=text)
        if fg is not None:
            self._dot.config(bg=fg)
            self._label.config(fg=text_fg or (fg if fg in (BAD, WARN) else DIM))

    def pack(self, **kw) -> None:
        self.frame.pack(**kw)

    def bind(self, sequence: str, func) -> None:
        for widget in (self.frame, self._dot, self._label):
            widget.bind(sequence, func)

    def set_cursor(self, cursor: str) -> None:
        for widget in (self.frame, self._dot, self._label):
            widget.configure(cursor=cursor)


def _not_a_key(combo: str) -> str:
    """Why a typed key can't be bound, for the settings note."""
    try:
        mouse_combo(combo)
    except ValueError as e:  # left/right click, a mis-built mouse combo
        return str(e)
    return f"{combo!r} is not a key"


class Overlay:
    def __init__(
        self,
        root: tk.Tk,
        bus: Bus,
        config: Config,
        on_travel=None,  # Callable[[str], None]: user clicked an alert row
        # Callable[[ModScoringConfig, float, str], str | None]: settings
        # applied (scoring, min_yield, hotkey combo) -> error or None
        on_settings_change=None,
        # Callable[[str, float | None], None]: pin a reward's reference price
        # for this session (None clears it back to automatic pricing)
        on_price_override=None,
        # Callable[[str], None]: price panel recheck button - re-price this
        # reward now rather than at its next scheduled refresh
        on_price_recheck=None,
        # Callable[[float, float], None]: jackpot bars (min net, min yield)
        on_jackpot_change=None,
        # Callable[[tuple[str, ...]], None]: the alert tiers switched off
        on_muted_tiers=None,
        # Callable[[AutoTravelConfig], None]: opt-in automatic travel/buy
        on_auto_change=None,
        overrides_path=None,  # Path for scoring_overrides.yaml persistence
        # Callable[[], None]: update pill clicked with an update staged
        on_update_install=None,
        # Callable[[str], str | None]: the pop-up's close key changed in the
        # panel -> error or None (the old key stays on an error)
        on_popup_key=None,
        # Callable[[str], str | None]: the second teleport key changed in
        # the panel ("" = none) -> error or None
        on_second_hotkey=None,
    ):
        self._root = root
        self._bus = bus
        self._config = config
        self._on_travel = on_travel
        self._on_settings_change = on_settings_change
        self._on_price_override = on_price_override
        self._on_price_recheck = on_price_recheck
        self._on_jackpot_change = on_jackpot_change
        self._on_muted_tiers = on_muted_tiers
        self._on_auto_change = on_auto_change
        self._muted_tiers: tuple[str, ...] = config.alerts.muted_tiers
        self._auto: AutoTravelConfig = config.auto_travel
        # the last auto-travel settings handed to the app (see _apply_auto)
        self._auto_sent: AutoTravelConfig = config.auto_travel
        # the open Settings panel's auto-travel switch redraw, while open
        self._refresh_auto_panel = None
        self._on_update_install = on_update_install
        self._on_popup_key = on_popup_key
        self._on_second_hotkey = on_second_hotkey
        self._update: UpdateStatus | None = None
        self._jackpot_net = config.alerts.jackpot_min_net
        self._jackpot_yield = config.alerts.jackpot_min_yield
        self._super_net = config.alerts.super_jackpot_min_net
        self._super_yield = config.alerts.super_jackpot_min_yield
        self._mega_net = config.alerts.mega_jackpot_min_net
        self._mega_yield = config.alerts.mega_jackpot_min_yield
        self._overrides_path = overrides_path
        # reward -> divine, the session price corrections currently applied.
        # Kept here so the panel only pushes what actually changed and can be
        # reopened showing the corrections still in force.
        self._price_overrides: dict[str, float] = {}
        # per-reward widgets of the open settings panel's price editor
        self._price_entries: dict[str, tk.Entry] = {}
        self._price_labels: dict[str, tk.Label] = {}
        self._scoring_config = config.mod_scoring
        self._current_threshold = config.thresholds.min_yield
        self._current_min_net = config.thresholds.min_net
        self._current_void_min_net = config.thresholds.void_min_net
        self._current_running_cost = config.thresholds.running_cost
        self._current_combo = config.hotkey.combo
        self._second_combo = config.hotkey.secondary  # "" = none
        self._raise_on_hotkey = config.hotkey.raise_overlay
        # off: an ordinary window the game (or anything clicked) covers
        self._always_on_top = config.window.always_on_top
        # true: links/live searches open in the dedicated fast-Chrome profile
        self._fast_chrome = config.browser.fast_chrome
        # Alert pop-up (config.popup): an alert arriving while this window is
        # minimized brings it back without focus, cropped to its alert card
        # and see-through. The teleport hotkey (or a travel, or a click on
        # it) opens the whole window; the close key minimizes it again.
        self._popup_enabled = config.popup.enabled
        self._popup_opacity = config.popup.opacity
        self._popup_key = config.popup.dismiss_key
        # the window's full (width, height) while the pop-up shows; None =
        # not showing
        self._popup_full: tuple[int, int] | None = None
        self._popup_fit_id: str | None = None
        self._popup_watch_id: str | None = None
        self._popup_closing = ""  # why it is being minimized ("key"), if it is
        # a size set while minimized, which Tk misreports until the window
        # is back (see _normal_size)
        self._size_while_minimized: tuple[int, int] | None = None
        # read by the close key's hook thread (sniper.hotkey.KeyHook), so a
        # press while no pop-up shows never even reaches the bus
        self.popup_showing = threading.Event()
        # In-game shop marker (sniper.shopgrid / sniper.shopoverlay): after a
        # travel click lands, the seller's item cell is outlined over the
        # game once the hideout starts loading
        self._shop_enabled = config.shop_overlay.enabled
        # the traveled map's card and mods beside the Merchant window
        self._shop_panel = config.shop_overlay.panel
        self._shop_view: AlertView | None = None  # the alert traveled to
        # the purchase-click watch: its after() id, the button it reads,
        # whether it was down at the last read, and the box it went down in
        self._buy_watch_id: str | None = None
        self._buy_vk = 0
        self._buy_down = False
        self._buy_press: int | None = None
        self._shop_grid: ShopGrid | None = config.shop_overlay.grid  # None = default
        self._shop_marker = ShopMarker(config.shop_overlay.seconds)
        self._shop_window: ShopMarkerWindow | None = None  # built on first use
        # listing id -> the traveled alert, until the click's result arrives
        self._shop_pending: dict[str, AlertView] = {}
        # every alert seen lately (listing id -> (view, first seen)): the
        # traveled seller's other items are marked too
        self._shop_seen: dict[str, tuple[AlertView, float]] = {}
        self._shop_gone: set[str] = set()  # travels found these sold/delisted
        self._client_log: str | None = None  # the PoE log followed, if any
        self._shop_tick_id: str | None = None
        # listing id -> its box number while the marker is armed or up with
        # two or more boxes, so the app labels each listing like the game
        self._shop_boxes: dict[str, int] = {}
        self._shop_box_spots: tuple[ShopSpot, ...] = ()
        self._shop_box_colours: dict[str, str] = {}  # listing id -> box colour
        self._calibrating = False
        self._calibrator: Calibrator | None = None
        self._shop_fields: dict[str, tk.Entry] = {}  # the open settings panel's
        self._shop_note: tk.Label | None = None
        self._fail_token = 0  # cancels a pending hide of the failure bar
        self._tune_window: tk.Toplevel | None = None
        self._settings_tab = ""  # the settings tab last open, this session
        self._tooltip: tk.Toplevel | None = None
        # hover help: the widget group whose help is showing or pending,
        # and the pending after() id (see _bind_help)
        self._help_group: tuple | None = None
        self._help_win: tk.Toplevel | None = None  # built once, see _build_help_win
        self._alerts: tuple[AlertView, ...] = ()
        self._muted = False
        self._volume = config.alerts.volume
        self._sound_style = config.alerts.sound_style  # sound.SOUND_STYLES
        # A jackpot's alarm plays to the end (SOUND_PLAYS times): until then
        # a routine alert sound must not cut it off (monotonic finish time)
        self._jp_sound_until = 0.0
        # the jackpot listings that alarm is announcing; once a travel finds
        # every one of them gone, the alarm stops early
        self._jp_sound_ids: set[str] = set()
        self._jp_tier: _Tier = JACKPOT_TIER  # the banner's current tier
        # (kind, sound path, volume) -> playable WAV | None; see _alert_wav.
        # A DICT, not a single slot: the alert kinds alternate, and a
        # one-entry cache would rescale a ~240 KB WAV on the alert path
        # every time the kind changed - exactly what the warm-up prevents.
        self._wav_cache: dict[tuple[str, str, float], str | None] = {}
        self._sound = SoundWorker(
            self._sound_backend,
            on_error=lambda e: event("alert_sound_error", error=repr(e)),
        )
        # after a travel, the traveled listing stays pinned in the top slot
        # for traveled_display_seconds instead of vanishing instantly
        self._pinned_top: AlertView | None = None
        self._pinned_until = 0.0
        self._pinned_at = 0.0  # when it was traveled to (TELEPORT AGAIN after RETRAVEL_GAP_S)
        self._pin_token = 0
        # shared Font objects, keyed by (family, base size, weight):
        # Ctrl+/Ctrl- rescale every widget through them (see _zoom)
        self._fonts: dict[tuple, tkfont.Font] = {}
        self._font_scale = 1.0
        # (calculating, ready, total, per-reward rows) from the price warm-up
        self._warmup: tuple | None = None
        self._ninja_status = "manual"
        self._pricing_health = None  # PricingHealth | None
        self._skew_logged = False  # clock-skew warning is logged once per run

        root.title(TITLE)
        self._icon_images = app_icon.apply(root)  # kept referenced: see icon.apply
        root.configure(bg=BG)
        root.attributes("-topmost", self._always_on_top)
        root.geometry("515x800+40+40")
        # the four-column headline needs the width; below this the numbers
        # and their unit captions start clipping
        root.minsize(*MIN_SIZE)
        # a click into the pop-up opens the whole window. (Being minimized
        # is watched by polling, not <Unmap>: see minimize_without_focus.)
        root.bind("<FocusIn>", self._popup_focused, add="+")
        # every settled change of the window's size is logged, so a window
        # that "keeps shrinking" can be traced to what shrank it
        self._size_logged: tuple[int, int] | None = None
        self._size_log_id: str | None = None
        root.bind("<Configure>", self._window_configured, add="+")
        # bind_all so the zoom keys work from the settings panel too
        root.bind_all("<Control-plus>", lambda e: self._zoom(+1))
        root.bind_all("<Control-equal>", lambda e: self._zoom(+1))
        root.bind_all("<Control-KP_Add>", lambda e: self._zoom(+1))
        root.bind_all("<Control-minus>", lambda e: self._zoom(-1))
        root.bind_all("<Control-KP_Subtract>", lambda e: self._zoom(-1))
        root.bind_all("<Control-0>", lambda e: self._zoom(0))  # reset

        installed = set(tkfont.families(root))
        self._families = {
            role: next((f for f in names if f in installed), names[-1])
            for role, names in FONT_ROLES.items()
        }
        self._glyph = ICON_GLYPHS if self._families["icon"] in installed else PLAIN_GLYPHS
        # Connected live-search tabs. Zero means the user has not finished
        # setup (or closed every tab), so the idle card becomes a setup guide.
        self._tab_count = 0
        self._tabs_need_install = True
        # reward keys the connected tabs watch: a preset skips those
        self._open_rewards: set[str] = set()
        # the league poe.ninja resolved ("auto"), for the preset tab URLs
        self._league: str | None = None
        # preset name -> monotonic time its tabs were last opened
        self._preset_opened: dict[str, float] = {}
        host = config.server.host if config.server.host not in ("0.0.0.0", "") else "127.0.0.1"
        self._install_url = f"http://{host}:{config.server.port}{INSTALL_PATH}"

        # ---- status strip: tabs | game | prices ........... mute  settings
        strip = tk.Frame(root, bg=STRIP)
        strip.pack(fill="x")
        inner = tk.Frame(strip, bg=STRIP)
        inner.pack(fill="x", padx=12, pady=7)
        self._tabs_label = _Pill(inner, self._font("ui", 9))
        self._tabs_label.pack(side="left")
        self._tabs_label.config(text="0 tabs", fg=BAD)
        # clicking it opens the installer whenever the script is missing/old
        self._tabs_label.bind("<Button-1>", lambda e: self._tabs_clicked())
        self._game_label = _Pill(inner, self._font("ui", 9))
        self._game_label.pack(side="left", padx=(14, 0))
        self._game_label.config(text="PoE ?", fg=FAINT)
        self._price_label = _Pill(inner, self._font("ui", 9))
        self._price_label.pack(side="left", padx=(14, 0))
        self._price_label.config(text="Prices", fg=FAINT)
        # self-update: shown only once a newer version exists
        self._update_pill = _Pill(inner, self._font("ui", 9))
        self._update_pill.bind("<Button-1>", lambda e: self._update_clicked())
        self._update_pill.set_cursor("hand2")
        self._bind_help(self._update_pill.widgets, self._update_help)
        tune_btn = tk.Label(
            inner,
            text=self._glyph["settings"],
            bg=STRIP,
            fg=DIM,
            font=self._font("icon", 11),
            cursor="hand2",
        )
        tune_btn.pack(side="right")
        tune_btn.bind("<Button-1>", lambda e: self._open_tuning())
        self._mute_btn = tk.Label(
            inner,
            text=self._glyph["volume"],
            bg=STRIP,
            fg=DIM,
            font=self._font("icon", 11),
            cursor="hand2",
        )
        self._mute_btn.pack(side="right", padx=(0, 12))
        self._mute_btn.bind("<Button-1>", lambda e: self._toggle_mute())
        # auto travel's master switch, always in sight: red while it is on
        self._auto_btn = tk.Label(inner, bg=BOX, font=self._font("semi", 8), padx=6, cursor="hand2")
        self._auto_btn.pack(side="right", padx=(0, 12))
        self._auto_btn.bind("<Button-1>", lambda e: self._toggle_auto())
        self._show_auto_btn()
        self._version_label = tk.Label(
            inner,
            text=f"v{__version__}",
            bg=STRIP,
            fg=FAINT,
            font=self._font("ui", 9),
        )
        self._version_label.pack(side="right", padx=(0, 12))
        self._bind_help(self._tabs_label.widgets, HELP["tabs"])
        self._bind_help(self._game_label.widgets, HELP["game"])
        self._bind_help(self._price_label.widgets, HELP["prices"])
        self._bind_help((self._mute_btn,), HELP["mute"])
        self._bind_help((self._auto_btn,), HELP["auto"])
        self._bind_help((tune_btn,), HELP["settings"])
        self._bind_help((self._version_label,), HELP["version"])
        tk.Frame(root, bg=HAIR, height=1).pack(fill="x")

        # A newer release (sniper.updater), announced at the very top: the
        # strip's small pill was easy to run for days without noticing. Click
        # = what the pill does (restart into a staged update, else open the
        # release page); ✕ hides it until the next state or version.
        self._update_bar = tk.Frame(root, bg=GOOD, cursor="hand2")
        self._update_close = tk.Label(
            self._update_bar,
            text="✕",
            bg=GOOD,
            fg=BTN_FG,
            font=self._font("ui", 11, "bold"),
            padx=12,
            cursor="hand2",
        )
        self._update_close.pack(side="right", fill="y")
        self._update_title = tk.Label(
            self._update_bar,
            text="",
            bg=GOOD,
            fg=BTN_FG,
            font=self._font("ui", 11, "bold"),
            anchor="w",
            cursor="hand2",
        )
        self._update_title.pack(fill="x", padx=12, pady=(5, 0))
        self._update_hint = tk.Label(
            self._update_bar,
            text="",
            bg=GOOD,
            fg=BTN_FG,
            font=self._font("ui", 8),
            anchor="w",
            justify="left",
            wraplength=440,
            cursor="hand2",
        )
        self._update_hint.pack(fill="x", padx=12, pady=(0, 5))
        for w in (self._update_bar, self._update_title, self._update_hint):
            w.bind("<Button-1>", lambda e: self._update_clicked())
        self._update_close.bind("<Button-1>", lambda e: self._dismiss_update())
        self._update_dismissed: tuple[str, str] | None = None  # (state, version)

        # A failed travel, at the very top where the eye already is after a
        # press (it used to be a line at the bottom, under the feed). Shown
        # for TRAVEL_FAIL_S; a click dismisses it.
        self._fail_bar = tk.Label(
            root,
            text="",
            bg=BAD_FILL,
            fg="white",
            font=self._font("ui", 11, "bold"),
            anchor="w",
            justify="left",
            wraplength=490,
            padx=12,
            pady=6,
            cursor="hand2",
        )
        self._fail_bar.bind("<Button-1>", lambda e: self._hide_fail())

        # Slow-tab warning: an amber bar of its own, shown only while a tab
        # has fallen behind (sniper.tablag). It used to be a few words at the
        # end of the tabs pill and was easy to miss; every second of that
        # lag is a head start for every other sniper.
        self._reload_bar = tk.Frame(root, bg=WARN)
        self._reload_label = tk.Label(
            self._reload_bar,
            text="",
            bg=WARN,
            fg=RELOAD_FG,
            font=self._font("ui", 10, "bold"),
            anchor="w",
            justify="left",
            wraplength=490,
        )
        self._reload_label.pack(fill="x", padx=12, pady=(5, 0))
        self._reload_hint = tk.Label(
            self._reload_bar,
            text="Press F5 in that Chrome tab: a live search left open for hours falls behind.",
            bg=WARN,
            fg=RELOAD_FG,
            font=self._font("ui", 8),
            anchor="w",
        )
        self._reload_hint.pack(fill="x", padx=12, pady=(0, 5))
        self._bind_help((self._reload_bar, self._reload_label, self._reload_hint), HELP["reload"])

        # A tab whose live search is down (its socket closed and stayed
        # closed, "Live Search retry limit exceeded", or rate-limited): big
        # and red, because that tab pushes no listing until it is back -
        # while its script keeps checking in, so nothing else looks wrong.
        self._dead_bar = tk.Frame(root, bg=BAD_FILL)
        self._dead_label = tk.Label(
            self._dead_bar,
            text="",
            bg=BAD_FILL,
            fg="white",
            font=self._font("ui", 15, "bold"),
            anchor="w",
            justify="left",
            wraplength=490,
        )
        self._dead_label.pack(fill="x", padx=12, pady=(10, 2))
        self._dead_hint = tk.Label(
            self._dead_bar,
            text="",
            bg=BAD_FILL,
            fg="white",
            font=self._font("ui", 9),
            anchor="w",
            justify="left",
            wraplength=490,
        )
        self._dead_hint.pack(fill="x", padx=12, pady=(0, 10))
        self._bind_help((self._dead_bar, self._dead_label, self._dead_hint), HELP["stopped"])
        self._dead_tabs: set[str] = set()  # tab ids already announced

        # What is being watched - each searched reward with its price - is
        # the idle card's Watching panel (_render_price_panel); an alert
        # names its own reward's price. No separate line up here: it only
        # repeated the panel and pushed the alert card down.
        self._reward_prices: tuple = ()
        # RewardPrice.age_s is as of the push; ages shown are counted on
        # from when it arrived so "4m ago" keeps ticking between pushes
        self._reward_prices_at = time.monotonic()
        self._watch_extra: list[str] = []  # generic / unidentified tab notes

        # ---- the alert card. Every block inside it is optional except the
        # title row; _show_alert_body packs the visible ones in _card_blocks
        # order. The outline thickens to 2px magenta for a jackpot.
        self._card = tk.Frame(
            root, bg=SURFACE, highlightthickness=1, highlightbackground=HAIR, highlightcolor=HAIR
        )
        self._card.pack(fill="x", padx=12, pady=(8, 0))
        card = self._card

        self._jackpot_banner = tk.Frame(card, bg=JACKPOT_BANNER)
        self._jp_left = tk.Label(
            self._jackpot_banner,
            text="★  JACKPOT",
            bg=JACKPOT_BANNER,
            fg="white",
            font=self._font("ui", 12, "bold"),
        )
        self._jp_left.pack(side="left", padx=(12, 0), pady=6)
        self._jp_right = tk.Label(
            self._jackpot_banner, text="", bg=JACKPOT_BANNER, fg="white", font=self._font("num", 12)
        )
        self._jp_right.pack(side="right", padx=(0, 12))
        self._bind_help((self._jackpot_banner, self._jp_left, self._jp_right), self._jackpot_help)
        # currency-mismatch banner (the scam guard)
        self._banner = tk.Label(
            card, text="", bg=BAD_FILL, fg="white", font=self._font("ui", 11, "bold"), pady=4
        )

        # title row: reward name | latency badge | travel button
        self._title_row = tk.Frame(card, bg=SURFACE)
        self._key_label = tk.Label(
            self._title_row,
            text="Waiting for listings…",
            bg=SURFACE,
            fg=FG,
            font=self._font("semi", 16),
            anchor="w",
        )
        self._key_label.pack(side="left", fill="x", expand=True)
        # Travel button. A Frame of labels rather than a tk.Button so it can
        # carry the hotkey as a keycap. Pressing it is one user input driving
        # one server action - the same contract as the hotkey, routed
        # through the identical _click_top path. Labels never take keyboard
        # focus, so clicking it never pulls focus from the game.
        self._travel_btn = tk.Frame(self._title_row, bg=GOOD)
        self._travel_text = tk.Label(
            self._travel_btn, text="TELEPORT", bg=GOOD, fg=BTN_FG, font=self._font("ui", 10, "bold")
        )
        self._travel_text.pack(side="left", padx=(12, 8), pady=7)
        self._travel_key = tk.Label(
            self._travel_btn,
            text="",
            bg=BTN_FG,
            fg=GOOD,
            font=self._font("mono", 10, "bold"),
            padx=5,
        )
        self._travel_enabled = False
        self._travel_jackpot: _Tier | None = None
        for widget in (self._travel_btn, self._travel_text, self._travel_key):
            widget.bind("<Button-1>", lambda e: self._travel_enabled and self._click_top())
            widget.bind("<Enter>", lambda e: self._paint_travel(hover=True))
            widget.bind("<Leave>", lambda e: self._paint_travel(hover=False))
        self._travel_btn.pack(side="right", padx=(10, 0))
        self._bind_help((self._travel_btn, self._travel_text, self._travel_key), self._travel_help)
        # How stale the listing already was when we first saw it. Sits next
        # to the travel button because it is a go/no-go signal: the longer it
        # was live before reaching us, the more likely it is already sold.
        self._age_label = tk.Label(
            self._title_row,
            text="",
            bg=SURFACE,
            fg=DIM,
            font=self._font("mono", 9),
            padx=5,
            pady=1,
            highlightthickness=0,
        )
        self._age_label.pack(side="right")
        self._bind_help((self._age_label,), HELP["latency"])
        self._set_travel_button(has_target=False, pinned=False)  # nothing yet at startup

        # Identity line for a generic (non-Valdo) alert: a rare's own name
        # and the seller. Valdo alerts do not need it - the reward IS the
        # identity.
        # For a Valdo alert it says what the reward is worth and how old
        # that price is - the number NET is worked out from.
        self._subtitle = tk.Label(
            card,
            text="",
            bg=SURFACE,
            fg=DIM,
            font=self._font("ui", 10),
            anchor="w",
            justify="left",
            wraplength=470,  # wraps rather than clipping a long source note
        )
        self._bind_help(
            (self._subtitle,),
            lambda: (
                None
                if self._top_view() is None or self._top_view().generic
                else HELP["reward_value"]
            ),
        )

        # Where the item sits in the seller's tab: a mini grid with the cell
        # marked, then "bottom right · tab 7 · col 9, row 9". Read during the
        # hideout load so the click at Faustus is already aimed.
        self._stash_row = tk.Frame(card, bg=SURFACE)
        self._stash_grid = tk.Canvas(
            self._stash_row,
            width=STASH_GRID_PX + 2,
            height=STASH_GRID_PX + 2,
            bg=SURFACE,
            highlightthickness=0,
        )
        self._stash_grid.pack(side="left")
        self._stash_where = tk.Label(
            self._stash_row, text="", bg=SURFACE, fg=FG, font=self._font("semi", 13)
        )
        self._stash_where.pack(side="left", padx=(10, 0))
        self._stash_detail = tk.Label(
            self._stash_row, text="", bg=SURFACE, fg=DIM, font=self._font("ui", 10)
        )
        self._stash_detail.pack(side="left", padx=(10, 0))
        self._stash_widgets = (
            self._stash_row,
            self._stash_grid,
            self._stash_where,
            self._stash_detail,
        )
        self._bind_help(self._stash_widgets, HELP["stash"])

        # First-run guide: shown in place of the numbers while no live-search
        # tab is connected. Every row acts on a click only. Step 2 opens a
        # ready-made set of searches (sniper.presets): building the first
        # search was where new users stalled.
        self._setup_panel = tk.Frame(card, bg=SURFACE)
        starter = presets.HIGH_PROFIT
        for num, text, action in (
            ("1", "Install the browser script", self._open_install),
            (
                "2",
                f"Open the {starter.name} live searches ({len(starter.searches)} tabs)",
                self._first_run_preset,
            ),
        ):
            line = tk.Frame(self._setup_panel, bg=SURFACE)
            line.pack(fill="x", pady=(0, 5))
            parts = (
                line,
                tk.Label(
                    line, text=num, bg=HAIR, fg=FG, font=self._font("mono", 9, "bold"), width=2
                ),
                tk.Label(line, text=text, bg=SURFACE, fg=FG, font=self._font("ui", 10), anchor="w"),
                tk.Label(line, text="→", bg=SURFACE, fg=GOOD, font=self._font("ui", 10, "bold")),
            )
            parts[1].pack(side="left")
            parts[2].pack(side="left", padx=(8, 0))
            parts[3].pack(side="right")
            for widget in parts:
                widget.configure(cursor="hand2")
                widget.bind("<Button-1>", lambda e, act=action: act())
        self._trade_link = tk.Label(
            self._setup_panel,
            text="or build your own search on the trade site →",
            bg=SURFACE,
            fg=DIM,
            font=self._font("ui", 9),
            anchor="w",
            cursor="hand2",
        )
        self._trade_link.pack(fill="x", padx=(30, 0), pady=(0, 6))
        self._trade_link.bind("<Button-1>", lambda e: self._open_link(TRADE_URL))
        self._bind_help(
            (self._trade_link,),
            (
                "Your own searches",
                "Any trade search for foil Valdo maps works: set it up, press Search, then "
                "Activate Live Search. Open it in Chrome so the browser script sees it.",
            ),
        )
        # what the preset click did; packed under the trade link on first use
        self._setup_note = tk.Label(
            self._setup_panel,
            text="",
            bg=SURFACE,
            fg=GOOD,
            font=self._font("ui", 9),
            anchor="w",
            justify="left",
            wraplength=440,
        )
        tk.Label(
            self._setup_panel,
            text="First: chrome://extensions → Tampermonkey → Details →\n"
            "turn on “Allow User Scripts”. Chrome runs nothing without it.\n"
            "The tabs light turns green once a search tab connects.",
            bg=SURFACE,
            fg=FAINT,
            font=self._font("ui", 9),
            justify="left",
            anchor="w",
        ).pack(fill="x", pady=(2, 0))

        # The four numbers that decide a snipe, in the order you read them:
        # what you pay, what you make, what it is worth per unit of pain,
        # and how much pain. The frame's HAIR background showing through the
        # 1px gaps between cells IS the divider grid.
        self._stats = tk.Frame(card, bg=HAIR)
        self._stat_cells: dict[str, tk.Frame] = {}
        self._stat_caps: dict[str, tk.Label] = {}
        self._stat_vals: dict[str, tk.Label] = {}
        # widgets inside a cell beyond its caption and number (the net's
        # "div" unit and the row holding it): clickable and hoverable too
        self._stat_extras: list[tk.Widget] = []
        last = len(STAT_COLUMNS) - 1
        for col, (key, caption) in enumerate(STAT_COLUMNS):
            self._stats.grid_columnconfigure(col, weight=1, uniform="stat")
            cell = tk.Frame(self._stats, bg=SURFACE)
            cell.grid(row=0, column=col, sticky="nsew", padx=(0, 0 if col == last else 1), pady=1)
            cap = tk.Label(
                cell, text=caption, bg=SURFACE, fg=DIM, font=self._font("ui", 7, "bold"), anchor="w"
            )
            cap.pack(fill="x", padx=12, pady=(8, 0))
            extras: tuple[tk.Widget, ...] = ()
            if key == "profit":
                # "+15 div": the unit follows the number, smaller, so a
                # three-digit net still fits the cell
                row = tk.Frame(cell, bg=SURFACE)
                row.pack(fill="x", padx=12, pady=(0, 6))
                val = tk.Label(row, text="", bg=SURFACE, fg=PRICE, font=self._font("num", 21))
                val.pack(side="left")
                self._net_unit = tk.Label(
                    row, text="", bg=SURFACE, fg=DIM, font=self._font("ui", 10, "bold")
                )
                self._net_unit.pack(side="left", anchor="s", padx=(4, 0), pady=(0, 5))
                extras = (row, self._net_unit)
                self._stat_extras.extend(extras)
            else:
                val = tk.Label(
                    cell, text="", bg=SURFACE, fg=PRICE, font=self._font("num", 21), anchor="w"
                )
                val.pack(fill="x", padx=12, pady=(0, 6))
            self._stat_cells[key] = cell
            self._stat_caps[key] = cap
            self._stat_vals[key] = val
            # below the whole row, so it never covers the numbers being read
            self._bind_help(
                (cell, cap, val, *extras), lambda k=key: self._stat_help(k), anchor=self._stats
            )

        self._chips = tk.Frame(card, bg=SURFACE)  # warning chips
        # Deadly mod pairings get their own full-width rows rather than a
        # chip: the note ("Impossible unless DPS-check build") is the part
        # worth reading, and it does not fit in a chip.
        self._pairings = tk.Frame(card, bg=SURFACE)
        # Failure risks (Ruinous Ghosts, Protect the Altar under less damage...):
        # one amber row each plus a line saying what they cost. Net is
        # already an expected value; these rows say why it is lower.
        self._risks = tk.Frame(card, bg=SURFACE)
        # the top listing's mods, always visible (no hover needed)
        self._top_mods = tk.Frame(card, bg=MODS_BG, pady=6)
        self._countdown = tk.Canvas(card, height=4, bg=COUNTDOWN_BG, highlightthickness=0)
        self._bind_help((self._countdown,), self._countdown_help)

        self._card_blocks = (
            (self._jackpot_banner, {"fill": "x"}),
            (self._banner, {"fill": "x"}),
            (self._title_row, {"fill": "x", "padx": 12, "pady": (10, 8)}),
            (self._subtitle, {"fill": "x", "padx": 12, "pady": (0, 6)}),
            (self._stash_row, {"fill": "x", "padx": 12, "pady": (0, 8)}),
            (self._setup_panel, {"fill": "x", "padx": 12, "pady": (0, 10)}),
            (self._stats, {"fill": "x"}),
            (self._chips, {"fill": "x", "padx": 12, "pady": (8, 0)}),
            (self._pairings, {"fill": "x", "padx": 12, "pady": (6, 0)}),
            (self._risks, {"fill": "x", "padx": 12, "pady": (6, 0)}),
            (self._top_mods, {"fill": "x", "padx": 12, "pady": (8, 0)}),
            (self._countdown, {"fill": "x", "padx": 12, "pady": (10, 12)}),
        )

        # Reward prices: each searched reward's price, its age and whether
        # it can be trusted, plus fetch progress while pricing runs. Shown
        # whenever no alert is (so a price can be judged BEFORE an alert
        # arrives), hidden while one is - the alert names its own price.
        self._price_panel = tk.Frame(root, bg=MODS_BG, pady=4)
        # the frame persists, so it is bound ONCE; the rows are rebuilt and
        # bound per render (see _render_price_panel)
        self._bind_help(
            (self._price_panel,),
            HELP["price_panel"],
            anchor=self._price_panel,
            member_of=self._price_panel,
        )

        self._runners = tk.Frame(root, bg=BG)  # one clickable row per runner-up
        self._runners.pack(fill="x", padx=12, pady=(6, 0))

        # Status line is packed BEFORE the feed so it wins the bottom slot:
        # pack gives space in call order, and the expanding feed would
        # otherwise squeeze travel results off-screen in a small window.
        self._status_line = tk.Label(
            root, text="", bg=BG, fg=DIM, font=self._font("mono", 9), anchor="w"
        )
        self._status_line.pack(side="bottom", fill="x", padx=12, pady=(2, 6))

        # live feed: every incoming listing, alerting or not; non-alerting
        # rows render diminished. Newest first. Hover a row for its mods.
        self._feed_entries: deque = deque(maxlen=max(config.alerts.feed_rows, 1))
        feed_box = tk.Frame(root, bg=BG)
        # expand: the feed absorbs the window's spare vertical space instead
        # of leaving a gap between the alert area and the status line
        feed_box.pack(side="bottom", fill="both", expand=True, padx=12, pady=(12, 0))
        self._threshold_note = tk.Label(
            feed_box, text="", bg=BG, fg=DIM, font=self._font("ui", 8, "bold"), anchor="w"
        )
        self._threshold_note.pack(fill="x", pady=(0, 4))
        self._update_threshold_note()
        self._bind_help(
            (self._threshold_note,),
            lambda: (
                "Alert bar",
                f"A listing alerts when its EV is at least {self._current_min_net:g}d "
                f"AND its SCORE is at least {self._current_threshold:g}. "
                "Change them in ⚙ Settings → Alerts.",
            ),
        )
        feed_header = tk.Label(
            feed_box,
            # score = EV per 100 difficulty: the same unit as the threshold
            # noted directly above, and the alert ranking key
            text=f"{'PRICE':<8}{'EV':<9}{'SCORE':<9}{'DIFF':<12}{'AGE':<10}REWARD",
            bg=BG,
            fg=DIM,
            font=self._font("mono", 8, "bold"),
            anchor="w",
            padx=6,
        )
        feed_header.pack(fill="x")
        self._bind_help((feed_header,), HELP["feed"])
        tk.Frame(feed_box, bg=HAIR, height=1).pack(fill="x", pady=(3, 0))

        # The history is longer than the window, so the rows live on a
        # scrollable canvas while the note and column header above stay
        # pinned in place.
        scroll_area = tk.Frame(feed_box, bg=BG)
        scroll_area.pack(fill="both", expand=True)
        self._feed_canvas = tk.Canvas(
            scroll_area, bg=BG, highlightthickness=0, height=FEED_MIN_HEIGHT
        )
        self._feed_canvas.pack(fill="both", expand=True)
        # Overlay scrollbar: `place`d ON TOP of the canvas rather than packed
        # beside it, so appearing and vanishing never reflows the rows. Flat
        # dark styling instead of the native chrome, and it only shows while
        # scrolling (see _flash_scrollbar).
        self._feed_bar = tk.Scrollbar(
            scroll_area,
            orient="vertical",
            command=self._feed_canvas.yview,
            width=8,
            borderwidth=0,
            highlightthickness=0,
            relief="flat",
            troughcolor=BG,
            bg="#46525f",
            activebackground="#5d6b7a",
            elementborderwidth=0,
        )
        self._bar_hide_id: str | None = None
        self._feed_canvas.configure(yscrollcommand=self._feed_bar.set)
        # keep it alive while the pointer is on it, so it can be dragged
        self._feed_bar.bind("<Enter>", lambda e: self._cancel_bar_hide())
        self._feed_bar.bind("<Leave>", lambda e: self._flash_scrollbar())
        self._feed = tk.Frame(self._feed_canvas, bg=BG)
        feed_window = self._feed_canvas.create_window((0, 0), window=self._feed, anchor="nw")
        # keep the scrollable region in step with the rows, and the rows as
        # wide as the canvas so a full-width row stays clickable
        self._feed.bind(
            "<Configure>",
            lambda e: self._feed_canvas.configure(scrollregion=self._feed_canvas.bbox("all")),
        )
        self._feed_canvas.bind(
            "<Configure>", lambda e: self._feed_canvas.itemconfigure(feed_window, width=e.width)
        )
        self._feed_canvas.bind("<MouseWheel>", self._feed_wheel)
        self._feed.bind("<MouseWheel>", self._feed_wheel)

        # fixed pool of feed row labels updated in place: destroying and
        # recreating a dozen Labels per listing (widget + font layout) is
        # where render-time outliers came from. Rows are packed on first
        # use and never unpacked (the deque only grows to maxlen).
        self._feed_rows: list[tk.Label] = []
        # one per row: the in-game box's number in its colour, placed over
        # the row's AGE column while the shop marker numbers its boxes - mid
        # row, so it is never cut off by the window edge as a tag after the
        # reward name was
        self._feed_badges: list[tk.Label] = []
        self._feed_mapped = 0
        for i in range(self._feed_entries.maxlen or 1):
            row = tk.Label(
                self._feed,
                text="",
                bg=BG,
                fg=FAINT,
                font=self._font("mono", 9),
                anchor="w",
                padx=6,
                pady=2,
                cursor="hand2",
            )
            badge = tk.Label(
                row, text="", fg=BG, font=self._font("ui", 8, "bold"), padx=5, cursor="hand2"
            )
            for widget in (row, badge):
                widget.bind("<Button-1>", lambda e, idx=i: self._feed_click(idx))
                # rows sit above the canvas, so they need the wheel binding too
                widget.bind("<MouseWheel>", self._feed_wheel)
                self._bind_tooltip(widget, lambda idx=i: self._feed_mods(idx))
            self._feed_rows.append(row)
            self._feed_badges.append(badge)

        # the top alert is clickable too - click any listing to travel to it.
        # Every headline number is part of the same target.
        clickable = (
            self._key_label,
            *self._stat_vals.values(),
            *self._stat_caps.values(),
            *self._stat_cells.values(),
            *self._stat_extras,
            *self._stash_widgets,
        )
        self._top_widgets = clickable
        for widget in clickable:
            widget.bind("<Button-1>", lambda e: self._click_top())
            widget.configure(cursor="hand2")
        # No hover tooltip on the headline: the top alert already renders its
        # full mod list inline in the dark panel below, so the popup only
        # repeated it - directly on top of the numbers being read.

        self._build_help_win()

        # Warm the (silent) audio cache off-thread so the first alert never
        # pays for reading and rescaling the WAV.
        threading.Thread(
            target=self._warm_alert_wavs, name="alert-sound-warmup", daemon=True
        ).start()

        # Warm-up: realize the banner once so its first real appearance does
        # not pay font-load/relayout cost. (No startup sound: alert audio
        # plays on a background thread, so no priming is needed.)
        self._banner.config(text="⚠ CURRENCY MISMATCH")
        self._banner.pack(fill="x")
        root.update_idletasks()
        self._banner.pack_forget()
        self._render_alerts()  # lay the card out in its idle / setup state

        # event-driven drain: the asyncio thread fires <<BusWake>> after each
        # put; the DRAIN_MS poll below only covers a lost/failed wake
        root.bind("<<BusWake>>", lambda e: self._drain_once())
        self._wake_flag = threading.Event()
        threading.Thread(target=self._wake_loop, name="tk-waker", daemon=True).start()
        bus.set_waker(self._wake_flag.set)
        root.after(DRAIN_MS, self._drain)
        root.after(TICK_MS, self._tick)
        root.after(30_000, self._refresh_feed_ages)

    # ------------------------------------------------------------------ bus

    def _wake_loop(self) -> None:
        """Turns bus puts into <<BusWake>> events, on its own thread.

        The asyncio thread only sets `_wake_flag` and never touches Tcl. A
        Tcl call from a non-main thread is marshalled to the Tk thread and
        BLOCKS until the Tk thread runs it - i.e. until the render in
        progress finishes. Called straight from bus.put, that stalled the
        detection path behind every overlay render, and each put then
        rendered on its own instead of batching: a burst of 10 listings/s
        backed decisions up by seconds. Here the blocking lands on this
        thread, and every put made while it waits folds into one wake, so a
        burst costs one drain per render rather than one per listing.
        When the window is tearing down, the fallback poll covers the rest.
        """
        while True:
            self._wake_flag.wait()
            self._wake_flag.clear()  # before the wake: a put during it re-arms
            try:
                self._root.event_generate("<<BusWake>>", when="tail")
            except (tk.TclError, RuntimeError):
                time.sleep(DRAIN_MS / 1000)  # tearing down / not in mainloop yet

    def _drain(self) -> None:
        self._drain_once()
        self._root.after(DRAIN_MS, self._drain)

    def _drain_once(self) -> None:
        """Apply every queued event, then render each dirty region ONCE - a
        burst of events costs one alerts render + one feed render, not one
        per event."""
        alerts_dirty = False
        feed_dirty = False
        new_alert = False
        new_views: list[AlertView] = []
        for ev in self._bus.drain():
            if isinstance(ev, AlertsChanged):
                self._alerts = ev.alerts
                alerts_dirty = True
                self._shop_alerts(ev)
                if ev.new_alert:
                    new_alert = True
                    # ev.new_view carries the arriving alert even when it
                    # ranks below the display cut
                    if ev.new_view is not None:
                        new_views.append(ev.new_view)
            elif isinstance(ev, TabsChanged):
                n = len(ev.tabs)
                # a tab whose 30s heartbeat is >75s old is silently dead
                stale_tabs = [t for t in ev.tabs if t.get("hello_age_s", 0) > 75]
                stale = len(stale_tabs)
                self._open_rewards = {t["search_reward"] for t in ev.tabs if t.get("search_reward")}
                # A tab running an older userscript silently drops whatever
                # the new version added - the fields just arrive missing,
                # which looks like a broken feature rather than a stale
                # script. Name it here; it is otherwise only visible by
                # grepping userscript_version out of the logs.
                # A missing version means a script older than the one that
                # started reporting it, so it is stale too - not unknown.
                old_tabs = [t for t in ev.tabs if t.get("version") != EXPECTED_USERSCRIPT_VERSION]
                old = sorted({t.get("version") or "pre-0.7.2" for t in old_tabs})
                # name the tabs, not just count them: "2 stale" left the user
                # hunting through every tab for the ones to reload
                text = f"{n} tab{'' if n == 1 else 's'}"
                if stale:
                    text += f" · stale: {_tab_names(stale_tabs, n)}"
                # the trade site stopped a tab's live search (retry limit /
                # rate-limited): it checks in fine but will push nothing
                dead_tabs = [t for t in ev.tabs if t.get("live_error")]
                if dead_tabs:
                    text += f" · stopped: {_tab_names(dead_tabs, n)}"
                self._show_dead(ev.tabs)
                # a tab whose listings have crept from ~1.5s late to 4-6s
                # late over hours (see sniper.tablag): a reload fixes it
                slow = _reload_notes(ev.tabs)
                self._show_reload(slow)
                if old:
                    # clicking the pill reinstalls; Tampermonkey also picks
                    # the new version up by itself via @updateURL
                    text += f" · update script: {_tab_names(old_tabs, n)}"
                    event("userscript_outdated", running=old, expected=EXPECTED_USERSCRIPT_VERSION)
                self._tabs_label.config(
                    text=text,
                    fg=BAD if old or dead_tabs else WARN if stale or slow else GOOD if n else BAD,
                )
                self._tabs_need_install = bool(old) or n == 0
                self._tabs_label.set_cursor("hand2" if self._tabs_need_install else "")
                if (n == 0) != (self._tab_count == 0):
                    alerts_dirty = True  # idle card switches to/from the setup guide
                self._tab_count = n
                # a generic tab has no reward BY DESIGN, so it must not be
                # counted as one whose reward could not be identified
                generic = sum(1 for t in ev.tabs if t.get("search_kind") == "any")
                unknown = sum(
                    1
                    for t in ev.tabs
                    if not t.get("search_reward")
                    and t.get("search_kind") != "any"
                    and not t.get("live_error")  # not loading: stopped, and bannered
                )
                extra = []
                if generic:
                    plural = "es" if generic > 1 else ""
                    extra.append(f"⚡ {generic} other live search{plural} (not Valdo maps)")
                if unknown and n:  # tabs whose reward is not yet known
                    tabs = "1 tab" if unknown == 1 else f"{unknown} tabs"
                    whose = "its" if unknown == 1 else "their"
                    extra.append(f"{tabs} still loading {whose} search…")
                self._watch_extra = extra
                self._refresh_price_panel()
            elif isinstance(ev, PriceStatus):
                self._ninja_status = ev.status
                if ev.league:
                    self._league = ev.league
                self._render_price_pill()
            elif isinstance(ev, UpdateStatus):
                self._set_update(ev)
            elif isinstance(ev, PricingHealth):
                self._pricing_health = ev
                self._render_price_pill()
            elif isinstance(ev, ClickOutcome):
                if ev.ok:
                    text = "Travel sent" + (f" ({ev.reason})" if ev.reason else "")
                    self._hide_fail()
                    self._shop_travel_ok(ev.listing_id)
                else:
                    reason = FAIL_TEXT.get(ev.reason, ev.reason.replace("_", " "))
                    text = f"TRAVEL FAILED: {reason}"
                    self._show_fail(text)
                    if ev.reason in GONE_REASONS:
                        self._shop_gone.add(ev.listing_id)
                        self._listing_gone(ev.listing_id)
                        self._shop_listing_gone(ev.listing_id, ev.reason)
                    # a failed travel (item sold, row gone...) must not keep
                    # the ➜ pin up as if the teleport were in progress
                    if (
                        self._pinned_top is not None
                        and self._pinned_top.listing_id == ev.listing_id
                    ):
                        self._pin_token += 1  # cancel the pending unpin timer
                        self._pinned_top = None
                        alerts_dirty = True
                self._status_line.config(text=text, fg=GOOD if ev.ok else BAD)
            elif isinstance(ev, HotkeyPressed):
                self._hide_fail()  # a new press: the old failure is news no more
                if self._raise_on_hotkey and (ev.has_alert or not self._minimized()):
                    self._raise_overlay()
                self._popup_expand("hotkey")
            elif isinstance(ev, PopupKeyPressed):
                self._popup_dismiss("key")
            elif isinstance(ev, AutoSwitched):
                self._auto_switched(ev)
            elif isinstance(ev, AutoAction):
                if ev.text:
                    fg = (
                        GOOD
                        if ev.kind in ("scheduled", "travel", "buying", "armed", "buy")
                        else WARN
                        if ev.kind == "skip"
                        else BAD
                    )
                    self._status_line.config(text=ev.text, fg=fg)
            elif isinstance(ev, GameStatus):
                self._game_label.config(
                    text="PoE running" if ev.running else "PoE not running",
                    fg=GOOD if ev.running else BAD,
                )
            elif isinstance(ev, Traveled):
                # keep the traveled listing in the top slot (mods visible
                # inline) so it's readable during the loading screen
                self._pin_top(ev.view)
                alerts_dirty = True
                self._shop_traveled(ev.view)
                self._popup_expand("travel")
            elif isinstance(ev, AreaEntered):
                self._shop_area(ev.area)
            elif isinstance(ev, ClientLogStatus):
                self._client_log = ev.path
                self._show_shop_status()
            elif isinstance(ev, ListingSeen):
                self._feed_entries.appendleft(ev.entry)
                feed_dirty = True
            elif isinstance(ev, RewardPrices):
                self._reward_prices = ev.entries
                self._reward_prices_at = time.monotonic()
                self._refresh_price_editor()
                self._refresh_reward_value()
                self._refresh_price_panel()
            elif isinstance(ev, WarmupStatus):
                warmup = (ev.calculating, ev.priced, ev.total, ev.rewards)
                if warmup != self._warmup:
                    self._warmup = warmup
                    alerts_dirty = True  # headline + progress panel both move
        if alerts_dirty:
            self._render_alerts()
        if feed_dirty:
            self._render_feed()
        # log AFTER the render it measures, BEFORE the sound call so audio
        # quirks never pollute the render latency figure
        for view in new_views:
            event(
                "alert_shown",
                listing_id=view.listing_id,
                frame_to_ui_ms=round((time.monotonic() - view.created_monotonic) * 1000, 1),
            )
        for view in new_views:
            if view.jackpot:
                event(
                    "jackpot_alert",
                    listing_id=view.listing_id,
                    key=view.key,
                    tier="mega"
                    if view.mega_jackpot
                    else "super"
                    if view.super_jackpot
                    else "jackpot",
                )
        # one sound per batch, played once (SND_ASYNC bursts cancel anyway);
        # if a batch mixes kinds, the biggest news wins (alert_sound)
        if new_alert:
            kind = alert_sound(new_views, self._config.alerts.jackpot_alarm)
            now = time.monotonic()
            if kind in SOUND_PLAYS:
                self._jp_sound_until = now + self._jackpot_sound_s(kind)
                self._jp_sound_ids = {
                    v.listing_id for v in new_views if v.jackpot or v.super_jackpot
                }
                self._play_sound(kind)
            elif now >= self._jp_sound_until:
                # a jackpot's alarm still playing is not cut off by a
                # routine alert arriving a second later
                self._play_sound(kind)
            # after the sound: the pop-up's layout pass must not delay it
            self._popup_on_alert()

    # ----------------------------------------------------------------- fonts

    def _font(
        self, family: str, size: int, weight: str = "normal", underline: bool = False
    ) -> tkfont.Font:
        """Shared mutable Font per (family, base size, weight, underline);
        every widget - static, per-render, or tooltip - goes through here so
        _zoom can rescale the whole overlay at once."""
        family = self._families.get(family, family)  # a role -> installed family
        key = (family, size, weight, underline)
        if key not in self._fonts:
            self._fonts[key] = tkfont.Font(
                family=family, size=self._scaled(size), weight=weight, underline=underline
            )
        return self._fonts[key]

    def _scaled(self, size: int) -> int:
        return max(6, round(size * self._font_scale))

    def _zoom(self, step: int) -> None:
        """Ctrl+ / Ctrl- / Ctrl+0: grow, shrink, or reset every font."""
        scale = 1.0 if step == 0 else round(self._font_scale + 0.1 * step, 2)
        scale = min(1.8, max(0.7, scale))
        if scale == self._font_scale:
            return
        self._font_scale = scale
        for key, f in self._fonts.items():
            f.configure(size=self._scaled(key[1]))  # key[1] is the base size
        self._render_feed()  # the box badges sit at a measured column

    # ------------------------------------------------------------- rendering

    def _live_age(self, entry) -> float | None:
        if entry.age_s is None:
            return None
        return entry.age_s + (time.monotonic() - self._reward_prices_at)

    def _reward_value_text(self, view: AlertView) -> str:
        """The line under a Valdo alert's name: the map's layout, what its
        reward is worth, when that price was last checked, and its source
        when it is not trade."""
        if view.generic:
            return ""
        layout = f"Map: {view.map_area}" if view.map_area else ""
        if not view.reference_amount:
            return layout
        bits = [layout] if layout else []
        bits.append(f"Reward worth {_money(view.reference_amount, view.reference_currency)}")
        # a trade price is the normal case and goes unnamed; any other source
        # (last session, poe.ninja, a pinned price) is worth calling out
        source = SOURCE_WORDS.get(view.reference_source)
        if source:
            bits.append(source)
        entry = next((e for e in self._reward_prices if e.reward == view.key), None)
        ago = _ago(self._live_age(entry)) if entry is not None else ""
        if ago:
            bits.append(f"price checked {ago}")
        return "  ·  ".join(bits)

    def _refresh_reward_value(self) -> None:
        """Keep the reward-value line's age current without a full re-render."""
        top = self._top_view()
        if top is not None and not top.generic:
            self._subtitle.config(text=self._reward_value_text(top))

    def _top_view(self) -> AlertView | None:
        if self._pinned_top is not None:
            return self._pinned_top
        return self._alerts[0] if self._alerts else None

    def _price_editor_text(self, entry) -> str:
        """Label for one row of the settings panel's price editor: the reward
        and what the app would price it at with no override, so a correction
        is always typed next to the number it replaces (and so clearing one
        shows what it returns to)."""
        name = _display_name(entry.reward)
        if entry.auto_amount is None:
            return f"{name} · auto none yet"
        return f"{name} · auto {entry.auto_amount:g} {entry.auto_currency}"

    def _refresh_price_editor(self) -> None:
        """Keep the open panel's 'auto:' notes current as prices refresh.

        Only the notes - never the entry widgets, which the user may be
        typing in. A background re-price must not move the cursor or
        overwrite a half-typed correction.
        """
        if not self._price_labels:
            return
        for entry in self._reward_prices:
            label = self._price_labels.get(entry.reward)
            if label is not None and label.winfo_exists():
                label.config(text=self._price_editor_text(entry))

    def _update_threshold_note(self) -> None:
        """Stated in the Score column's units so the cutoff can be read
        straight off the feed."""
        net = f"EV ≥ {self._current_min_net:g}  ·  " if self._current_min_net > 0 else ""
        self._threshold_note.config(
            text=f"RECENT LISTINGS  ·  ALERTING AT {net}SCORE ≥ {self._current_threshold:g}"
        )

    def _render_price_pill(self) -> None:
        """The header's pricing pill reports the WORST current problem, so a
        rate-limited or half-priced session is never mistaken for a healthy
        one.

        It names the source of REWARD prices only. poe.ninja is still
        fetched for currency rates and the league, but it stopped being the
        reward price source, so saying "poe.ninja" here would misreport
        where the profit numbers come from.
        """
        health = self._pricing_health
        if health is not None and health.backoff_s > 0:
            self._price_label.config(text=f"RATE LIMITED {health.backoff_s:.0f}s", fg=BAD)
            return
        if health is not None and health.unpriced:
            self._price_label.config(text=f"Est. prices {health.unpriced}/{health.total}", fg=WARN)
            return
        if self._config.trade_pricing.enabled:
            # healthy: prices always come from trade, nothing worth saying
            self._price_label.config(text="Prices", fg=GOOD)
            return
        status = self._ninja_status  # trade pricing off: ninja IS the source
        color = {"live": GOOD, "stale": WARN, "manual": DIM}.get(status, DIM)
        self._price_label.config(text=f"Prices: {status}", fg=color)

    def _pricing_is_busy(self) -> bool:
        """Warming up, or re-pricing a reward right now (a scheduled refresh,
        or a search the user just opened)."""
        if not self._warmup:
            return False
        return bool(self._warmup[0]) or any(row[1] == "working" for row in self._warmup[3])

    def _price_rows(self) -> list[tuple[str, str, str, str, str, str | None]]:
        """(reward key, reward name, price, note, level, fetch state) for
        every searched reward: the latest RewardPrices merged with the
        warm-up's fetch states, plus any reward whose tab just opened and
        has no price push yet (it shows as "pricing…" straight away)."""
        states = {row[0]: row[1] for row in (self._warmup[3] if self._warmup else ())}
        prices = {e.reward: e for e in self._reward_prices}
        refresh_s = self._config.trade_pricing.refresh_minutes * 60
        rows = []
        for reward in sorted(set(prices) | set(states) | self._open_rewards, key=_display_name):
            entry = prices.get(reward)
            age = self._live_age(entry) if entry is not None else None
            state = states.get(reward)
            price, note, level = _price_status(entry, state, age, refresh_s)
            rows.append((reward, _display_name(reward), price, note, level, state))
        return rows

    def _render_price_panel(self) -> None:
        """The idle card's Watching panel: one row per searched reward with
        its price, how fresh it is and how far to trust it, then any tab
        that is not a Valdo reward search.

        Each row reads left to right as a sentence: a trust dot, the reward,
        a note (age or why to double-check), the price, and ↻ to re-check it
        now. The ages tick on (see _refresh_feed_ages); a reward being
        re-fetched keeps its old figure, marked ↻, because that is exactly
        when you are looking at a stale number."""
        rows = self._price_rows()
        if not rows and not self._watch_extra:
            self._price_panel.pack_forget()
            return
        self._clear_frame(self._price_panel)
        panel = self._price_panel
        minutes = self._config.trade_pricing.refresh_minutes
        head = tk.Frame(panel, bg=MODS_BG)
        head.pack(fill="x", padx=10, pady=(2, 4))
        tk.Label(
            head,
            text="WATCHING",
            bg=MODS_BG,
            fg=DIM,
            font=self._font("ui", 8, "bold"),
        ).pack(side="left")
        if self._config.trade_pricing.enabled:
            tk.Label(
                head,
                text=f"prices re-checked every {minutes:g} min",
                bg=MODS_BG,
                fg=FAINT,
                font=self._font("ui", 8),
            ).pack(side="right")
        table = tk.Frame(panel, bg=MODS_BG)
        table.pack(fill="x", padx=10)
        table.columnconfigure(1, weight=1)
        colour = {"good": GOOD, "warn": WARN, "bad": BAD, "dim": FAINT}
        can_recheck = self._on_price_recheck is not None and self._config.trade_pricing.enabled
        for r, (reward, name, price, note, level, state) in enumerate(rows):
            tk.Label(table, text="●", bg=MODS_BG, fg=colour[level], font=self._font("ui", 7)).grid(
                row=r, column=0, sticky="w", padx=(0, 8)
            )
            tk.Label(
                table,
                text=name,
                bg=MODS_BG,
                fg=FAINT if level == "dim" else FG,
                font=self._font("ui", 10),
                anchor="w",
            ).grid(row=r, column=1, sticky="w", pady=2)
            tk.Label(
                table,
                text=note,
                bg=MODS_BG,
                fg=colour[level] if level in ("warn", "bad") else FAINT,
                font=self._font("ui", 9),
                anchor="e",
            ).grid(row=r, column=2, sticky="e", padx=(8, 0))
            tk.Label(
                table,
                text=price,
                bg=MODS_BG,
                fg={"good": FG}.get(level, colour[level]),
                font=self._font("mono", 10, "bold"),
                anchor="e",
                width=8,
            ).grid(row=r, column=3, sticky="e", padx=(10, 0))
            if can_recheck:
                self._recheck_button(table, reward, busy=state in ("working", "queued")).grid(
                    row=r, column=4, sticky="e", padx=(6, 0)
                )
        for note in self._watch_extra:
            tk.Label(
                panel,
                text=note,
                bg=MODS_BG,
                fg=FAINT,
                font=self._font("ui", 9),
                anchor="w",
            ).pack(fill="x", padx=10, pady=(4 if note is self._watch_extra[0] else 0, 0))
        self._bind_help(
            panel.winfo_children(),
            HELP["price_panel"],
            anchor=panel,  # below the table, not over its rows
            descendants=True,
            member_of=panel,
        )
        panel.pack(fill="x", padx=12, pady=(6, 0), before=self._runners)

    def _recheck_button(self, parent: tk.Widget, reward: str, busy: bool) -> tk.Label:
        """A row's ↻: re-price this reward now. One click asks for one
        fetch; while that fetch is queued or running the row already says
        so, and the ↻ is blank and ignores clicks (the app ignores repeats
        too). Quiet until hovered, so a column of them does not shout."""
        btn = tk.Label(
            parent,
            text="" if busy else self._glyph["refresh"],
            bg=MODS_BG,
            fg=FAINT,
            font=self._font("icon", 9),
            width=3,
            cursor="arrow" if busy else "hand2",
        )
        if busy:
            return btn

        def click(_event=None) -> None:
            btn.config(text="", cursor="arrow")
            for seq in ("<Button-1>", "<Enter>", "<Leave>"):
                btn.unbind(seq)
            event("price_recheck_clicked", reward=reward)
            self._on_price_recheck(reward)

        btn.bind("<Button-1>", click)
        btn.bind("<Enter>", lambda e: btn.config(fg=GOOD, bg=BOX), add="+")
        btn.bind("<Leave>", lambda e: btn.config(fg=FAINT, bg=MODS_BG), add="+")
        return btn

    def _refresh_price_panel(self) -> None:
        """Re-render the panel if it is the one on screen (idle card)."""
        if not self._alerts and self._pinned_top is None and self._tab_count:
            self._render_price_panel()

    def _idle_text(self) -> str:
        """Headline when nothing is alerting. During the startup warm-up it
        says so, because listings really are being withheld until their
        reward has a trustworthy price."""
        if self._warmup is not None:
            calculating, ready, total = self._warmup[:3]
            if calculating and total:
                return f"Calculating prices…  ({ready}/{total})"
            # A re-price in flight deliberately does NOT rewrite this line:
            # the pricing panel below already names the reward and marks it
            # with ↻, and the headline should keep saying what it means for
            # sniping - that there is nothing to travel to.
        return "No active alert"

    def _render_mods(self, parent: tk.Frame, mods, bg: str, wrap: int, font=None) -> None:
        """One row per mod: a severity square, the text, and its scoring
        modifier pinned right so the modifiers line up as a scannable column
        instead of trailing off after ragged mod text. Caller clears
        `parent` first. `font(role, size, weight)` defaults to the app's own
        fonts (the in-game mods panel passes game-scaled ones)."""
        font = font or self._font
        for text, note, level in mods:
            fg = BAD if level == "red" else WARN if level == "yellow" else DIM
            weight = "bold" if level != "none" else "normal"
            row = tk.Frame(parent, bg=bg)
            row.pack(fill="x", padx=10, pady=1)
            tk.Frame(row, bg=fg if level != "none" else DOT_NONE, width=6, height=6).pack(
                side="left", anchor="n", pady=(7, 0), padx=(0, 8)
            )
            if note:
                # packed before the text so it reserves the right-hand column;
                # top-aligned so a multi-line combo mod's modifier reads as
                # belonging to the block, not floating in its middle
                tk.Label(
                    row,
                    text=note,
                    bg=bg,
                    fg=fg,
                    font=font("mono", 9, weight),
                    anchor="ne",
                ).pack(side="right", padx=(10, 0), anchor="n")
            tk.Label(
                row,
                text=text,
                bg=bg,
                fg=fg,
                font=font("ui", 9, weight),
                anchor="w",
                justify="left",
                wraplength=wrap,
            ).pack(side="left", fill="x", expand=True)

    def _clear_frame(self, frame: tk.Frame) -> None:
        self._hide_tooltip()  # a hovered row may be getting destroyed
        for child in frame.winfo_children():
            child.destroy()

    def _click_top(self) -> None:
        if self._on_travel is None:
            return
        if self._pinned_top is None and self._alerts:
            self._on_travel(self._alerts[0].listing_id)
        elif self._pinned_top is not None:
            # already traveled: the app re-travels it (refresh + one click),
            # or no-ops if the last travel was under 2s ago
            self._on_travel(self._pinned_top.listing_id)

    def _pin_top(self, view: AlertView) -> None:
        """Sets pin state only; the caller (drain) renders once per batch."""
        self._pinned_top = view
        self._pinned_at = time.monotonic()
        self._pinned_until = self._pinned_at + self._config.alerts.traveled_display_seconds
        self._pin_token += 1
        token = self._pin_token

        def unpin() -> None:
            if token == self._pin_token:
                self._pinned_top = None
                self._render_alerts()

        def offer_again() -> None:
            # TRAVELING... -> TELEPORT AGAIN once a press is no double-tap
            if token == self._pin_token and self._pinned_top is not None:
                self._render_alerts()

        self._root.after(int(self._config.alerts.traveled_display_seconds * 1000), unpin)
        self._root.after(int(RETRAVEL_GAP_S * 1000) + 50, offer_again)

    def _retravel_ready(self) -> bool:
        """The pinned listing may be traveled to again: past the double-tap
        window since its travel (the app applies the same RETRAVEL_GAP_S)."""
        return self._pinned_top is not None and time.monotonic() - self._pinned_at >= RETRAVEL_GAP_S

    def _paint_cell(self, key: str, bg: str, cap_fg: str = DIM) -> None:
        self._stat_cells[key].config(bg=bg)
        self._stat_caps[key].config(bg=bg, fg=cap_fg)
        self._stat_vals[key].config(bg=bg)

    def _set_stats(self, top: AlertView) -> None:
        """Fill the four headline numbers, each coloured by what it means:
        net by sign, yield against the alert threshold, difficulty against
        the reference difficulty of 100. A jackpot paints net and yield in
        its own colour - they are the two numbers that made it one."""
        ratio = net_yield(top.net_div, top.difficulty)
        if top.generic:
            # Price is the only one of the four that means anything here:
            # there is no reference to profit against and no map mods to
            # score. Blanking beats showing three dashes that look like a
            # failed lookup rather than a column that does not apply.
            self._paint_cell(TINTED_STAT, SURFACE)
            self._stat_caps["price"].config(text=f"PRICE · {top.currency.upper()}", fg=DIM)
            self._stat_vals["price"].config(text=f"{top.amount:g}", fg=PRICE)
            for col in ("profit", "ratio", "difficulty"):
                self._stat_caps[col].config(text="")
                self._stat_vals[col].config(text="")
            self._net_unit.config(text="")
            return
        for key, caption in STAT_COLUMNS[1:]:
            self._stat_caps[key].config(text=caption)
        # the fail chance sits right on the EV it is already priced into, so
        # a lower-than-expected EV explains itself (hover: the arithmetic)
        self._stat_caps["profit"].config(**_ev_caption(top.fail_chance))
        jp = _tier(top)
        self._paint_cell(
            TINTED_STAT,
            jp.yield_bg if jp else YIELD_BG,
            cap_fg=jp.cap if jp else YIELD_CAP,
        )
        self._stat_caps["price"].config(
            text=f"PRICE · {top.currency.upper()}",
            # a mismatched currency is already bannered; flag it here too so
            # the number is never read in the wrong unit
            fg=BAD if top.mismatch else DIM,
        )
        self._stat_vals["price"].config(text=f"{top.amount:g}", fg=BAD if top.mismatch else PRICE)
        self._stat_vals["profit"].config(
            text=f"{top.net_div:+.0f}",
            fg=jp.soft if jp else GOOD if top.net_div > 0 else BAD,
        )
        self._net_unit.config(text="div")
        if ratio is None:
            ratio_text = "?"
        else:  # a decimal matters at 3.8, not at 128
            ratio_text = f"{ratio:+.0f}" if abs(ratio) >= 100 else f"{ratio:+.1f}"
        clears = ratio is not None and ratio >= self._current_threshold
        self._stat_vals["ratio"].config(
            text=ratio_text, fg=jp.soft if jp else YIELD_FG if clears else WARN
        )
        self._stat_vals["difficulty"].config(
            # whole numbers only: the fractional part is noise at this size
            # (the feed's Difficulty column keeps the exact score)
            text=f"{top.difficulty:.0f}",
            fg=BAD if top.difficulty > DIFF_BAD else WARN if top.difficulty > DIFF_WARN else FG,
        )

    def _show_alert_body(
        self,
        chips: bool,
        mods: bool,
        countdown: bool,
        subtitle: bool = False,
        *,
        stash: bool = False,
        jackpot: bool = False,
        mismatch: bool = False,
        setup: bool = False,
        stats: bool = True,
    ) -> None:
        """Pack the card's visible blocks, in _card_blocks order.

        Everything is unpacked and the visible set repacked, rather than
        toggled one by one: emptying a frame is not enough (Tk keeps a
        container's requested height after its children are destroyed), and
        a plain re-pack would append a block to the END of the card.
        """
        show = {
            self._jackpot_banner: jackpot,
            self._banner: mismatch,
            self._title_row: True,
            self._subtitle: subtitle,
            self._stash_row: stash,
            self._setup_panel: setup,
            self._stats: stats,
            self._chips: chips,
            self._pairings: bool(self._pairings.winfo_children()),
            self._risks: bool(self._risks.winfo_children()),
            self._top_mods: mods,
            self._countdown: countdown,
        }
        for widget, _ in self._card_blocks:
            widget.pack_forget()
        for widget, opts in self._card_blocks:
            if show[widget]:
                widget.pack(**opts)

    def _set_stash(self, stash: tuple[str, int, int] | None, listing_id: str = "") -> None:
        """Draw the item's cell in the seller's tab (see _stash_spot). While
        the shop marker draws several boxes, the cell takes this listing's
        box colour, the seller's other marked cells in the same tab show as
        outlines in theirs, and the words lead with "Box N"."""
        canvas = self._stash_grid
        canvas.delete("all")
        if stash is None:
            return
        name, x, y = stash
        side, where = _stash_spot(x, y)
        px = STASH_GRID_PX
        cell = px / side
        canvas.create_rectangle(1, 1, px + 1, px + 1, fill=STASH_BG, outline=HAIR)
        for i in (1, 2):  # thirds, matching the words beside it
            at = 1 + round(px * i / 3)
            canvas.create_line(at, 1, at, px + 1, fill=HAIR)
            canvas.create_line(1, at, px + 1, at, fill=HAIR)
        # the marked cell, never smaller than a readable dot on a quad tab
        size = max(cell, 6)
        box = self._shop_boxes.get(listing_id)
        for spot in self._shop_box_spots:
            if spot.listing_id == listing_id or spot.tab != name:
                continue
            ox, oy = 1 + (spot.x + 0.5) * cell, 1 + (spot.y + 0.5) * cell
            canvas.create_rectangle(
                ox - size / 2,
                oy - size / 2,
                ox + size / 2,
                oy + size / 2,
                outline=box_colour(spot),
            )
        cx, cy = 1 + (x + 0.5) * cell, 1 + (y + 0.5) * cell
        canvas.create_rectangle(
            cx - size / 2,
            cy - size / 2,
            cx + size / 2,
            cy + size / 2,
            fill=GOOD if box is None else self._shop_box_colours[listing_id],
            outline="",
        )
        self._stash_where.config(
            text=where if box is None else f"Box {box}  ·  {where}",
            fg=FG if box is None else self._shop_box_colours[listing_id],
        )
        tab = f"tab “{name}”  ·  " if name else ""
        self._stash_detail.config(text=f"{tab}col {x + 1}, row {y + 1}")

    def _set_age(self, lag_ms: float | None) -> None:
        """Show the head start other snipers had. Green means we saw it
        essentially as it was indexed; red means it had been sitting live
        long enough that it is probably already gone."""
        if lag_ms is None:  # DOM capture: no index time
            self._age_label.config(text="", highlightthickness=0, padx=0)
            return
        if lag_ms <= CLOCK_SKEW_MS:
            self._report_clock_skew(lag_ms)
            color, text = BAD, "PC clock off"
        else:
            # clamp the rounding-noise case too: a -400ms artifact is 0
            lag_ms = max(0.0, lag_ms)
            seconds = lag_ms / 1000
            text = f"{lag_ms:.0f}ms" if seconds < 1 else f"{seconds:.1f}s"
            color = BAD if lag_ms > LAG_BAD_MS else WARN if lag_ms > LAG_OK_MS else GOOD
        self._age_label.config(
            text=text,
            fg=color,
            padx=5,
            highlightthickness=1,
            highlightbackground=BADGE_EDGE[color],
            highlightcolor=BADGE_EDGE[color],
        )

    def _report_clock_skew(self, lag_ms: float) -> None:
        """Log the skew once per run: the readings stay wrong until the clock
        is resynced, and without this the only trace is negative lag numbers
        buried in the listing log."""
        if self._skew_logged:
            return
        self._skew_logged = True
        event("clock_skew", behind_s=round(-lag_ms / 1000, 1), note="latency readings unusable")

    def _set_travel_button(
        self,
        has_target: bool,
        pinned: bool,
        jackpot: _Tier | None = None,
        again: bool = False,
        key_too: bool = True,
    ) -> None:
        """Four states: armed (shows the hotkey as a keycap), just traveled
        (TRAVELING..., inert), TELEPORT AGAIN (the pinned listing, once a
        press is no double-tap: the tab refreshes the row and travels once),
        and nothing to travel to. The keycap shows only when the hotkey would
        do the same (`key_too`: with a live alert queued, the hotkey takes
        that instead). Armed on a jackpot it takes the tier's colour like the
        rest of the card."""
        self._travel_enabled = has_target and (not pinned or again)
        self._travel_jackpot = jackpot if self._travel_enabled else None
        self._travel_text.config(
            text=("TELEPORT AGAIN" if again else "TRAVELING…") if pinned else "TELEPORT"
        )
        if self._travel_enabled and (key_too or not pinned):
            self._travel_key.config(text=self._travel_keys())
            self._travel_key.pack(side="left", padx=(0, 10))
        else:
            self._travel_key.pack_forget()
        self._paint_travel(hover=False)

    def _travel_keys(self) -> str:
        """The teleport key(s) as shown on the keycap and in help."""
        return " / ".join(c for c in (self._current_combo, self._second_combo) if c)

    def _paint_travel(self, hover: bool) -> None:
        if not self._travel_enabled:
            bg, fg, key_bg, key_fg, cursor = BTN_OFF, FAINT, BTN_OFF, FAINT, ""
        elif self._travel_jackpot is not None:
            t = self._travel_jackpot
            bg = t.soft if hover else t.accent
            fg, key_bg, key_fg, cursor = t.btn_fg, t.btn_fg, t.soft, "hand2"
        else:
            bg = GOOD_BRIGHT if hover else GOOD
            fg, key_bg, key_fg, cursor = BTN_FG, BTN_FG, GOOD, "hand2"
        self._travel_btn.config(bg=bg, cursor=cursor)
        self._travel_text.config(bg=bg, fg=fg, cursor=cursor)
        self._travel_key.config(bg=key_bg, fg=key_fg, cursor=cursor)

    def _show_fail(self, text: str) -> None:
        """The red TRAVEL FAILED bar, topmost in the window, for a while."""
        self._fail_bar.config(text=f"✖  {text}")
        self._pack_top_bar(self._fail_bar)
        self._fail_token += 1
        token = self._fail_token
        self._root.after(
            int(TRAVEL_FAIL_S * 1000), lambda: token == self._fail_token and self._hide_fail()
        )

    def _hide_fail(self) -> None:
        self._fail_token += 1
        self._fail_bar.pack_forget()

    def _minimized(self) -> bool:
        try:
            return self._root.state() == "iconic"
        except tk.TclError:
            return False

    def _raise_overlay(self) -> None:
        """Bring the overlay forward (restoring it if minimized) without
        taking focus: the game must keep the keyboard."""
        root = self._root
        try:
            hwnd = int(root.wm_frame(), 16)
        except (tk.TclError, ValueError):
            hwnd = 0
        if not raise_without_focus(hwnd, topmost=self._always_on_top):
            # no deiconify here: it activates the window, and Windows answers
            # a background activation with a taskbar flash
            root.lift()
            root.attributes("-topmost", self._always_on_top)
        event("overlay_raised")

    def _set_always_on_top(self, on: bool) -> None:
        """Off: the window (and the Settings window) become ordinary
        windows, and the next click on another one puts them behind it."""
        if on == self._always_on_top:
            return
        self._always_on_top = on
        self._root.attributes("-topmost", on)
        if self._tune_window is not None and self._tune_window.winfo_exists():
            self._tune_window.attributes("-topmost", on)
        event("always_on_top_changed", on=on)

    # ------------------------------------------------------------ alert pop-up

    def _hwnd(self) -> int:
        try:
            return int(self._root.wm_frame(), 16)
        except (tk.TclError, ValueError):
            return 0

    def _normal_size(self) -> tuple[int, int]:
        """The window's size when not minimized. Tk reports that while
        minimized too - except a size set WHILE minimized: Windows applies
        it when the window comes back, but until then Tk still reports the
        old one. So a pop-up closed by minimizing (its full size restored
        while minimized) would leave the cropped height looking like the
        full one, and every later pop-up would "expand" to its own crop.
        Such a size is remembered here until the window is back."""
        if self._size_while_minimized is not None:
            try:
                if self._root.state() == "iconic":
                    return self._size_while_minimized
            except tk.TclError:
                pass
            self._size_while_minimized = None
        m = re.match(r"(\d+)x(\d+)", self._root.geometry())
        return (int(m[1]), int(m[2])) if m else (515, 800)

    def _window_configured(self, e) -> None:
        """<Configure> on the window itself (children's are skipped): log
        the size once it has settled - a drag fires dozens of these."""
        if e.widget is not self._root:
            return
        # back on screen: Tk reports the real size again, and from here the
        # user may resize it, so a size remembered from while it was
        # minimized must go now - kept, the next pop-up would "restore" the
        # window to that old size, undoing a drag taller (see _normal_size)
        if self._size_while_minimized is not None:
            try:
                if self._root.state() == "normal":
                    self._size_while_minimized = None
            except tk.TclError:
                pass
        if self._size_log_id is not None:
            self._root.after_cancel(self._size_log_id)
        self._size_log_id = self._root.after(SIZE_LOG_SETTLE_MS, self._log_window_size)

    def _log_window_size(self) -> None:
        self._size_log_id = None
        try:
            state = self._root.state()
            size = (self._root.winfo_width(), self._root.winfo_height())
        except tk.TclError:
            return
        if state != "normal" or size == self._size_logged:
            return
        self._size_logged = size
        event(
            "window_size",
            width=size[0],
            height=size[1],
            popup=self._popup_full is not None,
            full=list(self._popup_full) if self._popup_full else None,
        )

    def _popup_height(self) -> int:
        """Window height that shows everything down to the alert card's
        bottom edge: the status strip, any top bars, the card."""
        root = self._root
        root.update_idletasks()
        height = 0
        for widget in root.pack_slaves():
            pady = widget.pack_info().get("pady", 0)
            pads = pady if isinstance(pady, tuple) else (pady, pady)
            height += widget.winfo_reqheight() + sum(int(str(p)) for p in pads)
            if widget is self._card:
                break
        return height + POPUP_GAP

    def _popup_on_alert(self) -> None:
        """A new alert: pop the window up if it is minimized."""
        if not self._popup_enabled:
            return
        root = self._root
        try:
            if root.state() != "iconic":
                return  # on screen already (or a pop-up up): render re-crops
        except tk.TclError:
            return
        if self._popup_full is None:
            self._popup_full = self._normal_size()
        width = self._popup_full[0]
        height = self._popup_height()
        # set while still minimized: Tk applies it as the window comes back,
        # so the full-size window never flashes up first
        root.minsize(MIN_SIZE[0], 1)
        root.attributes("-alpha", self._popup_opacity)
        root.geometry(f"{width}x{height}")
        self.popup_showing.set()
        self._popup_closing = ""
        self._raise_overlay()  # restores it WITHOUT taking the game's focus
        event("popup_shown", height=height, opacity=self._popup_opacity)
        if self._popup_watch_id is None:
            self._popup_watch_id = root.after(POPUP_WATCH_MS, self._popup_watch)

    def _popup_watch(self) -> None:
        """While the pop-up is up: once the window is minimized - by the
        close key, or by hand with the title bar's button - end the pop-up,
        so it comes back full size and solid when next opened."""
        self._popup_watch_id = None
        if self._popup_full is None:
            return
        try:
            minimized = self._root.state() == "iconic"
        except tk.TclError:
            return  # tearing down
        if minimized:
            self._popup_ended(self._popup_closing or "minimized")
        else:
            self._popup_watch_id = self._root.after(POPUP_WATCH_MS, self._popup_watch)

    def _popup_ended(self, reason: str) -> None:
        if self._popup_restore():
            event("popup_dismissed", reason=reason, key=self._popup_key)

    def _popup_fit(self) -> None:
        self._popup_fit_id = None
        if self._popup_full is None:
            return
        width, _ = self._normal_size()
        self._root.geometry(f"{width}x{self._popup_height()}")

    def _popup_restore(self) -> bool:
        """End the pop-up: full size and opaque again. Works while
        minimized too (Tk applies it when the window next comes back).
        False when no pop-up was showing."""
        if self._popup_full is None:
            return False
        _, full_height = self._popup_full
        self._popup_full = None
        self.popup_showing.clear()
        self._popup_closing = ""
        root = self._root
        for timer in (self._popup_fit_id, self._popup_watch_id):
            if timer is not None:
                root.after_cancel(timer)
        self._popup_fit_id = self._popup_watch_id = None
        root.attributes("-alpha", 1.0)
        root.minsize(*MIN_SIZE)
        width, _ = self._normal_size()  # keep a width the user dragged
        root.geometry(f"{width}x{full_height}")
        try:
            if root.state() == "iconic":  # see _normal_size
                self._size_while_minimized = (width, full_height)
        except tk.TclError:
            pass
        return True

    def _popup_expand(self, reason: str) -> None:
        """Teleport hotkey / travel / click: the whole window, opaque."""
        if self._popup_restore():
            event("popup_expanded", reason=reason)

    def _popup_dismiss(self, reason: str) -> None:
        """The close key: minimize again, never activating another window.
        The full size comes back once it is minimized (_popup_watch): set
        before, the whole window would flash up first."""
        if self._popup_full is None or self._popup_closing:
            return
        self._popup_closing = reason
        self.popup_showing.clear()  # further presses are the game's alone
        if not minimize_without_focus(self._hwnd()):
            self._root.iconify()
        if self._root.state() == "iconic":  # already (Tk's iconify)
            self._popup_ended(reason)

    def _popup_focused(self, e) -> None:
        """Clicked into: the user wants the window, so all of it. The pop-up
        itself never takes focus (it shows without activating)."""
        if self._popup_full is not None and self._root.state() == "normal":
            self._popup_expand("clicked")

    def _set_popup(self, enabled: bool, opacity: float, key: str) -> None:
        self._popup_enabled = enabled
        self._popup_key = key
        if opacity != self._popup_opacity:
            self._popup_opacity = opacity
            if self._popup_full is not None:
                self._root.attributes("-alpha", opacity)
        if not enabled:
            self._popup_expand("disabled")

    # ------------------------------------------------------ in-game shop marker

    def _shop_traveled(self, view: AlertView) -> None:
        """A travel click went out: remember the alert until the click's
        result says whether it landed."""
        self._shop_pending[view.listing_id] = view
        while len(self._shop_pending) > 20:
            self._shop_pending.pop(next(iter(self._shop_pending)))

    def _shop_alerts(self, ev: AlertsChanged) -> None:
        """Remember every alert seen (for the same-seller lookup at travel
        time), and add a newly arrived one to the marker when it is the
        marked seller's - while the marker waits for the hideout or is up."""
        now = time.monotonic()
        views = list(ev.alerts)
        if ev.new_view is not None:
            views.append(ev.new_view)
        for v in views:
            if v.listing_id not in self._shop_seen:
                self._shop_seen[v.listing_id] = (v, now)
        while len(self._shop_seen) > 300:
            self._shop_seen.pop(next(iter(self._shop_seen)))
        new = ev.new_view if ev.new_alert else None
        if new is None or not self._shop_enabled:
            return
        spot = _shop_spot(new)
        joined = "" if spot is None else self._shop_marker.add(spot, new.seller, now)
        if not joined:
            return
        self._shop_refresh_boxes()
        event(
            "shop_marker_added",
            listing_id=new.listing_id,
            stash=[spot.tab, spot.x, spot.y],
            on_screen=joined == "shown",
        )
        if joined == "shown":
            self._shop_show(self._shop_marker.shown, reason="same_seller_arrived")

    def _shop_same_seller(self, view: AlertView) -> list[AlertView]:
        """The traveled seller's other alerts seen in the last SAME_SELLER_S
        with a known cell and not found gone: they are in the same shop."""
        if not view.seller:
            return []
        cutoff = time.monotonic() - SAME_SELLER_S
        return [
            v
            for v, seen in self._shop_seen.values()
            if v.seller == view.seller
            and v.listing_id != view.listing_id
            and v.listing_id not in self._shop_gone
            and v.stash is not None
            and seen >= cutoff
        ]

    def _shop_travel_ok(self, listing_id: str) -> None:
        view = self._shop_pending.pop(listing_id, None)
        if view is None or not self._shop_enabled:
            return
        others = self._shop_same_seller(view)
        spots = tuple(s for s in (_shop_spot(v) for v in (view, *others)) if s is not None)
        if not spots:
            return
        self._shop_view = view
        log_live = self._client_log is not None
        event(
            "shop_marker_armed",
            listing_id=listing_id,
            seller=view.seller,
            spots=[[s.tab, s.x, s.y] for s in spots],
            log=log_live,
        )
        shown = self._shop_marker.travel_ok(spots, view.seller, time.monotonic(), log_live)
        if shown is not None:  # no log to wait on: mark it right away
            self._shop_show(shown, reason="travel_ok_no_log")
        elif self._shop_tick_id is None:  # armed: the tick drops stale box labels
            self._shop_tick_id = self._root.after(250, self._shop_tick)
        self._shop_refresh_boxes()

    def _shop_listing_gone(self, listing_id: str, reason: str) -> None:
        """The trade site's final answer said the listing is sold or gone.
        The first "travel sent" result had already armed the marker, so
        without this the next area load (your own hideout, a map) would put
        the boxes up over the wrong place and leave them there."""
        action = self._shop_marker.drop(listing_id)
        if not action:
            return
        event("shop_marker_dropped", listing_id=listing_id, reason=reason, action=action)
        if action == "cancelled":
            self._shop_hide("travel_failed")
        elif action == "redraw":
            self._shop_show(self._shop_marker.shown, reason="spot_gone")
        else:
            self._shop_refresh_boxes()

    def _shop_area(self, area: str) -> None:
        action, spots = self._shop_marker.area_entered(time.monotonic())
        if action == "show" and spots:
            self._shop_show(spots, reason="area", area=area)
        elif action == "hide":
            self._shop_hide("left_area", area=area)

    def _shop_show(self, spots, reason: str, test: bool = False, **fields) -> None:
        rect = game_client_rect(self._config.game.window_title)
        if rect is None:
            self._shop_marker.cancel()
            event("shop_marker_skipped", reason="game_window_not_found")
            self._shop_refresh_boxes()
            return
        if self._shop_window is None:
            self._shop_window = ShopMarkerWindow(self._root, self._families.get("ui", "Segoe UI"))
        grid = self._shop_grid or DEFAULT_GRID
        panel = self._panel_builder(spots, test)
        self._shop_window.show(rect, grid, spots, test=test, panel=panel)
        event(
            "shop_marker_shown",
            reason=reason,
            spots=[[s.listing_id, s.tab, s.x, s.y] for s in spots],
            test=test,
            game=[rect.pw, rect.ph],
            calibrated=self._shop_grid is not None,
            panel=panel is not None,
            **fields,
        )
        if self._shop_tick_id is None:
            self._shop_tick_id = self._root.after(250, self._shop_tick)
        if not test:
            self._start_buy_watch()
        self._shop_refresh_boxes()

    def _panel_builder(self, spots, test: bool):
        """What fills the mods panel beside the Merchant window: the alert
        traveled to (spots[0]), or for the settings Test the top alert (else
        a note on what goes there). None when the panel is off or the
        traveled alert is not known."""
        if not self._shop_panel:
            return None
        if test:
            view = self._top_view()
            if view is None:
                return self._fill_panel_note
        else:
            view = self._shop_view
            if view is None or not spots or spots[0].listing_id != view.listing_id:
                return None
        return lambda frame, width, h: self._fill_travel_panel(frame, view, width, h)

    def _panel_font(self, h: float):
        """font(role, size, weight) for the mods panel: the app's point
        sizes turned into pixels that scale with the game's height."""

        def font(role: str, size: float, weight: str = "normal"):
            px = max(6, round(size * PANEL_PX_PER_PT * h / 1440))
            return (self._families.get(role, role), -px, weight)

        return font

    def _fill_panel_note(self, frame: tk.Frame, width: float, h: float) -> None:
        """The settings Test with no alert up: say what goes here."""
        font = self._panel_font(h)
        frame.config(bg=SURFACE)
        pad = max(4, round(12 * h / 1440))
        tk.Label(
            frame, text="Mods panel", bg=SURFACE, fg=FG, font=font("ui", 13, "bold"), anchor="w"
        ).pack(fill="x", padx=pad, pady=(pad, 0))
        tk.Label(
            frame,
            text="After a travel, the map's alert card and mods show here "
            "until you click its box in the shop.",
            bg=SURFACE,
            fg=DIM,
            font=font("ui", 9),
            anchor="w",
            justify="left",
            wraplength=max(50, width - 2 * pad),
        ).pack(fill="x", padx=pad, pady=(2, pad))

    def _fill_travel_panel(self, frame: tk.Frame, view: AlertView, width: float, h: float) -> None:
        """The alert card as an in-game panel, history left out: tier,
        currency guard, reward, price AND currency, EV (with the fail chance
        it counts) / score / difficulty, warnings, deadly pairings, failure
        risks, then every mod with its scoring note."""
        font = self._panel_font(h)
        frame.config(bg=SURFACE)
        pad = max(4, round(12 * h / 1440))
        inner_w = max(50, width - 2 * pad)
        tier = _tier(view)
        if tier is not None:
            tk.Label(
                frame,
                text=tier.title,
                bg=tier.banner,
                fg="white",
                font=font("ui", 12, "bold"),
                anchor="w",
                padx=pad,
                pady=max(2, pad // 2),
            ).pack(fill="x")
        if view.mismatch:
            tk.Label(
                frame,
                text=f"⚠  CURRENCY MISMATCH: {view.currency.upper()} ≠ "
                f"ref {view.reference_currency.upper()}",
                bg=BAD_FILL,
                fg="white",
                font=font("ui", 10, "bold"),
                wraplength=inner_w,
                pady=max(2, pad // 3),
            ).pack(fill="x")
        tk.Label(
            frame,
            text=_display_name(view.key),
            bg=SURFACE,
            fg=tier.soft if tier else FG,
            font=font("ui", 15, "bold"),
            anchor="w",
            justify="left",
            wraplength=inner_w,
        ).pack(fill="x", padx=pad, pady=(pad, 0))
        # price and currency, as prominent as the name (the scam guard)
        tk.Label(
            frame,
            text=f"{view.amount:g} {view.currency}",
            bg=SURFACE,
            fg=BAD if view.mismatch else PRICE,
            font=font("num", 15),
            anchor="w",
        ).pack(fill="x", padx=pad)
        subtitle = (
            "  ·  ".join(b for b in (view.item_name, view.seller) if b and b != view.key)
            if view.generic
            else self._reward_value_text(view)
        )
        if subtitle:
            tk.Label(
                frame,
                text=subtitle,
                bg=SURFACE,
                fg=DIM,
                font=font("ui", 8),
                anchor="w",
                justify="left",
                wraplength=inner_w,
            ).pack(fill="x", padx=pad)
        if not view.generic:
            self._panel_stats(frame, view, font, pad)
        chips = [
            (f"❗ {label.upper()}", "white", BAD_FILL)
            if color == "red"
            else (f"⚠ {label.upper()}", WARN, SURFACE)
            for label, color in view.special_warnings
        ] + [(f"⚠ {label}", WARN, SURFACE) for label in view.warn_labels]
        if chips:
            row = tk.Frame(frame, bg=SURFACE)
            row.pack(fill="x", padx=pad, pady=(max(2, pad // 2), 0))
            for text, fg, bg in chips:
                tk.Label(
                    row, text=text, bg=bg, fg=fg, font=font("ui", 8, "bold"), padx=5, pady=1
                ).pack(side="left", padx=(0, 4))
        for label, note, mult in view.pairings:
            block = tk.Frame(frame, bg=PAIR_BG)
            block.pack(fill="x", padx=pad, pady=(max(2, pad // 2), 0))
            tk.Label(
                block,
                text=f"☠  {label.upper()}  ×{mult:g}",
                bg=PAIR_BG,
                fg=PAIR_FG,
                font=font("ui", 9, "bold"),
                anchor="w",
                justify="left",
                wraplength=inner_w - 12,
                padx=6,
            ).pack(fill="x")
            if note:
                tk.Label(
                    block,
                    text=note,
                    bg=PAIR_BG,
                    fg=PAIR_FG,
                    font=font("ui", 8),
                    anchor="w",
                    justify="left",
                    wraplength=inner_w - 12,
                    padx=6,
                ).pack(fill="x")
        for label, note, chance in view.risks:
            block = tk.Frame(frame, bg=RISK_BG)
            block.pack(fill="x", padx=pad, pady=(max(2, pad // 2), 0))
            # one wrapping line: side by side, a long label lost its end to
            # the chance in the panel's narrow column
            tk.Label(
                block,
                text=f"⚠  {label.upper()}  ·  {chance:.0%} FAIL",
                bg=RISK_BG,
                fg=BAD if chance >= 1.0 else RISK_FG,
                font=font("ui", 9, "bold"),
                anchor="w",
                justify="left",
                wraplength=inner_w - 12,
                padx=6,
            ).pack(fill="x")
            if note:
                tk.Label(
                    block,
                    text=note,
                    bg=RISK_BG,
                    fg=RISK_FG,
                    font=font("ui", 8),
                    anchor="w",
                    justify="left",
                    wraplength=inner_w - 12,
                    padx=6,
                ).pack(fill="x")
        if view.mods:
            mods = tk.Frame(frame, bg=MODS_BG, pady=max(2, pad // 2))
            mods.pack(fill="x", padx=pad, pady=(pad, 0))
            # the text column: the panel less its border and padding, the
            # row padding, the severity square and the widest scoring note
            # (pinned right, like the app), and the labels' own insets
            note_font = tkfont.Font(font=font("mono", 9, "bold"))
            notes = max((note_font.measure(n) for _t, n, _l in view.mods if n), default=0)
            border = 2 * int(frame.cget("highlightthickness") or 0)
            wrap = int(inner_w - border - 2 * 10 - 14 - (notes + 10 if notes else 0) - 8)
            self._render_mods(mods, view.mods, MODS_BG, wrap=max(60, wrap), font=font)
        tk.Label(
            frame,
            text="Click its box in the shop to buy: the boxes and this panel then close.",
            bg=SURFACE,
            fg=FAINT,
            font=font("ui", 8),
            anchor="w",
            justify="left",
            wraplength=inner_w,
        ).pack(fill="x", padx=pad, pady=(max(2, pad // 2), pad))

    def _panel_stats(self, frame: tk.Frame, view: AlertView, font, pad: int) -> None:
        """EV / SCORE / DIFFICULTY, coloured as on the alert card."""
        jp = _tier(view)
        ratio = net_yield(view.net_div, view.difficulty)
        if ratio is None:
            ratio_text = "?"
        else:
            ratio_text = f"{ratio:+.0f}" if abs(ratio) >= 100 else f"{ratio:+.1f}"
        clears = ratio is not None and ratio >= self._current_threshold
        ev_cap = _ev_caption(view.fail_chance)
        if view.difficulty > DIFF_BAD:
            diff_fg = BAD
        elif view.difficulty > DIFF_WARN:
            diff_fg = WARN
        else:
            diff_fg = FG
        cells = (
            (
                ev_cap["text"],
                ev_cap["fg"],
                f"{view.net_div:+.0f}d",
                jp.soft if jp else GOOD if view.net_div > 0 else BAD,
            ),
            ("SCORE", DIM, ratio_text, jp.soft if jp else YIELD_FG if clears else WARN),
            ("DIFFICULTY", DIM, f"{view.difficulty:.0f}", diff_fg),
        )
        row = tk.Frame(frame, bg=SURFACE)
        row.pack(fill="x", padx=pad, pady=(max(2, pad // 2), 0))
        for col, (cap, cap_fg, value, fg) in enumerate(cells):
            row.columnconfigure(col, weight=1, uniform="stat")
            cell = tk.Frame(row, bg=SURFACE)
            cell.grid(row=0, column=col, sticky="w")
            tk.Label(cell, text=cap, bg=SURFACE, fg=cap_fg, font=font("ui", 7, "bold")).pack(
                anchor="w"
            )
            tk.Label(cell, text=value, bg=SURFACE, fg=fg, font=font("num", 14)).pack(anchor="w")

    def _start_buy_watch(self) -> None:
        """Read the mouse while the marker is up: a click inside one of its
        boxes is the purchase (see _buy_watch). A button already held when
        the marker goes up does not count."""
        if self._buy_watch_id is not None:
            return
        self._buy_vk = primary_button_vk()
        state = mouse_state(self._buy_vk)
        if state is None:  # no win32: the marker just times out as before
            return
        self._buy_down, self._buy_press = state[0], None
        self._buy_watch_id = self._root.after(BUY_POLL_MS, self._buy_watch)

    def _stop_buy_watch(self) -> None:
        if self._buy_watch_id is not None:
            self._root.after_cancel(self._buy_watch_id)
            self._buy_watch_id = None
        self._buy_press = None

    def _buy_watch(self) -> None:
        """One read: a press inside a box, released inside the same box, is
        a click on that item - the purchase. Reads only; the click itself
        went to the game."""
        self._buy_watch_id = None
        win = self._shop_window
        state = mouse_state(self._buy_vk)
        if win is None or not win.visible or state is None:
            return
        down, (x, y) = state
        if down and not self._buy_down:
            self._buy_press = win.box_at(x, y)
        elif not down and self._buy_down:
            pressed, self._buy_press = self._buy_press, None
            if pressed is not None and win.box_at(x, y) == pressed:
                self._shop_bought(pressed)
                return
        self._buy_down = down
        self._buy_watch_id = self._root.after(BUY_POLL_MS, self._buy_watch)

    def _shop_bought(self, box: int) -> None:
        """The item's box was clicked: it is bought, so every box, card and
        the mods panel come down."""
        shown = self._shop_marker.shown or ()
        spot = shown[box - 1] if 0 < box <= len(shown) else None
        event(
            "shop_marker_bought",
            box=box,
            listing_id=spot.listing_id if spot else None,
            stash=[spot.tab, spot.x, spot.y] if spot else None,
        )
        self._shop_marker.cancel()
        self._shop_hide("bought", box=box)

    def _shop_tick(self) -> None:
        self._shop_tick_id = None
        if self._shop_marker.tick(time.monotonic()):
            self._shop_hide("timeout")
        elif self._shop_marker.shown is not None or self._shop_marker.armed:
            self._shop_tick_id = self._root.after(250, self._shop_tick)
        self._shop_refresh_boxes()

    def _shop_hide(self, reason: str, **fields) -> None:
        self._stop_buy_watch()
        if self._shop_window is not None and self._shop_window.visible:
            self._shop_window.hide()
            event("shop_marker_hidden", reason=reason, **fields)
        self._shop_refresh_boxes()

    def _shop_refresh_boxes(self) -> None:
        """Number the app's listings like the marker's boxes: only when it
        marks two or more (one box is never ambiguous), and only while it is
        armed or up. Re-renders when the numbering changed."""
        spots = self._shop_marker.boxes(time.monotonic())
        if len(spots) < 2:
            spots = ()
        boxes = {s.listing_id: n for n, s in enumerate(spots, 1)}
        if boxes == self._shop_boxes:
            return
        self._shop_boxes = boxes
        self._shop_box_spots = spots
        self._shop_box_colours = {s.listing_id: box_colour(s) for s in spots}
        self._render_alerts()
        self._render_feed()

    def _shop_test(self) -> dict:
        """Settings panel: show the grid and a corner cell for a few
        seconds, so the user can check it against an open Merchant window."""
        if game_client_rect(self._config.game.window_title) is None:
            return {"text": "PoE window not found - start the game first", "fg": BAD}
        spots = self._shop_marker.show_now(
            (ShopSpot("test", "", 0, 0),), time.monotonic(), SHOP_TEST_S
        )
        self._shop_show(spots, reason="test", test=True)
        return {"text": f"Showing the grid over the game for {SHOP_TEST_S:.0f}s", "fg": GOOD}

    def _shop_calibrate(self) -> dict:
        """Settings panel: two clicks on the grid's corners, over the game."""
        if self._calibrating:
            return {"text": "Calibration already open", "fg": WARN}
        rect = game_client_rect(self._config.game.window_title)
        if rect is None:
            return {"text": "PoE window not found - start the game first", "fg": BAD}
        self._shop_marker.cancel()
        self._shop_hide("calibrating")
        self._calibrating = True
        event("shop_calibration_started", game=[rect.pw, rect.ph])

        def done(grid: ShopGrid | None) -> None:
            self._calibrating = False
            event("shop_calibration_done", grid=None if grid is None else dict(vars(grid)))
            if grid is None:
                self._shop_say("Calibration cancelled", DIM)
                return
            self._shop_grid = grid
            self._save_shop()
            self._fill_shop_fields()
            self._shop_say("Calibrated ✓ - saved", GOOD)

        self._calibrator = Calibrator(self._root, rect, done, self._families.get("ui", "Segoe UI"))
        return {"text": "Click the grid's corners over the game (Esc cancels)", "fg": DIM}

    def _set_shop_enabled(self, on: bool) -> None:
        self._shop_enabled = on
        if not on and self._shop_marker.cancel():
            self._shop_hide("disabled")
        self._shop_refresh_boxes()
        self._save_shop()

    def _set_shop_panel(self, on: bool) -> None:
        self._shop_panel = on
        event("shop_panel_changed", on=on)
        self._save_shop()

    def _save_shop(self) -> None:
        try:
            save_shop_settings(
                self._config.state_dir / SHOP_OVERLAY_NAME,
                self._shop_enabled,
                self._shop_grid,
                panel=self._shop_panel,
            )
        except OSError as e:
            event("shop_settings_save_failed", error=repr(e))

    def _shop_say(self, text: str, fg: str) -> None:
        note = self._shop_note
        if note is not None and note.winfo_exists():
            note.config(text=text, fg=fg)

    def _fill_shop_fields(self) -> None:
        """Put the grid in force into the open settings panel's boxes."""
        g = self._shop_grid or DEFAULT_GRID
        values = {
            "left": _fmt(g.left),
            "top": _fmt(g.top),
            "size": _fmt(g.size),
            "at": f"{g.width}x{g.height}",
        }
        for key, box in self._shop_fields.items():
            if box.winfo_exists():
                box.delete(0, "end")
                box.insert(0, values[key])

    def _shop_fields_changed(self) -> None:
        """Typed grid numbers: apply + save when they make a valid grid."""
        boxes = self._shop_fields
        try:
            w, _, h = boxes["at"].get().lower().replace("×", "x").partition("x")
            grid = ShopGrid(
                left=float(boxes["left"].get()),
                top=float(boxes["top"].get()),
                size=float(boxes["size"].get()),
                width=int(w),
                height=int(h),
            )
        except (ValueError, KeyError) as e:
            self._shop_say(f"Shop grid not saved: {e}", BAD)
            return
        self._shop_grid = None if grid == DEFAULT_GRID else grid
        self._save_shop()
        self._shop_say("Shop grid saved ✓", GOOD)

    def _show_shop_status(self) -> None:
        """The panel's line on whether PoE's log is being followed."""
        self._shop_say(self._shop_status_text(), DIM)

    def _shop_status_text(self) -> str:
        if self._client_log:
            return f"Following {os.path.basename(self._client_log)}: marks on hideout load."
        return "PoE's log not found (is the game running?): marks as soon as travel lands."

    def _show_dead(self, tabs) -> None:
        """The big red LIVE SEARCH STOPPED bar while any tab's live search
        is down. As a tab goes down: the error sound once, and the window
        pops up if it is minimized (with the alert pop-up on)."""
        dead = [t for t in tabs if t.get("live_error")]
        new = {t["tab_id"] for t in dead if t.get("tab_id")} - self._dead_tabs
        self._dead_tabs = {t["tab_id"] for t in dead if t.get("tab_id")}
        if not dead:
            if self._dead_bar.winfo_manager():
                self._dead_bar.pack_forget()
                self._refit_popup()
            return
        names = _tab_names(dead, len(tabs))
        label = "all tabs" if names == "all" else names
        self._dead_label.config(text=f"⛔  LIVE SEARCH STOPPED  {label}")
        reasons = {t["live_error"] for t in dead}
        many = len(dead) > 1
        tab, it = ("those Chrome tabs", "them") if many else ("that Chrome tab", "it")
        if reasons == {"rate_limited"}:
            hint = (
                "The trade site is rate-limiting your account. Wait a minute, then press "
                f"F5 in {tab}."
            )
        elif reasons == {"socket_closed"}:
            hint = (
                f"{'Their connections' if many else 'Its connection'} to the trade site "
                "closed and did not come back (session expired, connection lost, or too "
                f"many live tabs open). Click {tab} to bring {it} to the front; if this "
                f"stays, press F5 in {it} (log in again if your session expired). No "
                f"listings arrive from {it} until then."
            )
        else:
            hint = (
                f"The trade site gave up reconnecting. Press F5 in {tab}: no listings "
                f"arrive from {it} until you do."
            )
        self._dead_hint.config(text=hint)
        shown = bool(self._dead_bar.winfo_manager())
        self._pack_top_bar(self._dead_bar)
        if not shown:
            self._refit_popup()
        if new:
            self._play_sound("error")
            self._popup_on_alert()  # after the bar is packed: it is measured in

    def _refit_popup(self) -> None:
        """A top bar came or went while the pop-up shows: re-crop it."""
        if self._popup_full is not None:
            self._popup_fit()

    def _show_reload(self, notes: list[str]) -> None:
        """The amber RELOAD bar, under the status strip, while a tab lags."""
        if not notes:
            self._reload_bar.pack_forget()
            return
        self._reload_label.config(text="⟳  RELOAD  " + "  ·  ".join(notes))
        self._pack_top_bar(self._reload_bar)

    def _tabs_clicked(self) -> None:
        if self._tabs_need_install:
            self._open_install()

    def _open_install(self) -> None:
        """Opens the app's own userscript URL; Tampermonkey takes it from
        there. Only ever on a click."""
        self._open_link(self._install_url)

    # ---------------------------------------------------------- self-update

    def _set_update(self, status: UpdateStatus) -> None:
        self._update = status
        text, dot, text_fg = _update_pill(status)
        self._update_pill.config(text=text, fg=dot, text_fg=text_fg)
        if not self._update_pill.frame.winfo_ismapped():
            self._update_pill.pack(side="left", padx=(14, 0))
        self._render_update_bar()
        if status.state == "installed":
            self._root.after(UPDATED_NOTICE_MS, self._clear_installed_notice)

    def _render_update_bar(self) -> None:
        status = self._update
        banner = None if status is None else _update_banner(status, packaged=paths.FROZEN)
        if banner is None or self._update_dismissed == (status.state, status.version):
            self._update_bar.pack_forget()
            return
        title, hint, bg = banner
        for w in (self._update_bar, self._update_title, self._update_hint, self._update_close):
            w.config(bg=bg)
        self._update_title.config(text=title)
        self._update_hint.config(text=hint)
        self._pack_top_bar(self._update_bar)

    def _dismiss_update(self) -> None:
        if self._update is not None:
            self._update_dismissed = (self._update.state, self._update.version)
            event("update_bar_dismissed", state=self._update.state, version=self._update.version)
        self._update_bar.pack_forget()

    def _pack_top_bar(self, bar: tk.Widget) -> None:
        """Pack one of the top bars in its fixed slot - update, then travel
        failed, then live search stopped, then reload - whichever others are
        showing."""
        if bar.winfo_manager():
            return
        order = [self._update_bar, self._fail_bar, self._dead_bar, self._reload_bar]
        after = order[order.index(bar) + 1 :]
        nxt = next((b for b in after if b.winfo_manager()), self._card)
        bar.pack(fill="x", before=nxt)

    def _clear_installed_notice(self) -> None:
        if self._update is not None and self._update.state == "installed":
            self._update = None
            self._update_pill.frame.pack_forget()

    def _update_help(self) -> tuple[str, str] | None:
        if self._update is None:
            return None
        return _update_help(self._update, packaged=paths.FROZEN)

    def _update_clicked(self) -> None:
        status = self._update
        if status is None:
            return
        if status.state == "ready" and self._on_update_install is not None:
            event("update_pill_clicked", version=status.version)
            self._update_pill.config(text=f"↑ v{status.version} · restarting…")
            self._root.update_idletasks()
            self._on_update_install()
            return
        url = status.url or (
            f"https://github.com/{self._config.updates.repo}/releases/tag/v{status.version}"
        )
        self._open_link(url)

    def _open_state_folder(self) -> dict:
        """Show the per-user folder in Explorer; returns the note's config."""
        folder = self._config.state_dir.resolve()
        try:
            os.startfile(folder)  # noqa: S606 - our own folder, in Explorer
        except (OSError, AttributeError) as e:
            event("open_folder_failed", path=str(folder), error=repr(e))
            return {"text": f"Could not open {folder}", "fg": BAD}
        event("open_folder", path=str(folder))
        return {"text": f"Opened {folder}", "fg": GOOD}

    def _open_link(self, url: str) -> None:
        """In Chrome, where the live searches and Tampermonkey are - never
        just the Windows default browser (see sniper/browser.py)."""
        event(
            "open_link",
            url=url,
            browser=browser.open_url(url, dedicated=self._fast_chrome),
        )

    # -------------------------------------------------------- search presets

    def _trade_league(self) -> str | None:
        """The league for trade URLs: the one poe.ninja resolved, else an
        explicit `league:` from config.yaml."""
        if self._league:
            return self._league
        league = self._config.league
        return league if league and league != "auto" else None

    def _open_preset(self, preset: presets.Preset) -> str:
        """Open the preset's live searches that no tab watches yet, as Chrome
        tabs TAB_GAP_MS apart. Only ever on a click. Returns one line saying
        what happened, for the caller to show."""
        league = self._trade_league()
        if league is None:
            return "League not known yet (poe.ninja has not answered). Try again in a minute."
        last = self._preset_opened.get(preset.name)
        if last is not None and time.monotonic() - last < PRESET_REPEAT_S:
            # the tabs take a few seconds to connect, so until then they
            # still look closed: a second click would open them all again
            return "Already opening. The tabs connect within a few seconds."
        todo = presets.still_closed(preset, self._open_rewards)
        if not todo:
            return f"All {len(preset.searches)} {preset.name} searches are already open."
        self._preset_opened[preset.name] = time.monotonic()
        event("preset_open", preset=preset.name, league=league, rewards=[r for r, _ in todo])
        for i, (_, search_id) in enumerate(todo):
            url = presets.live_url(league, search_id)
            self._root.after(i * presets.TAB_GAP_MS, lambda u=url: self._open_link(u))
        n = len(todo)
        return f"Opening {n} live search{'es' if n > 1 else ''} in Chrome ({league})."

    def _first_run_preset(self) -> None:
        self._setup_note.config(text=self._open_preset(presets.HIGH_PROFIT))
        if not self._setup_note.winfo_ismapped():
            self._setup_note.pack(fill="x", pady=(0, 4), after=self._trade_link)

    def _render_alerts(self) -> None:
        self._render_alert_card()
        if self._popup_full is not None and self._popup_fit_id is None:
            # the card's height follows its content: keep the pop-up cut
            # just under it (after the layout pass that sizes it)
            self._popup_fit_id = self._root.after_idle(self._popup_fit)

    def _render_alert_card(self) -> None:
        pinned = self._pinned_top
        top_widgets = self._top_widgets
        self._clear_frame(self._pairings)
        self._clear_frame(self._risks)
        if not self._alerts and pinned is None:
            setup = self._tab_count == 0
            self._key_label.config(
                text="No live searches connected" if setup else self._idle_text(),
                fg=FG if setup else DIM,
            )
            self._paint_cell(TINTED_STAT, SURFACE)
            for key, caption in STAT_COLUMNS:
                self._stat_caps[key].config(text=caption, fg=DIM)
                self._stat_vals[key].config(text="—", fg=FAINT)
            self._net_unit.config(text="")
            self._set_age(None)
            self._set_travel_button(has_target=False, pinned=False)
            self._clear_frame(self._chips)
            self._clear_frame(self._top_mods)
            self._clear_frame(self._runners)
            self._countdown.delete("all")
            self._paint_card(None)
            # collapse the card: four dashes say nothing, so that space goes
            # to the reward prices (or the setup guide) and the history
            self._show_alert_body(
                chips=False, mods=False, countdown=False, setup=setup, stats=False
            )
            if setup:
                self._price_panel.pack_forget()
            else:
                self._render_price_panel()
            for widget in top_widgets:  # nothing to click or hover
                widget.configure(cursor="")
            return
        for widget in top_widgets:
            widget.configure(cursor="hand2")

        # while pinned, the traveled listing holds the top slot and live
        # alerts queue below it
        top = pinned if pinned is not None else self._alerts[0]
        runner_views = self._alerts[:2] if pinned is not None else self._alerts[1:]
        if top.mismatch:
            self._banner.config(
                text=f"⚠  CURRENCY MISMATCH: {top.currency.upper()} ≠ "
                f"ref {top.reference_currency.upper()}"
            )
        tier = _tier(top)
        if tier is not None:
            ratio = net_yield(top.net_div, top.difficulty) or 0.0
            self._jp_right.config(text=f"{top.net_div:+.0f}d EV  ·  score {ratio:+.0f}")
            self._jp_tier = tier
            self._jackpot_banner.config(bg=tier.banner)
            self._jp_left.config(text=tier.title, bg=tier.banner)
            self._jp_right.config(bg=tier.banner)
        self._paint_card(tier)

        prefix = "➜ " if pinned is not None else ""
        self._key_label.config(
            text=f"{prefix}{_display_name(top.key)}", fg=tier.soft if tier else FG
        )
        if top.generic:
            bits = [b for b in (top.item_name, top.seller) if b and b != top.key]
            self._subtitle.config(text="  ·  ".join(bits))
        else:
            self._subtitle.config(text=self._reward_value_text(top))
        self._price_panel.pack_forget()  # the alert names its own reward price
        self._set_stats(top)
        self._set_age(top.index_lag_ms)
        self._set_stash(top.stash, top.listing_id)
        self._set_travel_button(
            has_target=True,
            pinned=pinned is not None,
            jackpot=tier,
            again=self._retravel_ready(),
            key_too=not self._alerts,
        )
        for label, note, mult in top.pairings:
            row = tk.Frame(self._pairings, bg=PAIR_BG)
            row.pack(fill="x", pady=(0, 2))
            tk.Label(
                row,
                text=f"☠  {label.upper()}  ×{mult:g}",
                bg=PAIR_BG,
                fg=PAIR_FG,
                font=self._font("ui", 9, "bold"),
                anchor="w",
                padx=8,
                pady=3,
            ).pack(side="left")
            if note:
                tk.Label(
                    row,
                    text=note,
                    bg=PAIR_BG,
                    fg=PAIR_FG,
                    font=self._font("ui", 9),
                    anchor="e",
                    padx=8,
                ).pack(side="right")

        self._render_risks(top)
        # hover help on the rows just built (bound after their labels exist)
        title, body = HELP["pairing"]
        for row, (_label, _note, mult) in zip(
            self._pairings.winfo_children(), top.pairings, strict=True
        ):
            self._bind_help((row,), (title, f"{body} This one: ×{mult:g}."), descendants=True)
        for row in self._risks.winfo_children():
            self._bind_help((row,), HELP["risk"], descendants=True)

        self._clear_frame(self._top_mods)
        self._render_mods(self._top_mods, top.mods, MODS_BG, wrap=360)
        self._clear_frame(self._chips)
        chip_font = self._font("ui", 8, "bold")

        def chip(text: str, fg: str, bg: str = SURFACE, edge: str | None = None) -> None:
            label = tk.Label(
                self._chips,
                text=text,
                bg=bg,
                fg=fg,
                font=chip_font,
                padx=7,
                pady=2,
                highlightthickness=1 if edge else 0,
                highlightbackground=edge or bg,
                highlightcolor=edge or bg,
            )
            label.pack(side="left", padx=(0, 6))
            if text in HELP:
                self._bind_help((label,), HELP[text])

        if top.generic:
            chip("⚡ LIVE SEARCH", FG, bg=BOX)
        if top.reference_source in (*FALLBACK_SOURCES, CACHED_SOURCE, OVERRIDE_SOURCE):
            # this net was NOT computed against a trade average confirmed
            # this session - say so rather than let it read as solid
            text = {
                OVERRIDE_SOURCE: "YOUR PRICE",
                CACHED_SOURCE: "CACHED PRICE",
            }.get(top.reference_source, "ESTIMATED PRICE")
            chip(text, WARN, edge=BADGE_EDGE[WARN])
        for label, color in top.special_warnings:
            if color == "red":
                chip(f"❗ {label.upper()}", "white", bg=BAD_FILL)
            else:
                chip(f"⚠ {label.upper()}", WARN, edge=BADGE_EDGE[WARN])
        for label in top.warn_labels:
            chip(f"⚠ {label}", WARN)
        self._show_alert_body(
            chips=bool(self._chips.winfo_children()),
            mods=bool(top.mods),
            countdown=True,
            subtitle=bool(self._subtitle.cget("text")),
            stash=top.stash is not None,
            jackpot=top.jackpot,
            mismatch=top.mismatch,
        )

        self._clear_frame(self._runners)
        for i, a in enumerate(runner_views):
            self._render_runner(i, a)
        self._draw_countdown()

    def _render_risks(self, top: AlertView) -> None:
        """One amber row per failure risk, then what they cost. The cost is
        already off net (an expected value), so this is the explanation for
        a net that looks lower than price-vs-market would suggest."""
        if not top.risks:
            return
        for label, note, chance in top.risks:
            # label left, chance pinned right, the note on its own line: a
            # long label and a note side by side overflow the card
            row = tk.Frame(self._risks, bg=RISK_BG, pady=3)
            row.pack(fill="x", pady=(0, 2))
            head = tk.Frame(row, bg=RISK_BG)
            head.pack(fill="x")
            tk.Label(
                head,
                text=f"{chance:.0%} FAIL",
                bg=RISK_BG,
                fg=BAD if chance >= 1.0 else RISK_FG,
                font=self._font("ui", 9, "bold"),
                padx=8,
            ).pack(side="right")
            tk.Label(
                head,
                text=f"⚠  {label.upper()}",
                bg=RISK_BG,
                fg=RISK_FG,
                font=self._font("ui", 9, "bold"),
                anchor="w",
                padx=8,
            ).pack(side="left", fill="x", expand=True)
            if note:
                tk.Label(
                    row,
                    text=note,
                    bg=RISK_BG,
                    fg=RISK_FG,
                    font=self._font("ui", 8),
                    anchor="w",
                    padx=26,
                ).pack(fill="x")
        if top.fail_chance >= 1.0:
            summary, color = "Fails every time: you would lose what you pay.", BAD
        else:
            summary = (
                f"EV counts a {top.fail_chance:.0%} chance of failing "
                f"(−{top.risk_cost_div:.0f}d of the reward's value)."
            )
            color = DIM
        tk.Label(
            self._risks,
            text=summary,
            bg=SURFACE,
            fg=color,
            font=self._font("ui", 9),
            anchor="w",
        ).pack(fill="x", pady=(1, 0))

    def _paint_card(self, tier: _Tier | None) -> None:
        """2px outline in the tier's colour for a jackpot, 1px hairline
        otherwise."""
        color = tier.accent if tier else HAIR
        self._card.config(
            highlightthickness=2 if tier else 1,
            highlightbackground=color,
            highlightcolor=color,
        )

    def _render_runner(self, i: int, a) -> None:
        """One runner-up alert as a clickable band.

        These are travel targets, not footnotes: the hotkey only takes #1, so
        anything below it can ONLY be reached by clicking it. A padded band
        with the same numbers the headline shows (yield included, since that
        is what ranked it here), a travel arrow, and a hover lift so the
        click target is unambiguous.
        """
        tier = _tier(a)
        band = tk.Frame(
            self._runners,
            bg=RUNNER_BG,
            highlightthickness=1,
            highlightbackground=tier.accent if tier else HAIR,
            highlightcolor=tier.accent if tier else HAIR,
        )
        band.pack(fill="x", pady=(0, 4))
        ratio = net_yield(a.net_div, a.difficulty)
        price = f"{a.amount:g}d" if a.currency == "divine" else f"{a.amount:g} {a.currency}"
        profit = "?d" if a.net_div is None else f"{a.net_div:+.0f}d"
        per_100 = "?" if ratio is None else f"{ratio:+.1f}"
        # fixed-width columns in the feed's order, so the runners, the feed
        # and the headline can all be read as the same four numbers
        text = tk.Label(
            band,
            text=f"{'★' if a.jackpot else '#'}{i + 2}  {price:<9}{profit:<8}{per_100:<8}"
            f"{a.difficulty:<8g}{_display_name(a.key)}"
            + (f"  ⚠{a.fail_chance:.0%}" if a.fail_chance > 0 else ""),
            bg=RUNNER_BG,
            fg=tier.soft if tier else FG,
            font=self._font("mono", 9),
            anchor="w",
        )
        box = self._shop_boxes.get(a.listing_id)
        badge = None
        if box is not None:  # the same number and colour as its in-game box
            badge = tk.Label(
                band,
                text=f" {box} ",
                bg=self._shop_box_colours[a.listing_id],
                fg=BG,
                font=self._font("ui", 9, "bold"),
            )
            badge.pack(side="left", padx=(8, 0), pady=5)
        text.pack(side="left", fill="x", expand=True, padx=(10, 0), pady=5)
        arrow = tk.Label(
            band,
            text="→",
            bg=RUNNER_BG,
            fg=tier.accent if tier else GOOD,
            font=self._font("ui", 11, "bold"),
        )
        arrow.pack(side="right", padx=(6, 10))

        parts = (band, text, arrow) + ((badge,) if badge is not None else ())
        # tooltip FIRST: _bind_tooltip takes <Enter>/<Leave> with a plain
        # bind(), which replaces whatever is already on those sequences, so
        # the tint below has to be added after it and with add="+".
        self._bind_tooltip(text, a.mods)
        for widget in parts:
            widget.configure(cursor="hand2")
            widget.bind(
                "<Button-1>",
                lambda e, lid=a.listing_id: self._on_travel and self._on_travel(lid),
            )
            # the pointer sits on a CHILD, so every part repaints the WHOLE
            # band; otherwise the highlight would drop out as the pointer
            # crossed from the text to the arrow
            widget.bind(
                "<Enter>", lambda e, w=parts: self._tint_runner(w, RUNNER_BG_HOVER), add="+"
            )
            widget.bind("<Leave>", lambda e, w=parts: self._tint_runner(w, RUNNER_BG), add="+")

    @staticmethod
    def _tint_runner(widgets, color: str) -> None:
        for widget in widgets:
            widget.configure(bg=color)

    def _draw_countdown(self) -> None:
        self._countdown.delete("all")
        if self._pinned_top is not None:
            total = self._config.alerts.traveled_display_seconds
            remaining = max(0.0, self._pinned_until - time.monotonic())
            tier = _tier(self._pinned_top)
        elif self._alerts:
            total = self._config.alerts.expiry_seconds
            remaining = max(0.0, self._alerts[0].expires_at_monotonic - time.monotonic())
            tier = _tier(self._alerts[0])
        else:
            return
        width = self._countdown.winfo_width() or 465
        frac = remaining / total if total else 0
        color = GOOD if frac > 0.5 else WARN if frac > 0.25 else BAD
        if tier is not None:
            color = tier.accent
        self._countdown.create_rectangle(0, 0, width * frac, 4, fill=color, width=0)

    def _tick(self) -> None:
        self._draw_countdown()
        self._root.after(TICK_MS, self._tick)

    def _refresh_feed_ages(self) -> None:
        """Keep the feed's minutes-ago column current between listings."""
        if self._feed_entries:
            self._render_feed()
        # the price ages next to each reward tick on too
        self._refresh_reward_value()
        self._refresh_price_panel()
        self._root.after(30_000, self._refresh_feed_ages)

    # ---------------------------------------------------------- tuning panel

    def _entry(self, parent: tk.Widget, width: int) -> tk.Entry:
        """Settings-panel input: flat and inset (one step darker than the
        card it sits on), with a hairline border that turns green while
        focused."""
        return tk.Entry(
            parent,
            width=width,
            bg=BG,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            font=self._font("mono", 9),
            highlightthickness=1,
            highlightbackground=HAIR,
            highlightcolor=GOOD,
        )

    def _open_tuning(self) -> None:
        """⚙ panel: every setting, in five tabs of titled cards.

        Alerts       when to alert (alert + jackpot bars, one table), tiers, sounds
        Travel       hotkeys, auto travel & buy, shop marker
        Map scoring  running cost, failure risks, deadly pairings, difficulty rules
        Searches     live-search presets, fast Chrome, reward price pins
        General      window (always on top, alert pop-up), files

        The search box looks through every tab at once: matching rows show
        in their cards, each card titled with the tab it lives on. Every
        edit applies and saves by itself (see collect); there is no Apply
        or Save button. The tab last looked at is remembered for the
        session."""
        if self._tune_window is not None and self._tune_window.winfo_exists():
            self._tune_window.lift()
            return
        win = tk.Toplevel(self._root)
        self._tune_window = win
        win.title("Settings")
        win.configure(bg=BG)
        win.attributes("-topmost", self._always_on_top)
        win.geometry("+460+40")

        # ---- pinned header: search box, tab bar and the save/error note.
        # All stay in view however far a long tab is scrolled.
        top = tk.Frame(win, bg=STRIP)
        top.pack(side="top", fill="x")
        search_row = tk.Frame(top, bg=STRIP)
        search_row.pack(fill="x", padx=12, pady=(10, 2))
        tk.Label(
            search_row,
            text=self._glyph["search"],
            bg=STRIP,
            fg=DIM,
            font=self._font("icon", 10),
        ).pack(side="left", padx=(0, 6))
        search_var = tk.StringVar()
        search_e = tk.Entry(
            search_row,
            textvariable=search_var,
            bg=SURFACE,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            font=self._font("ui", 10),
            highlightthickness=1,
            highlightbackground=HAIR,
            highlightcolor=GOOD,
        )
        search_e.pack(side="left", fill="x", expand=True, ipady=3)
        clear_btn = tk.Label(
            search_row, text="✕", bg=STRIP, fg=FAINT, font=self._font("ui", 10), cursor="hand2"
        )
        clear_btn.pack(side="left", padx=(6, 0))
        clear_btn.bind("<Button-1>", lambda e: (search_var.set(""), search_e.focus_set()))
        tab_bar = tk.Frame(top, bg=STRIP)
        tab_bar.pack(fill="x", padx=8, pady=(6, 0))
        # the save / error note sits at the right end of the tab bar, in view
        # of whatever is being edited and costing no row of its own
        note = tk.Label(
            tab_bar,
            text="",
            bg=STRIP,
            fg=DIM,
            font=self._font("ui", 9),
            anchor="e",
            justify="right",
            wraplength=190,
        )
        note.pack(side="right", padx=(8, 4))
        tk.Frame(win, bg=HAIR, height=1).pack(side="top", fill="x")

        # ---- scrollable body: the cards of the tab on show. Only a long
        # tab (Map scoring) needs the scrollbar, so it shows only then.
        canvas = tk.Canvas(win, bg=BG, highlightthickness=0, width=440, height=560)
        scrollbar = tk.Scrollbar(win, orient="vertical", command=canvas.yview)
        body = tk.Frame(canvas, bg=BG)
        body_id = canvas.create_window((0, 0), window=body, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)

        def fit_scrollbar(_event=None) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))
            needed = body.winfo_reqheight() > canvas.winfo_height() > 1
            if needed and not scrollbar.winfo_manager():
                scrollbar.pack(side="right", fill="y", before=canvas)
            elif not needed and scrollbar.winfo_manager():
                scrollbar.pack_forget()
                canvas.yview_moveto(0)

        body.bind("<Configure>", fit_scrollbar)
        canvas.bind(
            "<Configure>",
            lambda e: (canvas.itemconfigure(body_id, width=e.width), fit_scrollbar()),
        )

        def wheel(e) -> None:
            if scrollbar.winfo_manager():
                canvas.yview_scroll(int(-e.delta / 120), "units")

        win.bind("<MouseWheel>", wheel)

        sc = self._scoring_config
        entries: dict[str, tk.Entry] = {}

        # Every card registers itself here so tabs and search can show and
        # hide it: {"name", "title" (casefolded), "tab", "card", "title_label",
        # "head": [...], "rows": [(search text, [widgets])], "captions": [...],
        # "next_row"}. grid_remove() remembers each widget's grid options,
        # so hidden rows come back exactly where they were.
        sections: list[dict] = []
        tab_cursor = [""]

        def tab(name: str) -> None:
            tab_cursor[0] = name

        def heading(title: str, column_title: str = "") -> None:
            card = tk.Frame(body, bg=SURFACE, highlightthickness=1, highlightbackground=HAIR)
            card.columnconfigure(0, weight=1)
            name = tk.Label(
                card, text=title, bg=SURFACE, fg=FG, font=self._font("semi", 10), anchor="w"
            )
            name.grid(row=0, column=0, sticky="w", padx=12, pady=(10, 6))
            head = [name]
            if column_title:
                col = tk.Label(
                    card, text=column_title, bg=SURFACE, fg=FAINT, font=self._font("ui", 8)
                )
                col.grid(row=0, column=1, columnspan=2, sticky="w", padx=(2, 12), pady=(10, 6))
                head.append(col)
            sections.append(
                {
                    "name": title,
                    "title": title.casefold(),
                    "tab": tab_cursor[0],
                    "card": card,
                    "title_label": name,
                    "head": head,
                    "rows": [],
                    "captions": [],
                    "next_row": 1,
                }
            )

        def next_row() -> tuple[tk.Frame, int]:
            section = sections[-1]
            r = section["next_row"]
            section["next_row"] += 1
            return section["card"], r

        def row_label(card: tk.Frame, r: int, text: str, hint: str = "") -> tk.Label:
            """A row's name in column 0. `hint` becomes a hover tooltip on
            it, marked with a trailing ⓘ."""
            name = tk.Label(
                card,
                text=f"{text} ⓘ" if hint else text,
                bg=SURFACE,
                fg=DIM,
                font=self._font("ui", 9),
                anchor="w",
                cursor="question_arrow" if hint else "",
            )
            name.grid(row=r, column=0, sticky="w", padx=(12, 6), pady=2)
            if hint:
                self._bind_tooltip(name, ((hint, "", "none"),))
            return name

        def field(
            label: str, value: str, width: int = 7, hint: str = "", search: str = ""
        ) -> tk.Entry:
            """One label + entry row in the current card. The hint and any
            extra `search` words are searched too."""
            card, r = next_row()
            name = row_label(card, r, label, hint)
            entry = self._entry(card, width)
            entry.insert(0, value)
            entry.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
            sections[-1]["rows"].append((f"{label} {hint} {search}".casefold(), [name, entry]))
            return entry

        def button_row(label: str, text: str, hint: str, search: str, on_click) -> tk.Label:
            """A label + flat button row (opens something, nothing to type)."""
            card, r = next_row()
            name = row_label(card, r, label, hint)
            btn = tk.Label(
                card, text=text, bg=BOX, fg=FG, font=self._font("ui", 9), padx=8, cursor="hand2"
            )
            btn.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
            btn.bind("<Button-1>", lambda e: on_click())
            sections[-1]["rows"].append((f"{label} {hint} {search}".casefold(), [name, btn]))
            return btn

        def caption(text: str) -> None:
            card, r = next_row()
            label = tk.Label(
                card,
                text=text,
                bg=SURFACE,
                fg=FAINT,
                font=self._font("ui", 8),
                anchor="w",
                justify="left",
                wraplength=390,
            )
            label.grid(row=r, column=0, columnspan=3, sticky="w", padx=12, pady=(4, 2))
            sections[-1]["captions"].append(label)

        def end_card() -> None:
            """Bottom padding: a card's last row should not touch its edge."""
            card, r = next_row()
            tk.Frame(card, bg=SURFACE, height=8).grid(row=r, column=0)

        # ================================================== tab: Alerts
        tab("Alerts")
        # One table: a listing alerts when its EV AND its SCORE clear the
        # Alert row; each jackpot tier is the same two bars, set higher
        heading("When to alert")
        card, r = next_row()
        bars_head = []
        for c, text in ((1, "EV ≥"), (2, "SCORE ≥")):
            lbl = tk.Label(card, text=text, bg=SURFACE, fg=FAINT, font=self._font("ui", 8))
            lbl.grid(row=r, column=c, sticky="w", padx=(2, 12 if c == 2 else 6))
            bars_head.append(lbl)
        sections[-1]["head"].extend(bars_head)

        def tier_row(label: str, hint: str, net: float, yld: float, search: str):
            card, r = next_row()
            name = row_label(card, r, label, hint)
            net_e = self._entry(card, 6)
            net_e.insert(0, _fmt(net))
            net_e.grid(row=r, column=1, padx=(2, 6), pady=2, sticky="w")
            yld_e = self._entry(card, 6)
            yld_e.insert(0, _fmt(yld))
            yld_e.grid(row=r, column=2, padx=(0, 12), pady=2, sticky="w")
            sections[-1]["rows"].append(
                (f"{label} {hint} {search} ev score net yield".casefold(), [name, net_e, yld_e])
            )
            return net_e, yld_e

        min_net_e, thr_e = tier_row(
            "Alert",
            "A listing alerts when its EV AND its SCORE clear these.\n"
            "EV: divines it is expected to make (0 = score alone decides).\n"
            "SCORE: EV per 100 difficulty, so a 200-difficulty map needs\n"
            "twice the EV of a 100 one. The highest score is what the\n"
            "hotkey travels to.",
            self._current_min_net,
            self._current_threshold,
            "alert threshold min_net min_yield profit expected value",
        )
        jp_net_e, jp_yield_e = tier_row(
            "Jackpot",
            "A listing is a JACKPOT when its EV AND its score both\n"
            "clear these bars: it gets a magenta banner and frame and\n"
            "becomes the hotkey's top pick.",
            self._jackpot_net,
            self._jackpot_yield,
            "jackpot",
        )
        sjp_net_e, sjp_yield_e = tier_row(
            "Super jackpot",
            "The tier above: a jackpot that ALSO clears these bars gets a\n"
            "gold banner and frame, its own alarm sound, and outranks a jackpot.",
            self._super_net,
            self._super_yield,
            "super jackpot",
        )
        mjp_net_e, mjp_yield_e = tier_row(
            "Super mega jackpot",
            "The top tier: a super jackpot that ALSO clears these bars gets\n"
            "a cyan banner and frame, its own bigger fanfare, and outranks\n"
            "every other alert.",
            self._mega_net,
            self._mega_yield,
            "super mega jackpot",
        )
        void_e = field(
            "Void maps: alert at EV ≥",
            _fmt(self._current_void_min_net),
            hint="A map with the VOID mod (dying sends you to the Void and\n"
            "deletes the character) must also make at least this many\n"
            "divines of EV to alert. 0 = the same bars as any other map.",
            search="void min_net threshold sent to the void",
        )
        caption("Each tier needs both bars (e.g. +80d EV at score 144).")
        end_card()

        # Which tiers alert at all: one toggle per tier, saved at once
        heading("Alert tiers")
        tier_btns: dict[str, tk.Label] = {}
        tiers_hint = (
            "Switch a tier off and its listings stop alerting: no alert\n"
            "card, sound, pop-up or hotkey. They still show greyed out\n"
            "with [off] in Recent listings, where a click still travels.\n"
            "Live searches outside Valdo always alert."
        )

        def show_tiers() -> None:
            for tier, btn in tier_btns.items():
                on = tier not in self._muted_tiers
                btn.config(fg=GOOD if on else DIM, bg=BOX)
                btn.config(text=("☑ " if on else "☐ ") + TIER_NAMES[tier])

        def toggle_tier(tier: str) -> None:
            muted = set(self._muted_tiers) ^ {tier}
            self._muted_tiers = tuple(t for t in ALERT_TIERS if t in muted)
            show_tiers()
            event("muted_tiers_changed", tiers=list(self._muted_tiers))
            if self._on_muted_tiers is not None:
                self._on_muted_tiers(self._muted_tiers)
            collect(save=True)

        card, r = next_row()
        tiers_name = row_label(card, r, "Alert for", tiers_hint)
        tiers_box = tk.Frame(card, bg=SURFACE)
        tiers_box.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
        for i, tier in enumerate(ALERT_TIERS):
            btn = tk.Label(tiers_box, bg=BOX, font=self._font("ui", 9), padx=6, cursor="hand2")
            btn.grid(row=i // 2, column=i % 2, padx=(0, 4), pady=(0, 3), sticky="w")
            btn.bind("<Button-1>", lambda e, t=tier: toggle_tier(t))
            tier_btns[tier] = btn
        show_tiers()
        self._tier_toggles = (tier_btns, toggle_tier)  # for tests
        sections[-1]["rows"].append(
            (
                f"alert for tiers {tiers_hint} mute off normal jackpot super mega".casefold(),
                [tiers_name, tiers_box],
            )
        )
        end_card()

        # Sounds: what an alert plays, and a preview of each jackpot fanfare
        heading("Sounds")
        vol_e = field("Alert volume (0 - 1)", _fmt(self._volume), search="sound")
        # three choices, picked by click: applies + saves at once and plays
        # the pick so it can be heard (a click on the current one replays it)
        card, r = next_row()
        style_hint = (
            "What every alert plays (unless you set a .wav of your own):\n"
            "Short - crisp 0.1-0.2s blips.\n"
            "Soft jingle - gentle 0.35-0.4s chimes.\n"
            "Windows - the longer Windows sounds (1.4-4s).\n"
            "Jackpots play their own ~1s fanfare in each: bright in\n"
            "Short, rung as chimes in Soft jingle, the Windows alarm\n"
            "in Windows (the buttons below play them).\n"
            "Each kind (Valdo, other search, jackpot, super, super mega)\n"
            "still sounds"
            "different. Click one to hear it."
        )
        style_name = row_label(card, r, "Alert sounds", style_hint)
        style_box = tk.Frame(card, bg=SURFACE)
        style_box.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
        style_btns: dict[str, tk.Label] = {}

        # the jackpot preview buttons, labelled with what they will play
        jackpot_btns: dict[str, tk.Label] = {}

        def show_style() -> None:
            for style, btn in style_btns.items():
                on = style == self._sound_style
                btn.config(bg=GOOD if on else BOX, fg=BG if on else DIM)
            for kind, btn in jackpot_btns.items():
                btn.config(text=f"▶ {self._jackpot_sound_name(kind)}")

        def pick_style(style: str) -> None:
            changed = style != self._sound_style
            self._sound_style = style
            show_style()
            if changed:
                event("sound_style_changed", style=style)
                collect(save=True)
            self._play_sound("valdo")  # hear it

        for style, text in SOUND_STYLE_LABELS.items():
            btn = tk.Label(style_box, text=text, font=self._font("ui", 9), padx=8, cursor="hand2")
            btn.pack(side="left", padx=(0, 4))
            btn.bind("<Button-1>", lambda e, s=style: pick_style(s))
            style_btns[style] = btn
        show_style()
        self._style_pick = pick_style  # for tests
        # the jackpot fanfares are otherwise only heard when one hits; each
        # button names what it plays, which follows the Alert sounds choice
        jackpot_btns["jackpot"] = button_row(
            "Jackpot sound",
            "",
            "Plays what a jackpot plays in the Alert sounds style\npicked above, at your volume.",
            "jackpot fanfare sound preview",
            lambda: self._play_sound("jackpot"),
        )
        jackpot_btns["super"] = button_row(
            "Super jackpot sound",
            "",
            "Plays what a super jackpot plays in the Alert sounds\n"
            "style picked above, at your volume.",
            "super jackpot fanfare sound preview",
            lambda: self._play_sound("super"),
        )
        jackpot_btns["mega"] = button_row(
            "Super mega jackpot sound",
            "",
            "Plays what a super mega jackpot plays in the Alert sounds\n"
            "style picked above, at your volume.",
            "super mega jackpot fanfare sound preview",
            lambda: self._play_sound("mega"),
        )
        show_style()
        self._jackpot_btns = jackpot_btns  # for tests
        sections[-1]["rows"].append(
            (
                f"alert sounds {style_hint} jingle chime blip sound style".casefold(),
                [style_name, style_box],
            )
        )
        end_card()

        # ================================================== tab: Travel
        tab("Travel")
        heading("Hotkeys")
        combo_e = field(
            "Hotkey combo",
            self._current_combo,
            width=16,
            hint="A key or combo (f5, ctrl+t), or a mouse button:\n"
            "mouse3 (middle), mouse4 / mouse5 (side buttons).",
            search="key travel mouse button side",
        )
        second_e = field(
            "Second hotkey",
            self._second_combo,
            width=16,
            hint="Another key that does exactly what the hotkey does:\n"
            "one press, one travel. A mouse button works too\n"
            "(mouse3, mouse4, mouse5). Empty = none.",
            search="key travel teleport secondary alternate extra mouse button side",
        )
        self._hotkey_fields = (combo_e, second_e)  # for tests
        # a toggle, not a typed value: applies and saves on click
        raise_state = [self._raise_on_hotkey]
        card, r = next_row()
        raise_hint = (
            "Every hotkey press also brings this window to the front.\n"
            "If minimized, only a press with a live alert restores it.\n"
            "The game keeps the keyboard."
        )
        raise_name = row_label(card, r, "Bring overlay to front on press", raise_hint)
        raise_btn = tk.Label(card, bg=BOX, font=self._font("ui", 9), padx=8, cursor="hand2")

        def show_raise() -> None:
            on = raise_state[0]
            raise_btn.config(text="☑ On" if on else "☐ Off", fg=GOOD if on else DIM)

        def toggle_raise(_event=None) -> None:
            raise_state[0] = not raise_state[0]
            show_raise()
            collect(save=True)

        show_raise()
        raise_btn.bind("<Button-1>", toggle_raise)
        raise_btn.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
        self._raise_toggle = (raise_btn, toggle_raise)  # for tests
        sections[-1]["rows"].append(
            (
                f"bring overlay to front on press {raise_hint} raise window focus".casefold(),
                [raise_name, raise_btn],
            )
        )
        end_card()

        # Opt-in automation: travel by itself, and optionally click the item
        # at Faustus. Off by default; the app's normal posture stays one user
        # input = one server action.
        heading("Auto travel & buy")
        card, r = next_row()
        auto_hint = (
            "Opt-in automation, off by default. This is the master switch:\n"
            "while it is off nothing travels by itself, even with tiers ticked.\n"
            "Ticking a tier or turning Buy on below also turns it on."
        )
        auto_name = row_label(card, r, "Enable auto travel (master)", auto_hint)
        auto_btn = tk.Label(card, bg=BOX, font=self._font("ui", 9), padx=8, cursor="hand2")

        def show_auto_toggle() -> None:
            on = self._auto.enabled
            auto_btn.config(text="☑ On" if on else "☐ Off", fg=GOOD if on else DIM)
            auto_status.config(
                text=(
                    "ON: matching alerts travel without a key press."
                    if on
                    else "OFF: nothing travels by itself. Turn this on "
                    "(or tick a tier / Buy below)."
                ),
                fg=GOOD if on else BAD,
            )

        def toggle_auto(_event=None) -> None:
            self._auto = replace(self._auto, enabled=not self._auto.enabled)
            show_auto_toggle()
            collect(save=True)

        auto_btn.bind("<Button-1>", toggle_auto)
        auto_btn.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
        self._auto_toggle = (auto_btn, toggle_auto)  # for tests
        self._refresh_auto_panel = lambda: show_auto_toggle()  # the strip button
        sections[-1]["rows"].append(
            (
                f"auto travel {auto_hint} automation automatic master switch".casefold(),
                [auto_name, auto_btn],
            )
        )
        card, r = next_row()
        auto_status = tk.Label(
            card,
            text="",
            bg=SURFACE,
            font=self._font("ui", 8),
            anchor="w",
            justify="left",
        )
        auto_status.grid(row=r, column=0, columnspan=3, sticky="w", padx=12, pady=(0, 2))
        sections[-1]["rows"].append(("auto travel status off on", [auto_status]))
        show_auto_toggle()
        auto_tier_btns: dict[str, tk.Label] = {}
        auto_tiers_hint = (
            "Tiers that auto-travel even when the EV bar below is not met.\n"
            "Ticking none leaves the EV bar in sole charge."
        )

        def show_auto_tiers() -> None:
            for tier, btn in auto_tier_btns.items():
                on = tier in self._auto.tiers
                btn.config(text=("☑ " if on else "☐ ") + TIER_NAMES[tier], fg=GOOD if on else DIM)

        def toggle_auto_tier(tier: str) -> None:
            before = set(self._auto.tiers)
            tiers = before ^ {tier}
            self._auto = replace(self._auto, tiers=tuple(t for t in ALERT_TIERS if t in tiers))
            if tiers - before and not self._auto.enabled:
                # ticking a tier is a request to use it
                self._auto = replace(self._auto, enabled=True)
                show_auto_toggle()
            show_auto_tiers()
            collect(save=True)

        card, r = next_row()
        auto_tiers_name = row_label(card, r, "Auto travel tiers", auto_tiers_hint)
        auto_tiers_box = tk.Frame(card, bg=SURFACE)
        auto_tiers_box.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
        for i, tier in enumerate(ALERT_TIERS):
            btn = tk.Label(auto_tiers_box, bg=BOX, font=self._font("ui", 9), padx=6, cursor="hand2")
            btn.grid(row=i // 2, column=i % 2, padx=(0, 4), pady=(0, 3), sticky="w")
            btn.bind("<Button-1>", lambda e, t=tier: toggle_auto_tier(t))
            auto_tier_btns[tier] = btn
        show_auto_tiers()
        self._auto_tier_toggles = (auto_tier_btns, toggle_auto_tier)  # for tests
        sections[-1]["rows"].append(
            (
                f"auto travel tiers {auto_tiers_hint} normal jackpot super mega".casefold(),
                [auto_tiers_name, auto_tiers_box],
            )
        )
        auto_min_ev_e = field(
            "Auto travel at EV ≥",
            _fmt(self._auto.min_ev),
            hint="Divines. 0 turns the EV rule off, leaving the ticked tiers\n"
            "in charge. An alert matching EITHER rule travels by itself.",
            search="auto travel ev threshold automatic minimum",
        )
        auto_cooldown_e = field(
            "Auto travel cooldown (s)",
            _fmt(self._auto.cooldown_s),
            hint="At most one automatic travel per this many seconds, however\n"
            "many listings arrive. A safety brake, not a queue.",
            search="auto travel cooldown rate limit automatic",
        )
        auto_afk_e = field(
            "Turn off after N unattended",
            str(self._auto.max_unattended),
            hint="AFK brake: after this many automatic travels with no\n"
            "keyboard or mouse input from you, auto travel turns itself\n"
            "off (AUTO OFF). The last one's purchase still finishes.\n"
            "0 = never.",
            search="auto travel afk idle unattended brake turn off stop jumps",
        )
        auto_buy_state = [self._auto.buy]
        card, r = next_row()
        auto_buy_hint = (
            "After an automatic travel, Ctrl+left-click the item's cell in\n"
            "Faustus' Merchant window. It repeats every interval for the\n"
            "configured time, then types /hideout. Uses the Shop marker's\n"
            "calibrated grid and needs PoE's client log."
        )
        auto_buy_name = row_label(card, r, "Buy at Faustus after auto travel", auto_buy_hint)
        auto_buy_btn = tk.Label(card, bg=BOX, font=self._font("ui", 9), padx=8, cursor="hand2")

        def show_auto_buy_toggle() -> None:
            on = auto_buy_state[0]
            auto_buy_btn.config(text="☑ On" if on else "☐ Off", fg=GOOD if on else DIM)

        def toggle_auto_buy(_event=None) -> None:
            auto_buy_state[0] = not auto_buy_state[0]
            if auto_buy_state[0] and not self._auto.enabled:
                self._auto = replace(self._auto, enabled=True)  # buying implies travelling
                show_auto_toggle()
            show_auto_buy_toggle()
            collect(save=True)

        show_auto_buy_toggle()
        auto_buy_btn.bind("<Button-1>", toggle_auto_buy)
        auto_buy_btn.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
        self._auto_buy_toggle = (auto_buy_btn, toggle_auto_buy)  # for tests
        sections[-1]["rows"].append(
            (
                f"buy at faustus after auto travel {auto_buy_hint} purchase".casefold(),
                [auto_buy_name, auto_buy_btn],
            )
        )
        auto_buy_delay_e = field(
            "Auto buy delay (s)",
            _fmt(self._auto.buy_delay_s),
            hint="Wait after the hideout starts loading before clicking its\n"
            "cell. The loading screen is about a second; 0 is treated as 1.5.\n"
            "3 (the default) is safer.",
            search="auto buy delay purchase hideout loading",
        )
        auto_buy_interval_e = field(
            "Auto buy click interval (s)",
            _fmt(self._auto.buy_click_interval_s),
            hint="How often the Ctrl+left click repeats while buying.\n"
            "0.5 = twice a second. Minimum 0.1.",
            search="auto buy click interval spam repeat frequency",
        )
        auto_return_after_e = field(
            "Return to hideout after (s)",
            _fmt(self._auto.return_after_s),
            hint="Counted from the FIRST click: keep clicking this long, then\n"
            "type /hideout. 0 = one click and no return.",
            search="auto return hideout /hideout seconds",
        )
        caption(
            "Opt-in automation: it can travel, spam Ctrl+click and type\n"
            "/hideout in the game without you. All of it is off by default."
        )
        end_card()

        # In-game shop marker: its own file (shop_overlay.yaml) and its own
        # saves, so a calibration never waits on the rest of the panel
        heading("Shop marker (in game)")
        card, r = next_row()
        shop_hint = (
            "After a travel lands, outline the item's cell over the game\n"
            "as the seller's hideout loads, so you can click it in Faustus'\n"
            "Merchant window at once. Draw-only: it never clicks for you.\n"
            "Needs windowed or borderless fullscreen PoE."
        )
        shop_name = row_label(card, r, "Mark the item in Faustus' shop", shop_hint)
        shop_btn = tk.Label(card, bg=BOX, font=self._font("ui", 9), padx=8, cursor="hand2")

        def show_shop_toggle() -> None:
            on = self._shop_enabled
            shop_btn.config(text="☑ On" if on else "☐ Off", fg=GOOD if on else DIM)

        def toggle_shop(_event=None) -> None:
            self._set_shop_enabled(not self._shop_enabled)
            show_shop_toggle()

        show_shop_toggle()
        shop_btn.bind("<Button-1>", toggle_shop)
        shop_btn.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
        self._shop_toggle = (shop_btn, toggle_shop)  # for tests
        sections[-1]["rows"].append(
            (
                f"mark the item in faustus' shop {shop_hint} merchant overlay".casefold(),
                [shop_name, shop_btn],
            )
        )
        card, r = next_row()
        panel_hint = (
            "With the marker, the map's alert card and mods show right\n"
            "of the Merchant window from the loading screen on, so you\n"
            "can read them before you buy. Clicking the item's box (the\n"
            "purchase) closes the boxes and the panel."
        )
        panel_name = row_label(card, r, "Show the map's mods beside the shop", panel_hint)
        panel_btn = tk.Label(card, bg=BOX, font=self._font("ui", 9), padx=8, cursor="hand2")

        def show_panel_toggle() -> None:
            on = self._shop_panel
            panel_btn.config(text="☑ On" if on else "☐ Off", fg=GOOD if on else DIM)

        def toggle_panel(_event=None) -> None:
            self._set_shop_panel(not self._shop_panel)
            show_panel_toggle()

        show_panel_toggle()
        panel_btn.bind("<Button-1>", toggle_panel)
        panel_btn.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
        self._shop_panel_toggle = (panel_btn, toggle_panel)  # for tests
        sections[-1]["rows"].append(
            (
                f"show the map's mods beside the shop {panel_hint} panel overlay".casefold(),
                [panel_name, panel_btn],
            )
        )
        button_row(
            "Line it up with your game",
            "Calibrate…",
            "Open a Merchant window in game first (Faustus in any\n"
            "seller's hideout), then click its grid's top-left and\n"
            "bottom-right corners. Enter saves.",
            "calibrate shop grid corners resolution",
            lambda: self._shop_say(**self._shop_calibrate()),
        )
        button_row(
            "Check it",
            f"Show grid {SHOP_TEST_S:.0f}s",
            "Draws the grid over the game; with a Merchant window open\n"
            "its lines should sit on the shop's cell lines.",
            "test shop grid",
            lambda: self._shop_say(**self._shop_test()),
        )
        g = self._shop_grid or DEFAULT_GRID
        grid_hint = (
            "The Merchant grid's outer edge in game pixels, measured\n"
            "at the resolution below; other resolutions scale from it.\n"
            "Calibrate fills these in."
        )
        self._shop_fields = {
            "left": field("Grid left (px)", _fmt(g.left), hint=grid_hint, search="shop"),
            "top": field("Grid top (px)", _fmt(g.top), search="shop grid"),
            "size": field("Grid size (px)", _fmt(g.size), search="shop grid width"),
            "at": field(
                "Measured at (W x H)",
                f"{g.width}x{g.height}",
                width=10,
                search="shop grid resolution",
            ),
        }

        def reset_shop() -> None:
            self._shop_grid = None
            self._save_shop()
            self._fill_shop_fields()
            self._shop_say("Back to the default grid ✓", GOOD)

        button_row(
            "Default grid", "Reset", "Forget the calibration.", "shop reset default", reset_shop
        )
        card, r = next_row()
        self._shop_note = tk.Label(
            card,
            text=self._shop_status_text(),
            bg=SURFACE,
            fg=DIM,
            font=self._font("ui", 8),
            anchor="w",
            justify="left",
            wraplength=390,
        )
        self._shop_note.grid(row=r, column=0, columnspan=3, sticky="w", padx=12, pady=(4, 2))
        sections[-1]["rows"].append(("shop marker log status", [self._shop_note]))
        shop_pending: list[str] = []

        def schedule_shop_save(_event=None) -> None:
            if shop_pending:
                win.after_cancel(shop_pending.pop())
            shop_pending.append(
                win.after(600, lambda: win.winfo_exists() and self._shop_fields_changed())
            )

        for box in self._shop_fields.values():
            box.bind("<KeyRelease>", schedule_shop_save)
        end_card()

        # ================================================== tab: Map scoring
        tab("Map scoring")
        # What running a map costs: taken off every listing before EV
        heading("Costs")
        flat_e = field(
            "Running cost (div)",
            _fmt(self._current_running_cost),
            hint="Taken off every listing BEFORE EV and Score are computed: it\n"
            "accounts for loss on selling and the time spent running the map.\n"
            "Recommended value is 1.",
        )
        end_card()

        # Failure risks, in percent. A failed map loses what you paid, so
        # these turn net into an expected value.
        risk_entries: dict[str, tk.Entry] = {}
        if sc.risks:
            heading("Failure risks", "Fail %")
            caption(
                "Chance the map fails, losing what you paid for it:\n"
                "EV = (1 − fail) × market − price − running cost.\n"
                "100 = never worth buying; 0 = ignore the risk."
            )
            for risk in sc.risks:
                risk_entries[risk.label] = field(
                    risk.label, _fmt(round(risk.fail_chance * 100, 2)), hint=risk.note
                )
            end_card()

        # Deadly pairings: separate dict from the rules, so a pairing named
        # like a rule cannot clobber it
        pair_entries: dict[str, tk.Entry] = {}
        if sc.pairings:
            heading("Deadly pairings", "×")
            caption("Mods that are far worse together than apart.")
            for pairing in sc.pairings:
                pair_entries[pairing.label] = field(
                    pairing.label, _fmt(pairing.multiplier), hint=pairing.note
                )
            end_card()

        # Difficulty. Rules split into two exclusive groups: a rule either
        # raises the base difficulty (min_base) or multiplies the final
        # score, never both. Warning-only rules have no number to tune and
        # are not listed. Alphabetical: there are dozens of them.
        def by_name(rule):
            return rule.label.casefold()

        base_rules = sorted((r for r in sc.rules if r.min_base is not None), key=by_name)
        mult_rules = sorted((r for r in sc.rules if r.multiplier is not None), key=by_name)

        def rule_rows(rules, values) -> None:
            for rule, value in zip(rules, values, strict=True):
                entries[rule.label] = field(rule.label, value)

        # base_default belongs here: it is the same kind of number as every
        # min_base, and they combine as max(base_default, matched min_bases).
        heading("Base difficulty", "Base")
        caption("The highest base wins; multipliers then scale it.")
        base_e = field("Clean map (no mods)", _fmt(sc.base_default), search="base_default")
        rule_rows(base_rules, [_fmt(r.min_base) for r in base_rules])
        end_card()

        heading("Difficulty multipliers", "×")
        rule_rows(mult_rules, [_fmt(r.multiplier) for r in mult_rules])
        end_card()

        # ================================================== tab: Searches
        tab("Searches")
        # a preset's button opens its tabs right away (nothing to save)
        heading("Live searches")
        for preset in presets.PRESETS:
            names = ", ".join(_display_name(x) for x in preset.rewards)
            button_row(
                preset.name,
                f"Open {len(preset.searches)} tabs",
                f"{preset.blurb}: {names}",
                "preset live search tabs",
                lambda p=preset: note.config(text=self._open_preset(p), fg=GOOD),
            )
        # Dedicated Chrome profile with anti-throttling flags: the biggest
        # controllable part of a hidden live-search tab's delay.
        fast_state = [self._fast_chrome]
        card, r = next_row()
        fast_hint = (
            "Open links and live searches in a dedicated Chrome profile\n"
            "launched with anti-throttling flags. Hidden trade tabs then fetch\n"
            "at full speed, which lowers the push-to-fetch part of the\n"
            "latency. The separate profile needs Tampermonkey and the trade\n"
            "login set up once; it opens the next time a link is clicked."
        )
        fast_name = row_label(card, r, "Fast Chrome (separate profile)", fast_hint)
        fast_btn = tk.Label(card, bg=BOX, font=self._font("ui", 9), padx=8, cursor="hand2")

        def show_fast() -> None:
            on = fast_state[0]
            fast_btn.config(text="☑ On" if on else "☐ Off", fg=GOOD if on else DIM)

        def toggle_fast(_event=None) -> None:
            fast_state[0] = not fast_state[0]
            show_fast()
            collect(save=True)

        show_fast()
        fast_btn.bind("<Button-1>", toggle_fast)
        fast_btn.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
        self._fast_toggle = (fast_btn, toggle_fast)  # for tests
        sections[-1]["rows"].append(
            (
                f"fast chrome {fast_hint} browser profile latency flags".casefold(),
                [fast_name, fast_btn],
            )
        )
        caption("Opens them in Chrome. Searches already open are skipped.")
        end_card()

        # Reward prices. A reference price is occasionally just wrong - a
        # thin unid market, a reward whose listings the average lands badly
        # on - and every figure downstream inherits the error, so the user
        # can pin the price they know is right. Session-only on purpose: an
        # old correction outliving the market that justified it would be
        # worse than the original error.
        self._price_entries = {}
        self._price_labels = {}
        heading("Reward prices", "Divine")
        caption("Fix a wrong reference price. Blank = automatic.\nNot saved: cleared on restart.")

        def price_row(entry) -> None:
            card, r = next_row()
            name = row_label(card, r, self._price_editor_text(entry))
            box = self._entry(card, 7)
            box.insert(0, _fmt(self._price_overrides.get(entry.reward)))
            box.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
            sections[-1]["rows"].append(
                (f"{_display_name(entry.reward)} price pin".casefold(), [name, box])
            )
            self._price_entries[entry.reward] = box
            self._price_labels[entry.reward] = name

        if self._reward_prices:
            for entry in self._reward_prices:
                price_row(entry)
        else:
            caption("No live searches connected yet.")
        end_card()

        # ================================================== tab: General
        tab("General")
        # Window: how this window behaves next to the game, and the alert
        # pop-up for running it minimized
        heading("Window")
        # a toggle, not a typed value: applies and saves on click
        top_state = [self._always_on_top]
        card, r = next_row()
        top_hint = (
            "On: this window stays above every other window, the\n"
            "game included. Off: clicking the game or any other\n"
            "window puts it behind. An alert pop-up or the hotkey\n"
            "still brings it forward, without taking the keyboard."
        )
        top_name = row_label(card, r, "Always on top", top_hint)
        top_btn = tk.Label(card, bg=BOX, font=self._font("ui", 9), padx=8, cursor="hand2")

        def show_top() -> None:
            on = top_state[0]
            top_btn.config(text="☑ On" if on else "☐ Off", fg=GOOD if on else DIM)

        def toggle_top(_event=None) -> None:
            top_state[0] = not top_state[0]
            show_top()
            collect(save=True)

        show_top()
        top_btn.bind("<Button-1>", toggle_top)
        top_btn.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
        self._top_toggle = (top_btn, toggle_top)  # for tests
        sections[-1]["rows"].append(
            (
                f"always on top {top_hint} window behind topmost front".casefold(),
                [top_name, top_btn],
            )
        )
        # Alert pop-up: for running this window minimized
        popup_state = [self._popup_enabled]
        card, r = next_row()
        popup_hint = (
            "While this window is minimized, an alert brings it back\n"
            "showing only the alert card, see-through, without taking\n"
            "the keyboard from the game. The teleport hotkey opens the\n"
            "whole window; the close key below minimizes it again."
        )
        popup_name = row_label(card, r, "Pop up on alert when minimized", popup_hint)
        popup_btn = tk.Label(card, bg=BOX, font=self._font("ui", 9), padx=8, cursor="hand2")

        def show_popup_toggle() -> None:
            on = popup_state[0]
            popup_btn.config(text="☑ On" if on else "☐ Off", fg=GOOD if on else DIM)

        def toggle_popup(_event=None) -> None:
            popup_state[0] = not popup_state[0]
            show_popup_toggle()
            collect(save=True)

        show_popup_toggle()
        popup_btn.bind("<Button-1>", toggle_popup)
        popup_btn.grid(row=r, column=1, columnspan=2, padx=(2, 12), pady=2, sticky="w")
        self._popup_toggle = (popup_btn, toggle_popup)  # for tests
        sections[-1]["rows"].append(
            (
                f"pop up on alert when minimized {popup_hint} popup window".casefold(),
                [popup_name, popup_btn],
            )
        )
        opacity_e = field(
            "Pop-up opacity (%)",
            _fmt(round(self._popup_opacity * 100)),
            hint=f"{POPUP_MIN_OPACITY * 100:.0f} - 100. 100 = solid. The whole window is\n"
            "solid again once the hotkey opens it.",
            search="popup transparent transparency alpha see-through",
        )
        popup_key_e = field(
            "Close pop-up key",
            self._popup_key,
            width=16,
            hint="Minimizes the pop-up when you'd rather not travel.\n"
            "Acts only while the pop-up shows, and the game still\n"
            "gets the key. A mouse button works too (mouse4).\n"
            "Empty = no key.",
            search="popup dismiss minimize hide esc escape hotkey mouse",
        )
        self._popup_fields = (opacity_e, popup_key_e)  # for tests
        end_card()

        # Files: settings, price cache and logs live in a per-user folder
        # (%LOCALAPPDATA%/ValdoSniper for the exe), out of sight - so say where
        heading("Files")
        folder = self._config.state_dir.resolve()
        button_row(
            "Settings & logs folder",
            "Open",
            f"{folder}\nYour config.yaml, saved settings, price cache and logs.",
            "files config location appdata",
            lambda: note.config(**self._open_state_folder()),
        )
        end_card()

        no_match = tk.Label(body, text="", bg=BG, fg=FAINT, font=self._font("ui", 9), anchor="w")
        bottom_pad = tk.Frame(body, bg=BG, height=12)

        # ---- tabs and search
        tab_names = list(dict.fromkeys(s["tab"] for s in sections))
        if self._settings_tab not in tab_names:
            self._settings_tab = tab_names[0]
        tab_widgets: dict[str, tuple[tk.Label, tk.Frame]] = {}

        def show_cards(query: str) -> None:
            """No query: the selected tab's cards, in full. A query: every
            card with a matching row (a query naming a card or tab shows
            all of it), each titled with its tab. Captions are help text,
            so they hide while searching."""
            for section in sections:
                section["card"].pack_forget()
            no_match.pack_forget()
            bottom_pad.pack_forget()
            shown = 0
            for section in sections:
                if query:
                    whole = query in section["title"] or query in section["tab"].casefold()
                    visible = 0
                    for text, widgets in section["rows"]:
                        show = whole or query in text
                        for widget in widgets:
                            widget.grid() if show else widget.grid_remove()
                        visible += show
                    for widget in section["captions"]:
                        widget.grid_remove()
                    if not visible:
                        continue
                    shown += visible
                    section["title_label"].config(text=f"{section['name']}   ·   {section['tab']}")
                else:
                    if section["tab"] != self._settings_tab:
                        continue
                    for _text, widgets in section["rows"]:
                        for widget in widgets:
                            widget.grid()
                    for widget in section["captions"]:
                        widget.grid()
                    section["title_label"].config(text=section["name"])
                section["card"].pack(fill="x", padx=12, pady=(10, 0))
            if query and not shown:
                no_match.config(text=f"No setting matches “{search_var.get().strip()}”.")
                no_match.pack(fill="x", padx=14, pady=12)
            bottom_pad.pack(fill="x")
            for name, (label, underline) in tab_widgets.items():
                on = not query and name == self._settings_tab
                label.config(fg=FG if on else DIM)
                underline.config(bg=GOOD if on else STRIP)
            canvas.yview_moveto(0)
            win.after_idle(fit_scrollbar)

        def select_tab(name: str) -> None:
            self._settings_tab = name
            if search_var.get():
                search_var.set("")  # the trace re-renders on the cleared query
            else:
                show_cards("")

        for name in tab_names:
            cell = tk.Frame(tab_bar, bg=STRIP)
            cell.pack(side="left")
            label = tk.Label(
                cell,
                text=name,
                bg=STRIP,
                fg=DIM,
                font=self._font("semi", 9),
                padx=10,
                pady=4,
                cursor="hand2",
            )
            label.pack()
            underline = tk.Frame(cell, bg=STRIP, height=2)
            underline.pack(fill="x", padx=6)
            for widget in (label, underline):
                widget.bind("<Button-1>", lambda e, n=name: select_tab(n))
            label.bind("<Enter>", lambda e, w=label: w.config(fg=FG), add="+")
            label.bind(
                "<Leave>",
                lambda e, w=label, n=name: w.config(
                    fg=FG if n == self._settings_tab and not search_var.get().strip() else DIM
                ),
                add="+",
            )
            tab_widgets[name] = (label, underline)
        self._settings_select = select_tab  # for tests and screenshots
        self._settings_sections = sections  # for tests

        def apply_search(*_args) -> None:
            show_cards(search_var.get().strip().casefold())

        search_var.trace_add("write", apply_search)
        search_e.bind("<Escape>", lambda e: search_var.set(""))
        show_cards("")
        # Freeze the window at its first size: a long tab's scrollbar then
        # takes its width from the cards instead of widening the window, and
        # switching tabs never makes it jump.
        win.update_idletasks()
        win.geometry(f"{win.winfo_reqwidth()}x{win.winfo_reqheight()}")
        search_e.focus_set()

        def collect(save: bool) -> None:
            from sniper.config import ModScoringConfig

            base_labels = {r.label for r in base_rules}
            mult_labels = {r.label for r in mult_rules}
            try:
                new_rules = []
                for rule in sc.rules:
                    if rule.label in base_labels:
                        new_rules.append(replace(rule, min_base=_parse(entries[rule.label].get())))
                    elif rule.label in mult_labels:
                        new_rules.append(
                            replace(rule, multiplier=_parse(entries[rule.label].get()))
                        )
                    else:  # warning-only rules pass through untouched
                        new_rules.append(rule)
                new_config = ModScoringConfig(
                    base_default=float(base_e.get()),
                    rules=tuple(new_rules),
                    pairings=tuple(
                        replace(p, multiplier=float(pair_entries[p.label].get()))
                        if p.label in pair_entries
                        else p
                        for p in sc.pairings
                    ),
                    risks=tuple(
                        replace(r, fail_chance=float(risk_entries[r.label].get()) / 100)
                        if r.label in risk_entries
                        else r
                        for r in sc.risks
                    ),
                )
                new_threshold = float(thr_e.get())
                new_min_net = float(min_net_e.get())
                new_void_min_net = float(void_e.get())
                new_flat = float(flat_e.get())
                new_volume = float(vol_e.get())
                new_jp_net = float(jp_net_e.get())
                new_jp_yield = float(jp_yield_e.get())
                new_sjp_net = float(sjp_net_e.get())
                new_sjp_yield = float(sjp_yield_e.get())
                new_mjp_net = float(mjp_net_e.get())
                new_mjp_yield = float(mjp_yield_e.get())
                new_opacity = float(opacity_e.get()) / 100
                new_auto_min_ev = float(auto_min_ev_e.get())
                new_auto_cooldown = float(auto_cooldown_e.get())
                new_auto_buy_delay = float(auto_buy_delay_e.get())
                new_auto_buy_interval = float(auto_buy_interval_e.get())
                new_auto_return_after = float(auto_return_after_e.get())
                new_auto_afk = float(auto_afk_e.get())
                # start from the pins already in force: a reward whose live
                # search opened after this panel did has no row here, and
                # must not be silently un-pinned by an unrelated edit
                new_overrides = dict(self._price_overrides)
                for reward, box in self._price_entries.items():
                    value = _parse(box.get())
                    if value is None:
                        new_overrides.pop(reward, None)
                    else:
                        new_overrides[reward] = value
            except ValueError as exc:
                note.config(text=f"Bad number: {exc}", fg=BAD)
                return
            bad_price = next((r for r, v in new_overrides.items() if v <= 0), None)
            if bad_price is not None:
                note.config(text=f"{_display_name(bad_price)} price must be > 0", fg=BAD)
                return
            new_combo = combo_e.get().strip()
            if not new_combo:
                note.config(text="Hotkey combo must not be empty", fg=BAD)
                return
            new_second = second_e.get().strip()
            if new_second:
                second_trigger = trigger_key(new_second)
                if second_trigger is None:
                    note.config(text=f"Second hotkey: {_not_a_key(new_second)}", fg=BAD)
                    return
                if second_trigger == trigger_key(new_combo):
                    note.config(text="Second hotkey must not be the hotkey's key", fg=BAD)
                    return
            if not 0.0 <= new_volume <= 1.0:
                note.config(text="Volume must be between 0 and 1", fg=BAD)
                return
            bad_risk = next(
                (r.label for r in new_config.risks if not 0.0 <= r.fail_chance <= 1.0), None
            )
            if bad_risk is not None:
                note.config(text=f"{bad_risk}: fail % must be 0-100", fg=BAD)
                return
            if (
                min(
                    new_jp_net, new_jp_yield, new_sjp_net, new_sjp_yield, new_mjp_net, new_mjp_yield
                )
                < 0
            ):
                note.config(text="Jackpot bars must be >= 0", fg=BAD)
                return
            if new_min_net < 0:
                note.config(text="Alert at EV must be >= 0", fg=BAD)
                return
            if new_void_min_net < 0:
                note.config(text="Void maps EV must be >= 0", fg=BAD)
                return
            if not POPUP_MIN_OPACITY <= new_opacity <= 1.0:
                note.config(
                    text=f"Pop-up opacity must be {POPUP_MIN_OPACITY * 100:.0f}-100", fg=BAD
                )
                return
            if new_auto_min_ev < 0:
                note.config(text="Auto travel EV must be >= 0", fg=BAD)
                return
            if new_auto_cooldown < 0:
                note.config(text="Auto travel cooldown must be >= 0", fg=BAD)
                return
            if not 0.0 <= new_auto_buy_delay <= 30.0:
                note.config(text="Auto buy delay must be 0-30 seconds", fg=BAD)
                return
            if not 0.1 <= new_auto_buy_interval <= 5.0:
                note.config(text="Auto buy click interval must be 0.1-5 seconds", fg=BAD)
                return
            if not 0.0 <= new_auto_return_after <= 60.0:
                note.config(text="Return to hideout must be 0-60 seconds", fg=BAD)
                return
            if not (new_auto_afk.is_integer() and 0 <= new_auto_afk <= 20):
                note.config(text="Turn off after N unattended must be a whole 0-20", fg=BAD)
                return
            new_popup_key = popup_key_e.get().strip()
            if new_popup_key:
                popup_trigger = trigger_key(new_popup_key)
                if popup_trigger is None:
                    note.config(text=f"Close pop-up key: {_not_a_key(new_popup_key)}", fg=BAD)
                    return
                if popup_trigger == trigger_key(new_combo):
                    note.config(text="Close pop-up key must not be the hotkey's key", fg=BAD)
                    return
                if new_second and popup_trigger == trigger_key(new_second):
                    note.config(text="Close pop-up key must not be the second hotkey", fg=BAD)
                    return
            # A changed second key comes off FIRST and goes back on LAST: it
            # may be trading keys with the hotkey or the close key, and two
            # live hooks on one trigger key break keyboard's removal.
            second_changed = new_second != self._second_combo and self._on_second_hotkey
            if second_changed:
                self._on_second_hotkey("")

            def restore_second() -> None:
                if second_changed:  # nothing else moved: its old key is free
                    self._on_second_hotkey(self._second_combo)

            if new_popup_key != self._popup_key and self._on_popup_key is not None:
                error = self._on_popup_key(new_popup_key)
                if error:
                    restore_second()
                    note.config(text=error, fg=BAD)
                    return

            error = None
            if self._on_settings_change:
                error = self._on_settings_change(
                    new_config, new_threshold, new_combo, new_flat, new_min_net, new_void_min_net
                )
            if error:  # e.g. invalid hotkey combo - old combo stays active
                restore_second()
                note.config(text=error, fg=BAD)
                return
            second_error = self._on_second_hotkey(new_second) if second_changed else None
            if second_changed or self._on_second_hotkey is None:
                # failed: no second key rather than a half-hooked one
                self._second_combo = "" if second_error else new_second
            self._scoring_config = new_config
            self._current_threshold = new_threshold
            self._current_min_net = new_min_net
            self._current_void_min_net = new_void_min_net
            self._current_running_cost = new_flat
            self._current_combo = new_combo
            self._raise_on_hotkey = raise_state[0]
            self._set_always_on_top(top_state[0])
            self._fast_chrome = fast_state[0]
            self._set_popup(popup_state[0], new_opacity, new_popup_key)
            new_auto = replace(
                self._auto,
                buy=auto_buy_state[0],
                min_ev=new_auto_min_ev,
                cooldown_s=new_auto_cooldown,
                buy_delay_s=new_auto_buy_delay,
                buy_click_interval_s=new_auto_buy_interval,
                return_after_s=new_auto_return_after,
                max_unattended=int(new_auto_afk),
            )
            self._apply_auto(new_auto)
            bars = (
                new_jp_net,
                new_jp_yield,
                new_sjp_net,
                new_sjp_yield,
                new_mjp_net,
                new_mjp_yield,
            )
            current = (
                self._jackpot_net,
                self._jackpot_yield,
                self._super_net,
                self._super_yield,
                self._mega_net,
                self._mega_yield,
            )
            if bars != current:
                (
                    self._jackpot_net,
                    self._jackpot_yield,
                    self._super_net,
                    self._super_yield,
                    self._mega_net,
                    self._mega_yield,
                ) = bars
                if self._on_jackpot_change is not None:
                    self._on_jackpot_change(*bars)
            if new_volume != self._volume:
                self._volume = new_volume
                # rescale off-thread; the cache keys on volume so this both
                # invalidates and re-warms in one step
                threading.Thread(
                    target=self._warm_alert_wavs, name="alert-sound-warmup", daemon=True
                ).start()
            # price pins go out per changed reward and are NOT persisted with
            # the rest of the panel - they are a correction for right now
            if new_overrides != self._price_overrides:
                for reward in set(new_overrides) | set(self._price_overrides):
                    before, after = (
                        self._price_overrides.get(reward),
                        new_overrides.get(reward),
                    )
                    if before != after and self._on_price_override is not None:
                        self._on_price_override(reward, after)
                self._price_overrides = new_overrides
            self._update_threshold_note()
            self._render_alerts()  # button label carries the hotkey combo
            if save:
                self._save_overrides()
            # never claim a pinned price was saved: it lives for this session
            # only, and "Saved" would read as a promise the app does not keep
            pinned = len(self._price_overrides)
            pins = f"  ·  {pinned} price{'s' if pinned > 1 else ''} pinned this session"
            note.config(text="Saved ✓" + (pins if pinned else ""), fg=GOOD)
            if second_error:
                note.config(text=f"Second hotkey: {second_error}", fg=BAD)

        # settings apply + save automatically: every edit is debounced, then
        # applied live and persisted (invalid intermediate values just show
        # in the note and change nothing until fixed)
        pending: list[str] = []

        self._apply_settings_now = lambda: collect(save=True)  # for tests

        def schedule_apply(_event=None) -> None:
            if pending:
                win.after_cancel(pending.pop())
            pending.append(win.after(600, lambda: win.winfo_exists() and collect(save=True)))

        for widget in [
            min_net_e,
            void_e,
            thr_e,
            flat_e,
            jp_net_e,
            jp_yield_e,
            sjp_net_e,
            sjp_yield_e,
            mjp_net_e,
            mjp_yield_e,
            combo_e,
            second_e,
            base_e,
            vol_e,
            opacity_e,
            popup_key_e,
            auto_min_ev_e,
            auto_cooldown_e,
            auto_buy_delay_e,
            auto_buy_interval_e,
            auto_return_after_e,
            auto_afk_e,
            *entries.values(),
            *pair_entries.values(),
            *risk_entries.values(),
            *self._price_entries.values(),
        ]:
            widget.bind("<KeyRelease>", schedule_apply)

        def on_close() -> None:
            # drop the widget references so a price refresh arriving after the
            # panel closes has nothing dead to write into
            self._price_entries = {}
            self._price_labels = {}
            self._shop_fields = {}
            self._shop_note = None
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", on_close)

    # ------------------------------------------------------------- live feed

    def _feed_wheel(self, event) -> None:
        """Wheel scrolling over any part of the history area."""
        self._feed_canvas.yview_scroll(int(-event.delta / 120), "units")
        self._flash_scrollbar()

    def _cancel_bar_hide(self) -> None:
        if self._bar_hide_id is not None:
            self._root.after_cancel(self._bar_hide_id)
            self._bar_hide_id = None

    def _flash_scrollbar(self) -> None:
        """Show the overlay scrollbar, then fade it out again after a beat.
        No-op when everything already fits."""
        first, last = self._feed_canvas.yview()
        if first <= 0.0 and last >= 1.0:
            return
        if not self._feed_bar.winfo_ismapped():
            self._feed_bar.place(relx=1.0, rely=0.0, relheight=1.0, anchor="ne")
        self._cancel_bar_hide()
        self._bar_hide_id = self._root.after(SCROLLBAR_HIDE_MS, self._hide_scrollbar)

    def _hide_scrollbar(self) -> None:
        self._bar_hide_id = None
        self._feed_bar.place_forget()

    def _feed_click(self, idx: int) -> None:
        if self._on_travel is not None and idx < len(self._feed_entries):
            self._on_travel(self._feed_entries[idx].listing_id)

    def _feed_mods(self, idx: int):
        """Hover content for a feed row: the deadly pairings first (they
        decide whether the map is runnable at all), then how far behind we
        saw it, then the mods."""
        if idx >= len(self._feed_entries):
            return ()
        entry = self._feed_entries[idx]
        rows = [
            (f"☠ {label.upper()}  ×{mult:g}" + (f" — {note}" if note else ""), "", "red")
            for label, note, mult in entry.pairings
        ]
        rows += [
            (
                f"⚠ {label.upper()}  {chance:.0%} FAIL" + (f" — {note}" if note else ""),
                "",
                "red" if chance >= 1.0 else "yellow",
            )
            for label, note, chance in entry.risks
        ]
        if entry.index_lag_ms is not None:
            lag = entry.index_lag_ms
            if lag <= CLOCK_SKEW_MS:
                rows.append(
                    (
                        f"latency unusable: this PC's clock is ~{-lag / 1000:.0f}s behind "
                        "the trade site, so every latency reading is off by that much. "
                        "Fix with `w32tm /resync` in an admin prompt.",
                        "",
                        "red",
                    )
                )
            else:
                lag = max(0.0, lag)
                amount = f"{lag:.0f}ms" if lag < 1000 else f"{lag / 1000:.1f}s"
                level = "red" if lag > LAG_BAD_MS else "yellow" if lag > LAG_OK_MS else "none"
                rows.append((f"latency {amount} behind the trade site", "", level))
        return tuple(rows) + self._feed_price_rows(entry) + entry.mods

    def _feed_price_rows(self, entry) -> tuple:
        """What the listing's reward is worth NOW and how old that price is,
        so a listing can still be judged after its alert has gone."""
        if entry.generic:
            return ()
        rp = next((e for e in self._reward_prices if e.reward == entry.key), None)
        if rp is None:
            return ()
        refresh_s = self._config.trade_pricing.refresh_minutes * 60
        price, note, level = _price_status(rp, None, self._live_age(rp), refresh_s)
        mod_level = {"warn": "yellow", "bad": "red"}.get(level, "none")
        return ((f"{_display_name(entry.key)} is worth {price} now  ·  {note}", "", mod_level),)

    def _render_feed(self) -> None:
        """Update the pooled row labels in place (see __init__)."""
        for idx, e in enumerate(self._feed_entries):
            profit = "?d" if e.net_div is None else f"{e.net_div:+.0f}d"
            note = {
                "blocked": "  [blocked]",
                "no_reference": "  [no ref]",
                "no_rate": "  [no rate]",
                "muted": "  [off]",
            }.get(e.verdict, "")
            price = f"{e.amount:g}d" if e.currency == "divine" else f"{e.amount:g} {e.currency}"
            ratio = net_yield(e.net_div, e.difficulty)
            per_100 = "?" if ratio is None else f"{ratio:+.1f}"
            difficulty = f"{e.difficulty:g}"
            if e.generic:
                # these three columns do not apply to a non-Valdo listing;
                # "?" would read as a lookup that failed rather than one
                # that was never attempted
                profit = per_100 = difficulty = "—"
                note = "  [search]"
            if e.fail_chance > 0 and not e.generic:
                note += f"  ⚠{e.fail_chance:.0%} fail"
            tier = _tier(e)
            if tier is not None:
                note = tier.feed_note
            box = self._shop_boxes.get(e.listing_id)
            if box is not None:
                age = ""  # the box badge goes here
            elif e.received_monotonic > 0:
                age = f"{max(0, int((time.monotonic() - e.received_monotonic) / 60))}m ago"
            else:
                age = "-"
            row = self._feed_rows[idx]
            badge = self._feed_badges[idx]
            if box is not None:
                badge.config(text=f"BOX {box}", bg=self._shop_box_colours[e.listing_id])
                # the AGE column starts after price, EV, score and difficulty
                x = 6 + self._font("mono", 9).measure(" " * FEED_AGE_COL)
                badge.place(x=x, rely=0.5, anchor="w")
            elif badge.winfo_manager():
                badge.place_forget()
            row.config(
                text=f"{price:<8}{profit:<9}{per_100:<9}{difficulty:<12}{age:<10}"
                f"{_display_name(e.key)}{note}",
                bg=ZEBRA if idx % 2 else BG,
                # a jackpot keeps its colour for its whole life in the feed,
                # so one that went by unseen is unmistakable minutes later
                fg=tier.accent if tier else FG if e.verdict == "alert" else FAINT,
            )
            if idx >= self._feed_mapped:
                row.pack(fill="x")
                self._feed_mapped = idx + 1

    # ---------------------------------------------------------- mod tooltip

    def _bind_tooltip(self, widget: tk.Widget, mods) -> None:
        """mods: a tuple, or a callable returning one (for persistent widgets
        whose content changes between renders)."""
        provider = mods if callable(mods) else (lambda: mods)
        widget.bind("<Enter>", lambda e: self._show_tooltip(widget, provider()))
        widget.bind("<Leave>", lambda e: self._hide_tooltip())

    def _show_tooltip(self, widget: tk.Widget, mods) -> None:
        """mods: tuple of (mod text, scoring note, level). Mods that carry a
        difficulty modifier are highlighted with the modifier shown beside
        them; neutral mods render dim. No tooltip when there is nothing to
        show (no active alert / no captured mods)."""
        self._hide_tooltip()
        if not mods:
            return
        win = tk.Toplevel(self._root)
        win.wm_overrideredirect(True)
        win.attributes("-topmost", True)
        frame = tk.Frame(win, bg=MODS_BG, highlightthickness=1, highlightbackground="#3a4550")
        frame.pack()
        # same rows as the main alert's mod list: modifier right-aligned and
        # underlined, note sharing the mod's tier colour
        self._render_mods(frame, mods, MODS_BG, wrap=320)
        x = widget.winfo_rootx() + 16
        y = widget.winfo_rooty() + widget.winfo_height() + 2
        win.geometry(f"+{x}+{y}")
        self._tooltip = win

    def _hide_tooltip(self) -> None:
        if self._help_group is not None and self._help_win is not None:
            self._help_win.withdraw()
        self._help_group = None
        if self._tooltip is not None:
            self._tooltip.destroy()
            self._tooltip = None

    # ------------------------------------------------------------ hover help

    def _bind_help(
        self,
        widgets,
        content,
        anchor=None,
        descendants: bool = False,
        member_of: tk.Widget | None = None,
    ) -> None:
        """Explain a part of the UI on hover, instantly.

        content: (title, body[, live]) or a callable returning one (or None
        for nothing to say right now) - callables let the live line work the
        numbers through for the listing on screen. The widgets are one
        target: moving between them neither hides nor re-places the popup.
        member_of widens that target to everything inside a container, for
        rows that are rebuilt (and re-bound) while the container persists.
        It opens below `anchor` (default: the hovered widget). Bound with
        add="+" so it never displaces a widget's own hover handlers.
        """
        if descendants:  # a row of labels: the pointer is on a child
            found, stack = [], list(widgets)
            while stack:
                widget = stack.pop()
                found.append(widget)
                stack.extend(widget.winfo_children())
            widgets = found
        group = tuple(widgets)
        if member_of is not None:
            key: object = str(member_of)

            def inside(widget) -> bool:  # Tk paths nest: ".!frame3.!label2"
                path = str(widget) if widget is not None else ""
                return path == key or path.startswith(f"{key}.")
        else:
            key = group

            def inside(widget) -> bool:
                return widget in group

        provider = content if callable(content) else (lambda: content)

        def enter(_e, widget) -> None:
            if self._help_group == key:
                return  # already showing for this target
            self._hide_tooltip()
            self._help_group = key
            self._show_help(widget, anchor, provider())

        def leave(e) -> None:
            try:
                under = self._root.winfo_containing(e.x_root, e.y_root)
            except (KeyError, tk.TclError):
                under = None
            if not inside(under):
                self._hide_tooltip()

        for widget in group:
            widget.bind("<Enter>", lambda e, w=widget: enter(e, w), add="+")
            widget.bind("<Leave>", leave, add="+")
            widget.bind("<ButtonPress>", lambda e: self._hide_tooltip(), add="+")

    def _build_help_win(self) -> None:
        """The one help popup, built at startup and only ever re-filled,
        moved, shown and withdrawn: creating a window per hover is what made
        help feel slow."""
        win = tk.Toplevel(self._root)
        win.withdraw()
        win.wm_overrideredirect(True)
        win.attributes("-topmost", True)
        frame = tk.Frame(
            win, bg=MODS_BG, highlightthickness=1, highlightbackground="#3a4550", padx=10, pady=7
        )
        frame.pack()
        self._help_title = tk.Label(
            frame, text="", bg=MODS_BG, fg=FG, font=self._font("ui", 9, "bold"), anchor="w"
        )
        self._help_title.pack(fill="x")
        self._help_body = tk.Label(
            frame,
            text="",
            bg=MODS_BG,
            fg=DIM,
            font=self._font("ui", 9),
            justify="left",
            anchor="w",
        )
        self._help_body.pack(fill="x", pady=(2, 0))
        self._help_live = tk.Label(
            frame,
            text="",
            bg=MODS_BG,
            fg=PRICE,
            font=self._font("mono", 9),
            justify="left",
            anchor="w",
        )
        self._help_win = win

    def _show_help(self, widget: tk.Widget, anchor, content) -> None:
        win = self._help_win
        if win is None or not content or not widget.winfo_exists():
            return
        title, body, *rest = content
        live = rest[0] if rest else ""
        wrap = round(HELP_WRAP * self._font_scale)
        self._help_title.config(text=title)
        self._help_body.config(text=body, wraplength=wrap)
        if live:
            self._help_live.config(text=live, wraplength=wrap)
            self._help_live.pack(fill="x", pady=(6, 0))
        else:
            self._help_live.pack_forget()
        below = anchor if anchor is not None and anchor.winfo_exists() else widget
        win.update_idletasks()
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        # kept inside the overlay's width (whatever monitor it is on), and
        # flipped above the target when it would run off the screen bottom
        left = self._root.winfo_rootx()
        right = left + self._root.winfo_width()
        x = max(left, min(widget.winfo_rootx(), right - w))
        y = below.winfo_rooty() + below.winfo_height() + 2
        if y + h > win.winfo_screenheight():
            y = max(0, widget.winfo_rooty() - h - 2)
        win.geometry(f"+{x}+{y}")
        win.deiconify()
        win.lift()

    def _stat_help(self, column: str):
        """column: a STAT_COLUMNS key (price / profit / ratio / difficulty)."""
        key = {"profit": "net", "ratio": "yield"}.get(column, column)
        title, body = HELP[key]
        top = self._top_view()
        if top is not None and top.generic and key != "price":
            return None  # the column is blank for a non-Valdo listing
        live = ""
        if top is not None and key == "price" and top.mismatch:
            live = (
                f"Listed in {top.currency}, but the reward is priced in "
                f"{top.reference_currency}: check the number before travelling."
            )
        elif top is not None and key == "net":
            live = _net_breakdown(top, self._current_running_cost)
        elif top is not None and key == "yield":
            live = _yield_breakdown(top.net_div, top.difficulty, self._current_threshold)
        elif top is not None and key == "difficulty":
            live = _difficulty_breakdown(top, self._scoring_config.base_default)
        return (title, body, live)

    def _travel_help(self):
        return (
            "Teleport",
            "Travel to the seller's hideout, the same as pressing "
            f"{self._travel_keys()}. One click or press sends exactly one travel; buy "
            "the map from Faustus when you arrive. Clicking the reward name or the "
            "numbers does the same. Only works while Path of Exile is running. After "
            "a travel it reads TELEPORT AGAIN while the listing stays on the card: if "
            "the travel did not go off (pressed inside a map), click it or press the "
            "hotkey again and the trade tab refreshes the listing and travels once more.",
        )

    def _jackpot_help(self):
        if self._jp_tier is MEGA_TIER:
            return (
                "Super mega jackpot",
                f"A super jackpot that also clears the top bars: EV ≥ {self._mega_net:g}d "
                f"and score ≥ {self._mega_yield:g}. It outranks every other alert for "
                "the hotkey and plays its own, biggest fanfare once.",
            )
        if self._jp_tier is SUPER_TIER:
            return (
                "Super jackpot",
                f"A jackpot that also clears the super bars: EV ≥ {self._super_net:g}d "
                f"and score ≥ {self._super_yield:g}. It outranks every other alert for "
                "the hotkey and plays its own alarm once.",
            )
        return (
            "Jackpot",
            f"EV ≥ {self._jackpot_net:g}d and score ≥ {self._jackpot_yield:g}, rare "
            "enough to drop what you are doing. It takes the hotkey's top slot and "
            "plays an alarm once.",
        )

    def _countdown_help(self):
        seconds = self._config.alerts.expiry_seconds
        return (
            "Time left",
            f"The alert is dropped {seconds:g}s after it arrived. A listing that old "
            "has usually been bought, and dropping it means a reflex press can never "
            "send you to a dead one.",
        )

    # --------------------------------------------------------- traveled panel

    # ----------------------------------------------------------------- sound

    def _show_auto_btn(self) -> None:
        on = self._auto.enabled
        self._auto_btn.config(
            text="AUTO ON" if on else "AUTO OFF",
            bg=BAD_FILL if on else BOX,
            fg=PRICE if on else DIM,
        )

    def _toggle_auto(self) -> None:
        """Strip button: the same master switch as Settings > Travel > Auto
        travel & buy. Applies at once and saves."""
        self._apply_auto(replace(self._auto, enabled=not self._auto.enabled))
        event("auto_travel_toggled", enabled=self._auto.enabled, source="strip")
        if (
            self._refresh_auto_panel is not None
            and self._tune_window is not None
            and self._tune_window.winfo_exists()
        ):
            self._refresh_auto_panel()
        self._save_overrides()

    def _auto_switched(self, ev: AutoSwitched) -> None:
        """The app switched auto travel by itself (the AFK brake): show it
        on the AUTO button and in the panel, and save it. Not sent back: the
        app already has it."""
        self._auto = replace(self._auto, enabled=ev.enabled)
        self._auto_sent = replace(self._auto_sent, enabled=ev.enabled)
        event("auto_travel_toggled", enabled=ev.enabled, source=ev.reason or "app")
        self._show_auto_btn()
        if (
            self._refresh_auto_panel is not None
            and self._tune_window is not None
            and self._tune_window.winfo_exists()
        ):
            self._refresh_auto_panel()
        self._save_overrides()

    def _apply_auto(self, auto: AutoTravelConfig) -> None:
        """Make `auto` current: hand it to the app if it differs from what
        the app last got, and redraw the strip button."""
        self._auto = auto
        if auto != self._auto_sent:
            self._auto_sent = auto
            if self._on_auto_change is not None:
                self._on_auto_change(auto)
        self._show_auto_btn()

    def _save_overrides(self) -> None:
        """Persist every panel setting as it now stands (scoring_overrides.yaml)."""
        if self._overrides_path is None:
            return
        save_scoring_overrides(
            self._scoring_config,
            self._overrides_path,
            min_yield=self._current_threshold,
            min_net=self._current_min_net,
            hotkey_combo=self._current_combo,
            hotkey_secondary=self._second_combo,
            alert_volume=self._volume,
            running_cost=self._current_running_cost,
            jackpot_min_net=self._jackpot_net,
            jackpot_min_yield=self._jackpot_yield,
            super_jackpot_min_net=self._super_net,
            super_jackpot_min_yield=self._super_yield,
            mega_jackpot_min_net=self._mega_net,
            mega_jackpot_min_yield=self._mega_yield,
            raise_overlay=self._raise_on_hotkey,
            muted_tiers=self._muted_tiers,
            sound_style=self._sound_style,
            void_min_net=self._current_void_min_net,
            popup_enabled=self._popup_enabled,
            popup_opacity=self._popup_opacity,
            popup_key=self._popup_key,
            always_on_top=self._always_on_top,
            fast_chrome=self._fast_chrome,
            auto_travel=auto_travel_to_mapping(self._auto),
        )

    def _toggle_mute(self) -> None:
        self._muted = not self._muted
        self._mute_btn.config(
            text=self._glyph["mute" if self._muted else "volume"], fg=BAD if self._muted else DIM
        )
        event("mute_toggled", muted=self._muted)
        if self._muted and winsound is not None:
            self._sound.submit(SoundCommand("stop"))  # cut a sound mid-play

    # ----------------------------------------------------------------- sound

    def _listing_gone(self, listing_id: str) -> None:
        """A travel found `listing_id` sold or delisted. If the jackpot alarm
        still ringing was for it (and no other jackpot in that batch is still
        up for grabs), stop the alarm: it is announcing nothing anymore."""
        if listing_id not in self._jp_sound_ids:
            return
        self._jp_sound_ids.discard(listing_id)
        if self._jp_sound_ids or time.monotonic() >= self._jp_sound_until:
            return
        self._jp_sound_until = 0.0
        event("jackpot_sound_stopped", listing_id=listing_id, reason="listing_gone")
        if winsound is not None:
            self._sound.submit(SoundCommand("stop"))

    def _alert_wav(self, kind: str = "valdo") -> str | None:
        """Path to the volume-scaled WAV for this alert kind + volume.

        Cached: rescaling a ~240 KB WAV on every alert would be wasted work,
        and every kind is warmed at startup so no alert pays for it. None
        means no WAV was found - the caller uses the (unscalable) system
        alias instead.
        """
        alerts = self._config.alerts
        configured, default = {
            "generic": (alerts.generic_sound, GENERIC_WAV),
            "jackpot": (alerts.jackpot_sound, JACKPOT_WAV),
            "super": (alerts.super_jackpot_sound, SUPER_JACKPOT_WAV),
            "mega": (alerts.mega_jackpot_sound, MEGA_JACKPOT_WAV),
        }.get(kind, (alerts.sound, None))
        # an empty setting plays the chosen built-in style (short blips or
        # the soft jingle) unless that is the Windows sounds; a .wav of the
        # user's own always wins
        style = self._sound_style
        default = builtin_wav(kind, style) or default
        plays = SOUND_PLAYS.get(kind, 1)
        volume = self._volume
        # `kind` belongs in the key even though `configured` usually
        # differs: with the settings left empty the paths are the SAME
        # empty string, and keying on it alone made the generic alert replay
        # the Valdo sound - the one thing a separate sound exists to prevent.
        key = (kind, configured, round(volume, 3), style)
        if key not in self._wav_cache:
            self._wav_cache[key] = alert_wav_path(configured, volume, default, repeat=plays)
        return self._wav_cache[key]

    def _jackpot_sound_name(self, kind: str) -> str:
        """What a jackpot (kind "jackpot"/"super") plays now, in words for
        the settings panel's preview buttons."""
        alerts = self._config.alerts
        own = {
            "jackpot": alerts.jackpot_sound,
            "super": alerts.super_jackpot_sound,
            "mega": alerts.mega_jackpot_sound,
        }.get(kind, "")
        if own:
            return "your .wav"
        return {
            "short": "Short fanfare",
            "jingle": "Soft jingle fanfare",
        }.get(self._sound_style, "Windows alarm")

    def _jackpot_sound_s(self, kind: str) -> float:
        """How long the jackpot alarm of `kind`, all its plays, lasts."""
        seconds = wav_seconds(self._alert_wav(kind))
        return seconds if seconds is not None else JACKPOT_SOUND_S * SOUND_PLAYS[kind]

    def _warm_alert_wavs(self) -> None:
        """Rescale every alert sound off the UI thread. Called at startup and
        after a volume change, which invalidates every cached key."""
        for kind in ("valdo", "generic", "jackpot", "super", "mega"):
            self._alert_wav(kind)

    def _play_sound(self, kind: str = "valdo") -> None:
        """kind: "valdo" | "generic" | "jackpot" | "super" | "error". One
        async play (a jackpot's WAV already holds its repeats). "error" is
        the Windows error sound, deliberately unlike any listing alert so it
        never reads as a snipe to press the hotkey on."""
        if self._muted or self._volume <= 0:
            return
        if winsound is None:
            self._root.bell()
            return
        self._sound.submit(SoundCommand(kind))

    def _sound_backend(self, command: SoundCommand) -> None:
        """Runs on the SoundWorker thread. PlaySound loads the audio
        synchronously even with SND_ASYNC, so it stays off the UI thread.
        Measured on a Windows 11 PC (2026-11): the call returns in under
        1ms, idle or cutting off a playing sound - the start delay you hear
        is the sound itself, which is why the built-in sounds are short."""
        if winsound is None:
            return
        if command.kind == "stop":
            winsound.PlaySound(None, 0)  # stops a sound mid-play
            return
        if command.kind == "error":
            winsound.PlaySound(
                "SystemHand", winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT
            )
            return
        path = self._alert_wav(command.kind)
        if path is not None:
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
        else:  # no WAV available: alias playback ignores volume
            winsound.PlaySound(
                "SystemExclamation",
                winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
            )
