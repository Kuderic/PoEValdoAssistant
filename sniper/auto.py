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
from sniper.playerinput import injecting
from sniper.shopgrid import ShopGrid, cell_box

# Alert tiers, lowest first; a higher tier wins when two alerts compete for
# the one automatic travel (the same order AlertStore._rank uses).
TIER_RANK = {"normal": 0, "jackpot": 1, "super": 2, "mega": 3}

# The first area load after the travel click is the seller's hideout (see
# shopgrid.ARM_S); the purchase waits for it, no longer than this.
PURCHASE_ARM_S = 20.0
# A click before this long after the area-load line lands on the loading
# screen, before Faustus' window can accept it. 0 is treated as this.
BUY_MIN_DELAY_S = 1.5
# Hard ceiling on repeated buy clicks, whatever interval/duration is set.
MAX_AUTO_BUY_CLICKS = 200
# The command typed after the buy window; /hideout returns to the player's
# own hideout from a seller's (or from a map).
HIDEOUT_COMMAND = "/hideout"
# Win32 input constants for a Ctrl+left click and for typing the command
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_RETURN = 0x0D
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004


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


def click_screen(x: int, y: int, ctrl: bool = True) -> bool:
    """Move the pointer to (x, y) and click once, holding Ctrl by default
    (see _click_screen). Marked as the app's own input (playerinput)."""
    with injecting():
        return _click_screen(x, y, ctrl)


def _click_screen(x: int, y: int, ctrl: bool) -> bool:
    """Move the pointer to (x, y) and click once, holding Ctrl by default.

    Faustus' Merchant window buys on a Ctrl+left click (the same gesture a
    vendor uses to buy straight to the inventory); a plain click opens the
    item, it does not complete the purchase. Windows only; False when the
    input could not be sent (non-Windows, or a Win32 failure). The Ctrl key
    is always released, even if the click fails part-way.
    """
    if sys.platform != "win32":
        return False
    ctrl_down = False
    user32 = ctypes.windll.user32
    try:
        if not user32.SetCursorPos(int(x), int(y)):
            return False
        time.sleep(0.03)
        if ctrl:
            user32.keybd_event(VK_CONTROL, 0, 0, 0)
            ctrl_down = True
            time.sleep(0.02)
        user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.02)
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        return True
    except (AttributeError, OSError):
        return False
    finally:
        if ctrl_down:
            user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)


def type_chat_command(command: str) -> bool:
    """Open PoE's chat, type `command`, and press Enter (see _type_chat_command).
    Marked as the app's own input (playerinput)."""
    with injecting():
        return _type_chat_command(command)


def _type_chat_command(command: str) -> bool:
    """Open PoE's chat, type `command`, and press Enter. Windows only.

    Used for `/hideout` after an automatic purchase. VkKeyScanW maps each
    character through the active keyboard layout, so the same code works on
    non-US layouts (shifted characters hold Shift for their keystroke).
    """
    if sys.platform != "win32" or not command:
        return False
    try:
        user32 = ctypes.windll.user32

        def tap(vk: int) -> None:
            user32.keybd_event(vk, 0, 0, 0)
            time.sleep(0.015)
            user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
            time.sleep(0.015)

        # a click interrupted mid-way could have left a modifier down
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
        user32.keybd_event(VK_SHIFT, 0, KEYEVENTF_KEYUP, 0)
        tap(VK_RETURN)  # open the chat box
        time.sleep(0.08)
        for ch in command:
            if ch == " ":
                vk, shift = 0x20, False
            else:
                scan = user32.VkKeyScanW(ord(ch))
                if scan == -1:
                    return False
                vk = scan & 0xFF
                shift = bool((scan >> 8) & 1)
            if shift:
                user32.keybd_event(VK_SHIFT, 0, 0, 0)
                time.sleep(0.01)
            tap(vk)
            if shift:
                user32.keybd_event(VK_SHIFT, 0, KEYEVENTF_KEYUP, 0)
                time.sleep(0.01)
        tap(VK_RETURN)  # send it
        return True
    except (AttributeError, OSError):
        return False
