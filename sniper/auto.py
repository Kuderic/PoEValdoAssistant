"""Opt-in automatic travel and purchase.

This is the one deliberate exception to the app's default "one user input =
one server action" posture: when `auto_travel.enabled` is on, an alert that
matches the configured EV bar or tier is travelled to without a hotkey
press, and (with `auto_travel.buy`) the item's cell is clicked once in
Faustus' Merchant window after the hideout loads.

Everything here is either pure (matching, geometry, hideout detection) or a
small Win32 input helper, so the asyncio side can compose it without
importing Tk. Nothing in this module clicks unless the caller asks it to.
"""

from __future__ import annotations

import ctypes
import sys
import time
from dataclasses import dataclass

from sniper.config import AutoTravelConfig
from sniper.gamewindow import GameRect
from sniper.margin import net_yield
from sniper.shopgrid import ShopGrid, cell_box

# Alert tiers, lowest first; a higher tier wins when two alerts compete for
# the one automatic travel (the same order AlertStore._rank uses).
TIER_RANK = {"normal": 0, "jackpot": 1, "super": 2, "mega": 3}

# The first area load after the travel click is the seller's hideout (see
# shopgrid.ARM_S); the purchase waits for it, no longer than this.
PURCHASE_ARM_S = 20.0


def auto_travel_reason(
    config: AutoTravelConfig,
    *,
    tier: str,
    net_div: float | None,
    generic: bool,
) -> str:
    """Why this alert auto-travels: "" when it does not.

    Two independent rules, ORed: an alert's tier is in `tiers`, or its EV is
    at least `min_ev` (when min_ev > 0). A non-Valdo hit has no EV and is not
    a tier, so it only travels when `include_generic` is on.
    """
    if not config.enabled:
        return ""
    if generic:
        return "generic" if config.include_generic else ""
    if tier in config.tiers:
        return f"tier:{tier}"
    if config.min_ev > 0 and net_div is not None and net_div >= config.min_ev:
        return f"ev:{net_div:.1f}"
    return ""


def auto_priority(tier: str, net_div: float | None, difficulty: float) -> tuple[int, float]:
    """Best-first ordering for competing auto-travel candidates: the alert
    store's tier order, then EV per 100 difficulty (newer wins a full tie
    only because the first task already exists)."""
    return (TIER_RANK.get(tier, 0), net_yield(net_div, difficulty) or 0.0)


def is_hideout(area: str) -> bool:
    """PoE's area ids for player hideouts all contain "Hideout"
    (e.g. "HideoutTemplarLab"); a map or town does not."""
    return "hideout" in area.casefold()


@dataclass(frozen=True)
class PendingPurchase:
    """An automatic purchase waiting for the seller's hideout to load."""

    listing_id: str
    key: str
    seller: str
    x: int
    y: int
    tier: str
    deadline: float  # monotonic; the next area load must arrive before this


def cell_click_screen(rect: GameRect, grid: ShopGrid, x: int, y: int) -> tuple[int, int]:
    """Where to click for the item in cell (x, y), in screen coordinates.

    The grid is laid out in the game's physical pixels; GameRect.to_tk maps
    that back into the process's (Tk) screen coordinates, which is also the
    space SetCursorPos expects from a DPI-unaware process.
    """
    x0, y0, x1, y1 = cell_box(grid, rect.pw, rect.ph, x, y)
    sx, sy = rect.to_tk((x0 + x1) / 2, (y0 + y1) / 2)
    return round(sx), round(sy)


def click_screen(x: int, y: int) -> bool:
    """Move the pointer to (x, y) and left-click once. Windows only; False
    when the input could not be sent (non-Windows, or a Win32 failure)."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        if not user32.SetCursorPos(int(x), int(y)):
            return False
        time.sleep(0.03)
        user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
        time.sleep(0.02)
        user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP
        return True
    except (AttributeError, OSError):
        return False
