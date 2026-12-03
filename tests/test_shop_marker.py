"""In-game shop marker: where the item sits on screen in Faustus' Merchant
window, when the marker goes up and down, and PoE's client log that times it.

The default grid comes from a real 2560x1440 capture with the Merchant
window open: the blue grid border spans x 412-1261, y 345-1195, and a 2x3
item whose top-left cell is (8, 9) sat with its red backing at ~(978, 982).
"""

from __future__ import annotations

import threading
import time
import tkinter as tk
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import make_config

from sniper import clientlog, shopgrid
from sniper.bus import AlertsChanged, AreaEntered, Bus, ClickOutcome, ClientLogStatus, Traveled
from sniper.clientlog import ClientLogWatcher, logs_in, parse_area
from sniper.config import ConfigError, load_config
from sniper.gamewindow import GameRect
from sniper.shopgrid import (
    DEFAULT_GRID,
    ShopGrid,
    ShopMarker,
    ShopSpot,
    cell_box,
    from_corners,
    grid_from_mapping,
    grid_side,
    load_saved,
    place,
    save,
)

# ------------------------------------------------------------------ geometry


def test_the_default_grid_is_the_measured_one_at_its_own_resolution():
    assert place(DEFAULT_GRID, 2560, 1440) == (412, 345, 850)


def test_the_measured_item_cell_lands_on_the_item():
    x0, y0, x1, y1 = cell_box(DEFAULT_GRID, 2560, 1440, 8, 9)
    assert x0 == pytest.approx(978, abs=2)
    assert y0 == pytest.approx(982, abs=2)
    assert x1 - x0 == pytest.approx(850 / 12)


def test_the_grid_scales_with_height_and_stays_centred_left_of_the_inventory():
    left, top, size = place(DEFAULT_GRID, 1920, 1080)
    assert size == pytest.approx(850 * 0.75)
    assert top == pytest.approx(345 * 0.75)
    # its centre keeps the same height-proportional gap left of the centre
    gap_1440 = 1280 - (412 + 425)
    assert 960 - (left + size / 2) == pytest.approx(gap_1440 * 0.75)


def test_ultrawide_moves_the_grid_right_by_the_extra_width_halved():
    left_16_9 = place(DEFAULT_GRID, 2560, 1440)[0]
    left_21_9 = place(DEFAULT_GRID, 3440, 1440)[0]
    assert left_21_9 - left_16_9 == pytest.approx((3440 - 2560) / 2)


def test_a_cell_past_eleven_means_a_quad_tab():
    assert grid_side(11, 11) == 12
    assert grid_side(12, 0) == 24
    x0, _, x1, _ = cell_box(DEFAULT_GRID, 2560, 1440, 23, 0)
    assert x1 == pytest.approx(412 + 850)
    assert x1 - x0 == pytest.approx(850 / 24)


def test_corners_make_a_grid_whichever_order_they_are_clicked():
    a, b = (412, 345), (1262, 1195)
    assert from_corners(a, b, 2560, 1440) == from_corners(b, a, 2560, 1440)
    g = from_corners(a, b, 2560, 1440)
    assert (g.left, g.top, g.size, g.width, g.height) == (412, 345, 850, 2560, 1440)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ((400, 400), (450, 450)),  # a double click, not two corners
        ((400, 300), (1300, 600)),  # far from square
    ],
)
def test_a_mis_click_is_refused(a, b):
    with pytest.raises(ValueError):
        from_corners(a, b, 2560, 1440)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {"left": 1, "top": 1, "size": 500},  # no resolution
        {"left": 1, "top": 1, "size": 500, "width": 2560, "height": 1440, "x": 1},
        {"left": "a", "top": 1, "size": 500, "width": 2560, "height": 1440},
        {"left": 2500, "top": 1, "size": 500, "width": 2560, "height": 1440},  # off screen
        {"left": 1, "top": 1, "size": 10, "width": 2560, "height": 1440},  # too small
    ],
)
def test_a_bad_grid_mapping_is_refused(raw):
    with pytest.raises(ValueError):
        grid_from_mapping(raw)


def test_saved_settings_round_trip_and_a_broken_file_is_ignored(tmp_path):
    path = tmp_path / shopgrid.SHOP_OVERLAY_NAME
    grid = ShopGrid(300, 260, 640, 1920, 1080)
    save(path, False, grid)
    assert load_saved(path) == {"enabled": False, "panel": True, "grid": grid}
    save(path, True, None, panel=False)
    assert load_saved(path) == {"enabled": True, "panel": False}
    path.write_text("grid: [not, a, mapping", encoding="utf-8")
    assert load_saved(path) == {}
    assert load_saved(tmp_path / "missing.yaml") == {}


# --------------------------------------------------------------- the timing


STASH = ("7", 8, 9)
A = ShopSpot("L1", "7", 8, 9, "Mageblood 80 divine")
B = ShopSpot("L2", "7", 0, 0, "Nimis 40 divine")
C = ShopSpot("L3", "8", 3, 3, "Headhunter 30 divine")


def test_the_marker_waits_for_the_next_area_load_after_the_travel():
    m = ShopMarker(show_s=60)
    assert m.travel_ok((A,), "Bob", now=0.0, log_live=True) is None
    assert m.shown is None
    assert m.area_entered(now=1.5) == ("show", (A,))
    # leaving the seller's hideout takes it down
    assert m.area_entered(now=30.0) == ("hide", None)
    assert m.area_entered(now=40.0) == ("", None)


def test_a_load_long_after_the_travel_is_not_the_sellers_hideout():
    m = ShopMarker(show_s=60)
    m.travel_ok((A,), "Bob", now=0.0, log_live=True)
    assert m.area_entered(now=shopgrid.ARM_S + 1) == ("", None)


def test_the_marker_times_out():
    m = ShopMarker(show_s=60)
    m.travel_ok((A,), "Bob", now=0.0, log_live=True)
    m.area_entered(now=1.0)
    assert m.tick(now=60.0) is False
    assert m.tick(now=61.0) is True
    assert m.shown is None
    assert m.tick(now=62.0) is False


def test_without_the_log_it_shows_as_soon_as_the_travel_lands():
    m = ShopMarker(show_s=60)
    assert m.travel_ok((A, B), "Bob", now=0.0, log_live=False) == (A, B)
    assert m.shown == (A, B)


def test_a_new_travel_while_marked_replaces_it_on_the_next_load():
    m = ShopMarker(show_s=60)
    m.travel_ok((A,), "Bob", now=0.0, log_live=True)
    m.area_entered(now=1.0)
    m.travel_ok((C,), "Eve", now=10.0, log_live=True)
    assert m.area_entered(now=11.0) == ("show", (C,))
    assert m.seller == "Eve"


def test_cancel_drops_an_armed_and_a_shown_marker():
    m = ShopMarker(show_s=60)
    m.travel_ok((A,), "Bob", now=0.0, log_live=True)
    assert m.cancel() is False
    assert m.area_entered(now=1.0) == ("", None)
    m.show_now((A,), now=0.0, seconds=10)
    assert m.cancel() is True


def test_the_sellers_next_item_joins_a_marker_still_waiting_for_the_hideout():
    m = ShopMarker(show_s=60)
    m.travel_ok((A,), "Bob", now=0.0, log_live=True)
    assert m.add(B, "Bob", now=1.0) == "armed"
    assert m.area_entered(now=2.0) == ("show", (A, B))


def test_the_sellers_next_item_joins_a_marker_on_screen_and_keeps_it_up():
    m = ShopMarker(show_s=60)
    m.travel_ok((A,), "Bob", now=0.0, log_live=True)
    m.area_entered(now=1.0)
    assert m.add(B, "Bob", now=55.0) == "shown"
    assert m.shown == (A, B)
    assert m.tick(now=70.0) is False  # a late arrival gets ADDED_MIN_S on screen
    assert m.tick(now=55.0 + shopgrid.ADDED_MIN_S) is True


@pytest.mark.parametrize(
    ("seller", "spot", "when"),
    [
        ("Eve", B, 1.0),  # someone else's item
        ("", B, 1.0),  # seller unknown
        ("Bob", A, 1.0),  # already marked
        ("Bob", B, 100.0),  # the marker is long gone
    ],
)
def test_other_items_do_not_join(seller, spot, when):
    m = ShopMarker(show_s=60)
    m.travel_ok((A,), "Bob", now=0.0, log_live=True)
    m.area_entered(now=0.5)
    if when > 60:
        m.tick(now=when)
    assert m.add(spot, seller, now=when) == ""


def test_nothing_joins_when_no_marker_is_pending():
    m = ShopMarker(show_s=60)
    assert m.add(B, "Bob", now=0.0) == ""
    m.travel_ok((A,), "Bob", now=0.0, log_live=True)
    m.tick(now=shopgrid.ARM_S + 1)  # the travel never loaded anywhere
    assert m.add(B, "Bob", now=shopgrid.ARM_S + 2) == ""
    assert m.seller == ""


def test_the_marker_holds_at_most_max_spots():
    m = ShopMarker(show_s=60, max_spots=2)
    m.travel_ok((A, B), "Bob", now=0.0, log_live=False)
    assert m.add(C, "Bob", now=1.0) == ""


def test_the_test_view_is_not_any_sellers():
    m = ShopMarker(show_s=60)
    m.show_now((A,), now=0.0, seconds=10)
    assert m.add(B, "", now=1.0) == ""


# ---------------------------------------------------------------- client log

# verbatim from a real LatestClient.txt (3.30): the seller's hideout load
REAL_LOAD = (
    "2026/11/27 12:52:09 129113515 1186a803 [DEBUG Client 32916] Generating level 60 "
    'area "HideoutTemplarLab" with seed 1'
)
REAL_ENTERED = (
    "2026/11/27 12:52:09 129114046 cffb06be [INFO Client 32916] : "
    "You have entered Cartographer's Hideout."
)


def test_an_area_load_line_names_the_area():
    assert parse_area(REAL_LOAD) == "HideoutTemplarLab"
    assert parse_area(REAL_LOAD + "\r") == "HideoutTemplarLab"


@pytest.mark.parametrize(
    "line",
    [
        REAL_ENTERED,
        '2026/11/27 12:52:09 1 2 [INFO Client 1] @From Seller: Generating level 1 area "x"',
        "",
    ],
)
def test_other_lines_are_not_area_loads(line):
    assert parse_area(line) is None


def test_latestclient_is_preferred_unless_it_is_stale(tmp_path):
    import os

    logs = tmp_path / "logs"
    logs.mkdir()
    assert logs_in(tmp_path) is None
    full = logs / "Client.txt"
    full.write_text("x")
    assert logs_in(tmp_path) == full
    latest = logs / "LatestClient.txt"
    latest.write_text("x")
    assert logs_in(tmp_path) == latest
    old = time.time() - 3600
    os.utime(latest, (old, old))
    assert logs_in(tmp_path) == full


def test_an_override_path_is_used_as_is(tmp_path):
    log = tmp_path / "Client.txt"
    assert clientlog.find_client_log((), str(log)) is None
    log.write_text("")
    assert clientlog.find_client_log((), str(log)) == log


def test_the_watcher_reports_loads_appended_after_it_started(tmp_path):
    log = tmp_path / "Client.txt"
    log.write_text(REAL_LOAD + "\n")  # history: never replayed
    areas: list[str] = []
    statuses: list[str | None] = []
    got = threading.Event()

    def on_area(area: str) -> None:
        areas.append(area)
        got.set()

    w = ClientLogWatcher((), on_area, statuses.append, override=str(log), poll_s=0.02)
    w.start()
    try:
        deadline = time.monotonic() + 5
        while not statuses and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.1)  # let it seek to the end
        with log.open("a", encoding="utf-8") as f:
            f.write(REAL_ENTERED + "\n")
            f.write(REAL_LOAD.replace("HideoutTemplarLab", "Hideout2"))  # half a line
            f.flush()
            time.sleep(0.1)
            f.write("\n")
        assert got.wait(5)
    finally:
        w.stop()
    assert statuses == [str(log)]
    assert areas == ["Hideout2"]


# -------------------------------------------------------------------- config


def write(path, text: str):
    path.write_text(text, encoding="utf-8")
    return path


def test_config_reads_the_section_and_the_saved_file_wins(tmp_path):
    cfg = write(
        tmp_path / "config.yaml",
        "shop_overlay:\n  seconds: 30\n  enabled: true\n"
        "  grid: {left: 300, top: 260, size: 640, width: 1920, height: 1080}\n",
    )
    c = load_config(cfg).shop_overlay
    assert (c.seconds, c.enabled, c.grid) == (30, True, ShopGrid(300, 260, 640, 1920, 1080))
    save(tmp_path / shopgrid.SHOP_OVERLAY_NAME, False, DEFAULT_GRID)
    c = load_config(cfg).shop_overlay
    assert (c.enabled, c.grid) == (False, DEFAULT_GRID)


@pytest.mark.parametrize(
    "body",
    [
        "shop_overlay:\n  colour: red\n",
        "shop_overlay:\n  seconds: 0\n",
        "shop_overlay:\n  enabled: maybe\n",
        "shop_overlay:\n  grid: {left: 1}\n",
    ],
)
def test_config_rejects_a_bad_section(tmp_path, body):
    with pytest.raises(ConfigError, match="shop_overlay"):
        load_config(write(tmp_path / "config.yaml", body))


def test_the_shipped_config_loads_with_the_default_grid():
    c = load_config("config.yaml").shop_overlay
    assert c.enabled is True
    assert c.grid is None or isinstance(c.grid, ShopGrid)


# ------------------------------------------------------------------- overlay

RECT = GameRect(x=0, y=0, w=2048, h=1152, pw=2560, ph=1440)


class FakeWindow:
    def __init__(self):
        self.visible = False
        self.shown: list[tuple] = []

    def show(self, rect, grid, spots, test=False, panel=None):
        self.visible = True
        self.shown.append((rect, grid, spots, test))
        self.panel = panel

    @property
    def last_cells(self):
        """[(listing id, tab, x, y)] of the latest drawing."""
        return [(s.listing_id, s.tab, s.x, s.y) for s in self.shown[-1][2]]

    def hide(self):
        self.visible = False


@pytest.fixture
def overlay(monkeypatch, tmp_path):
    from sniper import overlay as overlay_mod

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    monkeypatch.setattr(overlay_mod, "game_client_rect", lambda title: RECT)
    # no real mouse: the purchase-click watch stays off unless a test fakes it
    monkeypatch.setattr(overlay_mod, "mouse_state", lambda vk: None)
    bus = Bus()
    config = replace(make_config(), state_dir=tmp_path)
    ov = overlay_mod.Overlay(root, bus, config)
    ov._shop_window = FakeWindow()
    yield ov, bus
    root.destroy()


def alert(lid="L1", stash=STASH, seller="Bob"):
    from test_jackpot_sound import view

    return replace(view(lid), stash=stash, seller=seller)


def traveled(lid="L1", stash=STASH, seller="Bob"):
    return Traveled(alert(lid, stash, seller))


def arrived(v, others=()):
    """The bus event for a newly arrived alert `v`."""
    return AlertsChanged((v, *others), new_alert=True, new_view=v)


def test_a_landed_travel_marks_the_item_when_the_hideout_loads(overlay):
    ov, bus = overlay
    bus.put(ClientLogStatus("C:/PoE/logs/LatestClient.txt"))
    bus.put(traveled())
    bus.put(ClickOutcome("L1", True, ""))
    ov._drain_once()
    assert ov._shop_window.shown == []  # still in the old area
    bus.put(AreaEntered("HideoutTemplarLab"))
    ov._drain_once()
    ((rect, grid, spots, test),) = ov._shop_window.shown
    assert (rect, grid, test) == (RECT, DEFAULT_GRID, False)
    assert ov._shop_window.last_cells == [("L1", "7", 8, 9)]
    assert spots[0].caption == "Nimis"
    assert spots[0].colour == ""  # a normal alert: the marker's green
    bus.put(AreaEntered("MapWorldsStrand"))  # off to run the map
    ov._drain_once()
    assert ov._shop_window.visible is False


def test_without_the_log_the_mark_goes_up_when_the_travel_lands(overlay):
    ov, bus = overlay
    bus.put(traveled())
    bus.put(ClickOutcome("L1", True, ""))
    ov._drain_once()
    assert ov._shop_window.last_cells == [("L1", "7", 8, 9)]


@pytest.mark.parametrize(
    "events",
    [
        lambda: [traveled(), ClickOutcome("L1", False, "item_no_longer_available")],
        lambda: [traveled(stash=None), ClickOutcome("L1", True, "")],
        lambda: [traveled("L2"), ClickOutcome("L1", True, "")],
    ],
    ids=["travel failed", "position unknown", "another listing"],
)
def test_nothing_is_marked_without_a_landed_travel_and_a_position(overlay, events):
    ov, bus = overlay
    for ev in events():
        bus.put(ev)
    ov._drain_once()
    assert ov._shop_window.shown == []


def test_the_sellers_other_alerts_are_marked_with_the_one_traveled_to(overlay):
    ov, bus = overlay
    bus.put(arrived(alert("L2", ("7", 0, 0))))
    bus.put(arrived(alert("L3", ("8", 3, 3), seller="Eve")))  # someone else
    bus.put(arrived(alert("L4", None)))  # the same seller, but no known cell
    bus.put(arrived(alert("L1")))
    bus.put(traveled("L1"))
    bus.put(ClickOutcome("L1", True, ""))
    ov._drain_once()
    assert ov._shop_window.last_cells == [("L1", "7", 8, 9), ("L2", "7", 0, 0)]


def test_a_same_seller_alert_known_sold_or_long_ago_is_left_out(overlay, monkeypatch):
    from sniper import overlay as overlay_mod

    ov, bus = overlay
    bus.put(arrived(alert("L2", ("7", 0, 0))))
    bus.put(traveled("L2"))
    bus.put(ClickOutcome("L2", False, "item_no_longer_available"))
    ov._drain_once()
    real = time.monotonic
    monkeypatch.setattr(overlay_mod.time, "monotonic", lambda: real() - shopgrid.SAME_SELLER_S - 5)
    bus.put(arrived(alert("L3", ("7", 1, 1))))  # seen "long ago"
    ov._drain_once()
    monkeypatch.setattr(overlay_mod.time, "monotonic", real)
    bus.put(traveled("L1"))
    bus.put(ClickOutcome("L1", True, ""))
    ov._drain_once()
    assert ov._shop_window.last_cells == [("L1", "7", 8, 9)]


def test_a_sellers_alert_arriving_before_the_hideout_loads_is_marked(overlay):
    ov, bus = overlay
    bus.put(ClientLogStatus("C:/PoE/logs/LatestClient.txt"))
    bus.put(traveled("L1"))
    bus.put(ClickOutcome("L1", True, ""))
    bus.put(arrived(alert("L2", ("7", 0, 0))))
    bus.put(AreaEntered("HideoutTemplarLab"))
    ov._drain_once()
    assert ov._shop_window.last_cells == [("L1", "7", 8, 9), ("L2", "7", 0, 0)]


def test_a_sellers_alert_arriving_in_the_hideout_is_drawn_at_once(overlay):
    ov, bus = overlay
    bus.put(ClientLogStatus("C:/PoE/logs/LatestClient.txt"))
    bus.put(traveled("L1"))
    bus.put(ClickOutcome("L1", True, ""))
    bus.put(AreaEntered("HideoutTemplarLab"))
    ov._drain_once()
    assert len(ov._shop_window.shown) == 1
    bus.put(arrived(alert("L3", ("8", 3, 3), seller="Eve")))  # not this shop
    ov._drain_once()
    assert len(ov._shop_window.shown) == 1
    bus.put(arrived(alert("L2", ("7", 0, 0))))
    ov._drain_once()
    assert ov._shop_window.last_cells == [("L1", "7", 8, 9), ("L2", "7", 0, 0)]


def test_switched_off_nothing_is_marked_and_the_choice_is_saved(overlay, tmp_path):
    ov, bus = overlay
    ov._set_shop_enabled(False)
    bus.put(traveled())
    bus.put(ClickOutcome("L1", True, ""))
    ov._drain_once()
    assert ov._shop_window.shown == []
    assert load_saved(tmp_path / shopgrid.SHOP_OVERLAY_NAME)["enabled"] is False


def test_a_calibrated_grid_is_what_gets_drawn(overlay):
    ov, bus = overlay
    mine = ShopGrid(300, 260, 640, 1920, 1080)
    ov._shop_grid = mine
    bus.put(traveled())
    bus.put(ClickOutcome("L1", True, ""))
    ov._drain_once()
    assert ov._shop_window.shown[0][1] == mine


def test_typed_grid_numbers_are_saved_from_the_settings_panel(overlay, tmp_path):
    ov, _ = overlay
    ov._open_tuning()
    boxes = ov._shop_fields
    for key, value in (("left", "300"), ("top", "260"), ("size", "640"), ("at", "1920x1080")):
        boxes[key].delete(0, "end")
        boxes[key].insert(0, value)
    ov._shop_fields_changed()
    assert ov._shop_grid == ShopGrid(300, 260, 640, 1920, 1080)
    assert load_saved(tmp_path / shopgrid.SHOP_OVERLAY_NAME)["grid"] == ov._shop_grid
    boxes["size"].delete(0, "end")
    boxes["size"].insert(0, "5")  # not a grid: refused, the old one stays
    ov._shop_fields_changed()
    assert ov._shop_grid == ShopGrid(300, 260, 640, 1920, 1080)
    assert "not saved" in ov._shop_note.cget("text")


def test_calibration_saves_the_clicked_corners(overlay, tmp_path):
    ov, _ = overlay
    ov._shop_calibrate()
    cal = ov._calibrator
    # Tk pixels are 0.8 of physical here (a 125% display): clicks are scaled.
    # The handlers are driven directly - synthetic Tk clicks are dropped when
    # the window is not mapped yet, which made this flaky in the full run.
    for x, y in ((412, 345), (1262, 1195)):
        cal._click(SimpleNamespace(x=round(x * 0.8), y=round(y * 0.8)))
    assert cal._grid is not None
    cal._finish(cal._grid)  # what Enter does
    g = ov._shop_grid
    assert (g.width, g.height) == (2560, 1440)
    assert g.left == pytest.approx(412, abs=1)
    assert g.size == pytest.approx(850, abs=2)
    assert load_saved(tmp_path / shopgrid.SHOP_OVERLAY_NAME)["grid"] == g


# ------------------------------------------------------- box labels in the app


def test_a_box_takes_its_alert_tiers_colour():
    from sniper import overlay as overlay_mod
    from sniper.overlay import _shop_spot
    from sniper.shopoverlay import MARK, box_colour

    normal = alert()
    jackpot = replace(normal, jackpot=True)
    super_ = replace(normal, jackpot=True, super_jackpot=True)
    mega = replace(super_, mega_jackpot=True)
    colours = [box_colour(_shop_spot(v)) for v in (normal, jackpot, super_, mega)]
    assert colours == [
        MARK,
        overlay_mod.JACKPOT_TIER.accent,
        overlay_mod.SUPER_TIER.accent,
        overlay_mod.MEGA_TIER.accent,
    ]


def test_the_marker_reports_its_boxes_while_armed_or_up_only():
    m = ShopMarker(60)
    a, b = ShopSpot("A", "7", 0, 0), ShopSpot("B", "7", 1, 1)
    m.travel_ok((a, b), "Bob", 0.0, log_live=True)
    assert m.boxes(1.0) == (a, b)  # armed: waiting for the hideout
    assert m.boxes(shopgrid.ARM_S + 1) == ()  # the hideout never loaded
    m.travel_ok((a, b), "Bob", 100.0, log_live=False)
    assert m.boxes(101.0) == (a, b)  # on screen
    m.cancel()
    assert m.boxes(101.0) == ()


def two_boxes(ov, bus, l2_jackpot=False):
    """Bob's L2 alerted, then the travel to his L1 landed: two boxes."""
    from sniper.bus import FeedEntry, ListingSeen

    for lid in ("L2", "L1"):
        bus.put(ListingSeen(FeedEntry(lid, "Foil Nimis", 80, "divine", 80.0, 1, "alert")))
    l2 = replace(alert("L2", ("7", 0, 0)), jackpot=l2_jackpot)
    bus.put(arrived(l2, others=(alert("L1"),)))
    bus.put(traveled("L1"))
    bus.put(ClickOutcome("L1", True, ""))
    ov._drain_once()


def test_two_boxes_label_the_apps_listings_like_the_game(overlay):
    from sniper import overlay as overlay_mod
    from sniper.shopoverlay import MARK

    ov, bus = overlay
    two_boxes(ov, bus, l2_jackpot=True)
    assert ov._shop_boxes == {"L1": 1, "L2": 2}
    ov._root.update_idletasks()
    # the card holds the traveled listing: box 1, a normal alert's green
    assert ov._stash_where.cget("text").startswith("Box 1")
    assert ov._stash_where.cget("fg") == MARK
    # history rows: a "BOX n" badge in the box's colour over the AGE column,
    # mid row - never after the reward name, where the window edge cut it off
    badges = {ov._feed_badges[i].cget("text"): ov._feed_badges[i] for i in range(2)}
    assert set(badges) == {"BOX 1", "BOX 2"}
    assert badges["BOX 2"].cget("bg") == overlay_mod.JACKPOT_TIER.accent
    mono = ov._font("mono", 9)
    age_col = 6 + mono.measure(" " * overlay_mod.FEED_AGE_COL)
    reward_col = 6 + mono.measure(" " * (overlay_mod.FEED_AGE_COL + 10))
    for badge in badges.values():
        x = int(badge.place_info()["x"])
        assert x == age_col and x + badge.winfo_reqwidth() < reward_col
    assert all("box" not in ov._feed_rows[i].cget("text").lower() for i in range(2))
    assert all("ago" not in ov._feed_rows[i].cget("text") for i in range(2))
    # the runner band for L2 (a jackpot) carries a number badge in the
    # jackpot colour its box has in game
    badges = [
        w
        for band in ov._runners.winfo_children()
        for w in band.winfo_children()
        if isinstance(w, tk.Label) and w.cget("text").strip() == "2"
    ]
    assert [b.cget("bg") for b in badges] == [overlay_mod.JACKPOT_TIER.accent]


def test_the_labels_go_when_the_marker_does(overlay):
    ov, bus = overlay
    two_boxes(ov, bus)
    bus.put(AreaEntered("MapWorldsStrand"))  # left the hideout
    ov._drain_once()
    assert ov._shop_boxes == {}
    assert not ov._stash_where.cget("text").startswith("Box")
    assert not any(b.winfo_manager() for b in ov._feed_badges)


def test_a_single_box_gets_no_label(overlay):
    ov, bus = overlay
    bus.put(traveled())
    bus.put(ClickOutcome("L1", True, ""))
    ov._drain_once()
    assert ov._shop_window.last_cells == [("L1", "7", 8, 9)]
    assert ov._shop_boxes == {}


# ------------------------------------------------------ the card by each box


def test_the_card_names_the_tier_reward_price_ev_score_and_difficulty():
    from sniper.overlay import _shop_spot

    jackpot = _shop_spot(replace(alert(), jackpot=True))
    assert (jackpot.title, jackpot.caption, jackpot.price) == ("★ JACKPOT", "Nimis", "80d")
    assert jackpot.stats == "EV +80d  ·  Score +145  ·  Diff 55"
    super_ = _shop_spot(replace(alert(), jackpot=True, super_jackpot=True))
    assert super_.title == "★★ SUPER JACKPOT"
    mega = _shop_spot(replace(alert(), jackpot=True, super_jackpot=True, mega_jackpot=True))
    assert mega.title == "★★★ SUPER MEGA JACKPOT"
    normal = _shop_spot(replace(alert(), amount=300, currency="chaos", net_div=None))
    assert (normal.title, normal.price) == ("", "300 chaos")
    assert normal.stats == "EV ?d  ·  Score ?  ·  Diff 55"
    assert _shop_spot(replace(alert(), generic=True)).stats == ""  # none apply


@pytest.fixture
def drawn(monkeypatch):
    """A real marker window that draws on its canvas but is never shown."""
    from sniper import shopoverlay

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    win = shopoverlay.ShopMarkerWindow(root)
    win._hwnd = win._hwnd or 1
    monkeypatch.setattr(
        shopoverlay,
        "win32gui",
        SimpleNamespace(ShowWindow=lambda *a: None, SetWindowPos=lambda *a: None),
    )
    monkeypatch.setattr(
        shopoverlay,
        "win32con",
        SimpleNamespace(
            SW_SHOWNOACTIVATE=4, SW_HIDE=0, HWND_TOPMOST=-1, SWP_NOACTIVATE=0, SWP_SHOWWINDOW=0
        ),
    )
    yield win
    root.destroy()


def card_spot(lid, x, y, title="", colour=""):
    return ShopSpot(
        lid, "Tab name", x, y, "Nimis", "80d", "EV +28d  ·  Score +52  ·  Diff 55", title, colour
    )


def cards(c, n_boxes):
    return {n: c.bbox(f"card{n}") for n in range(1, n_boxes + 1)}


def box_rects(spots):
    return [
        tuple(v * RECT.w / RECT.pw for v in cell_box(DEFAULT_GRID, RECT.pw, RECT.ph, s.x, s.y))
        for s in spots
    ]


def overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def test_a_card_reads_tier_then_reward_and_price_then_the_numbers(drawn):
    spots = (card_spot("A", 8, 9, "★★ SUPER JACKPOT", "#ffc233"), card_spot("B", 2, 2))
    drawn.show(RECT, DEFAULT_GRID, spots)
    c = drawn._canvas
    texts = {c.itemcget(i, "text") for i in c.find_withtag("card1") if c.type(i) == "text"}
    assert texts == {"1  ★★ SUPER JACKPOT", "Nimis   80d", "EV +28d  ·  Score +52  ·  Diff 55"}
    texts = {c.itemcget(i, "text") for i in c.find_withtag("card2") if c.type(i) == "text"}
    assert texts == {"2", "Nimis   80d", "EV +28d  ·  Score +52  ·  Diff 55"}
    every = " ".join(c.itemcget(i, "text") for i in c.find_all() if c.type(i) == "text")
    assert "Tab name" not in every  # the tab is not worth the room


def test_a_single_normal_box_has_no_header(drawn):
    drawn.show(RECT, DEFAULT_GRID, (card_spot("A", 8, 9),))
    c = drawn._canvas
    texts = [c.itemcget(i, "text") for i in c.find_all() if c.type(i) == "text"]
    assert texts == ["Nimis   80d", "EV +28d  ·  Score +52  ·  Diff 55"]


@pytest.mark.parametrize(
    "cells",
    [
        [(5, 6), (6, 6)],  # side by side: the reported overlap
        [(5, 6), (5, 7)],  # one above the other
        [(4, 4), (5, 4), (4, 5), (5, 5), (6, 4)],  # a crowded cluster
        [(3, 0), (4, 0), (5, 0), (6, 0)],  # a row along the top
        [(0, 5), (0, 6), (11, 5), (11, 6)],  # both edges of the grid
    ],
)
def test_cards_never_overlap_each_other_or_any_marked_box(drawn, cells):
    spots = tuple(card_spot(str(i), x, y) for i, (x, y) in enumerate(cells))
    drawn.show(RECT, DEFAULT_GRID, spots)
    rects = cards(drawn._canvas, len(spots))
    for n, r in rects.items():
        assert r[0] >= 0 and r[1] >= 0 and r[2] <= RECT.w and r[3] <= RECT.h
        for m, q in rects.items():
            assert m == n or not overlap(r, q), (n, m)
        for box in box_rects(spots):
            assert not overlap(r, box), n


def test_a_card_by_its_box_points_at_it_and_a_card_moved_away_is_joined_by_a_line():
    from sniper.shopoverlay import place_cards

    grid = (400, 300, 1300, 1200)
    left = (500, 500, 575, 575)
    right = (575, 500, 650, 575)
    placed = place_cards([left, right], [(240, 70), (240, 70)], (2560, 1440), 10, grid)
    assert [join for _x, _y, join in placed] == ["pointer", "pointer"]
    (_lx, ly, _), (_rx, ry, _) = placed
    assert ly + 70 <= left[1] and ry >= right[3]  # one above, the other below
    # boxes packed all around: no room beside any, so the margin
    ring = [
        (500 + 75 * i, 500 + 75 * j, 575 + 75 * i, 575 + 75 * j) for i in range(4) for j in range(4)
    ]
    placed = place_cards(ring, [(240, 70)] * len(ring), (2560, 1440), 10, grid)
    assert "line" in {join for *_xy, join in placed}
    for x, _y, join in placed:
        if join == "line":
            assert x + 240 <= grid[0] or x >= grid[2]  # beside the grid, not on it


def test_a_card_stays_inside_a_small_window(drawn):
    narrow = GameRect(x=0, y=0, w=400, h=1152, pw=500, ph=1440)
    drawn.show(narrow, DEFAULT_GRID, (card_spot("A", 0, 0, "★ JACKPOT", "#ff3df5"),))
    x0, y0, x1, y1 = drawn._canvas.bbox("card1")
    # (Tk's bbox counts half the 2px outline and pads a pixel)
    assert x0 >= -2 and y0 >= -2 and x1 <= narrow.w + 2


# ------------------------------------- a sold listing must not leave a marker


def test_dropping_the_traveled_item_cancels_the_marker():
    m = ShopMarker(60)
    a, b = ShopSpot("A", "7", 0, 0), ShopSpot("B", "7", 1, 1)
    m.travel_ok((a, b), "Bob", 0.0, log_live=True)
    assert m.drop("A") == "cancelled"
    assert m.area_entered(1.0) == ("", None)  # nothing left to show anywhere
    assert m.boxes(1.0) == ()


def test_dropping_another_item_keeps_the_rest():
    m = ShopMarker(60)
    a, b = ShopSpot("A", "7", 0, 0), ShopSpot("B", "7", 1, 1)
    m.travel_ok((a, b), "Bob", 0.0, log_live=True)
    assert m.drop("B") == "dropped"
    assert m.drop("Z") == ""
    assert m.area_entered(1.0) == ("show", (a,))
    m.add(b, "Bob", 2.0)
    assert m.drop("B") == "redraw"
    assert m.shown == (a,)


def test_a_sold_listing_disarms_the_marker_before_any_area_loads(overlay):
    """The bug: the first "travel sent" armed the marker, the trade site
    then said the item was sold, and the next area load (your own hideout)
    put the box up over the wrong place for a minute."""
    ov, bus = overlay
    bus.put(ClientLogStatus("C:/PoE/logs/LatestClient.txt"))
    bus.put(traveled())
    bus.put(ClickOutcome("L1", True, ""))
    bus.put(ClickOutcome("L1", False, "item_no_longer_available"))
    bus.put(AreaEntered("HideoutRemidusMonastery_"))
    ov._drain_once()
    assert ov._shop_window.shown == []


def test_a_sold_listing_takes_a_marker_already_up_down(overlay):
    ov, bus = overlay
    bus.put(traveled())
    bus.put(ClickOutcome("L1", True, ""))  # no client log: up at once
    ov._drain_once()
    assert ov._shop_window.visible is True
    bus.put(ClickOutcome("L1", False, "item_no_longer_available"))
    ov._drain_once()
    assert ov._shop_window.visible is False
    assert ov._shop_marker.shown is None


def test_another_marked_item_sold_is_redrawn_without_it(overlay):
    ov, bus = overlay
    bus.put(arrived(alert("L2", ("7", 0, 0))))
    bus.put(traveled("L1"))
    bus.put(ClickOutcome("L1", True, ""))
    ov._drain_once()
    assert ov._shop_window.last_cells == [("L1", "7", 8, 9), ("L2", "7", 0, 0)]
    bus.put(ClickOutcome("L2", False, "row_gone"))
    ov._drain_once()
    assert ov._shop_window.visible is True
    assert ov._shop_window.last_cells == [("L1", "7", 8, 9)]


def test_a_failure_that_is_not_a_sale_leaves_the_marker(overlay):
    """A second press right after a travel is refused ("travel just sent")
    while that travel is still on its way: the marker for it must stay."""
    ov, bus = overlay
    bus.put(traveled())
    bus.put(ClickOutcome("L1", True, ""))
    bus.put(ClickOutcome("L1", False, "travel just sent - click again to re-travel"))
    ov._drain_once()
    assert ov._shop_window.visible is True


# ------------------------------------------------------- the mods panel
#
# Measured on the same 2560x1440 capture: the Merchant window's frame ends at
# x 1300, the inventory starts at x 1680, the Merchant title is at y 240.


def test_the_panel_fills_the_strip_between_the_merchant_window_and_the_inventory():
    x0, y0, x1, y1 = shopgrid.panel_box(DEFAULT_GRID, 2560, 1440)
    assert 1300 <= x0 <= 1320
    assert 1660 <= x1 <= 1680
    assert y0 == pytest.approx(240)
    assert y1 == pytest.approx(1440 - shopgrid.PANEL_BOTTOM)


def test_the_panel_scales_with_the_game_like_the_rest_of_the_ui():
    big = shopgrid.panel_box(DEFAULT_GRID, 2560, 1440)
    small = shopgrid.panel_box(DEFAULT_GRID, 1920, 1080)
    assert small == pytest.approx(tuple(v * 0.75 for v in big))


def test_a_narrow_strip_gives_a_readable_panel_over_the_inventory():
    """16:10 leaves less room right of the Merchant window: the panel keeps
    its minimum width (it only shows until the purchase) and stays on screen."""
    x0, _y0, x1, _y1 = shopgrid.panel_box(DEFAULT_GRID, 1600, 1200)
    s = 1200 / 1440
    assert x1 - x0 == pytest.approx(shopgrid.PANEL_MIN_W * s)
    assert x0 >= 0 and x1 <= 1600
    left, _top, size = place(DEFAULT_GRID, 1600, 1200)
    assert x0 >= left + size  # still right of the grid


def test_cards_keep_clear_of_the_panel():
    from sniper.shopoverlay import place_cards

    box = (900.0, 500.0, 960.0, 560.0)
    panel = (0.0, 0.0, 2000.0, 495.0)  # everything above the box is taken
    ((x, y, _join),) = place_cards([box], [(200.0, 60.0)], (2560, 1440), 10, box, (panel,))
    assert not overlap((x, y, x + 200, y + 60), panel)


def test_the_panel_toggle_is_saved_and_read_back(tmp_path):
    cfg = write(tmp_path / "config.yaml", "shop_overlay:\n  panel: true\n")
    assert load_config(cfg).shop_overlay.panel is True
    save(tmp_path / shopgrid.SHOP_OVERLAY_NAME, True, None, panel=False)
    assert load_config(cfg).shop_overlay.panel is False
    with pytest.raises(ConfigError, match="panel"):
        load_config(write(tmp_path / "bad.yaml", "shop_overlay:\n  panel: maybe\n"))


def test_the_settings_toggle_switches_the_panel_and_saves_it(overlay, tmp_path):
    ov, _bus = overlay
    ov._open_tuning()
    button, click = ov._shop_panel_toggle
    assert button.cget("text") == "☑ On"
    click()
    assert ov._shop_panel is False and button.cget("text") == "☐ Off"
    assert load_saved(tmp_path / shopgrid.SHOP_OVERLAY_NAME)["panel"] is False


def land(ov, bus, v):
    """Travel to `v`, the click lands, the hideout loads (no client log)."""
    bus.put(Traveled(v))
    bus.put(ClickOutcome(v.listing_id, True, ""))
    ov._drain_once()


def panel_texts(ov, v) -> list[str]:
    """Every label's text in the panel the overlay builds for `v`."""
    frame = tk.Frame(ov._root)
    ov._fill_travel_panel(frame, v, 380, 1440)
    out = []

    def walk(w):
        for child in w.winfo_children():
            if isinstance(child, tk.Label):
                out.append(child.cget("text"))
            walk(child)

    walk(frame)
    frame.destroy()
    return out


def test_the_marker_carries_the_panel_for_the_alert_traveled_to(overlay):
    ov, bus = overlay
    land(ov, bus, alert())
    assert ov._shop_window.panel is not None
    ov._shop_panel = False  # switched off: boxes only
    land(ov, bus, alert("L2"))
    assert ov._shop_window.panel is None


def test_the_panel_is_the_alert_card_without_the_history(overlay):
    ov, _bus = overlay
    v = replace(
        alert(),
        amount=150,
        currency="divine",
        mods=(
            ("Area contains an additional Legion Encounter", "×2", "red"),
            ("Monsters fire 2 additional Projectiles", "", "none"),
        ),
        pairings=(("Legion + melee-range only", "Makes the Legion much harder", 2.0),),
        risks=(("Legion + melee-range only", "Packs often outlast the encounter", 0.25),),
        fail_chance=0.25,
    )
    texts = panel_texts(ov, v)
    assert "Nimis" in texts
    assert "150 divine" in texts  # price AND currency
    assert "EV · 25% FAIL" in texts
    assert "☠  LEGION + MELEE-RANGE ONLY  ×2" in texts
    assert "⚠  LEGION + MELEE-RANGE ONLY  ·  25% FAIL" in texts
    assert "Area contains an additional Legion Encounter" in texts
    assert "Monsters fire 2 additional Projectiles" in texts
    assert not any("RECENT" in t or "WATCHING" in t for t in texts)


def test_the_panel_flags_a_currency_mismatch(overlay):
    ov, _bus = overlay
    v = replace(alert(), amount=150, currency="chaos", mismatch=True)
    texts = panel_texts(ov, v)
    assert "⚠  CURRENCY MISMATCH: CHAOS ≠ ref DIVINE" in texts
    assert "150 chaos" in texts


class Mouse:
    """A scripted primary button and cursor for the purchase-click watch."""

    def __init__(self):
        self.down = False
        self.at = (0, 0)

    def __call__(self, vk):
        return self.down, self.at


def box_one(ov):
    """Box 1 at (100-140, 100-140) while the marker is up."""
    ov._shop_window.box_at = lambda x, y: (
        1 if ov._shop_window.visible and 100 <= x <= 140 and 100 <= y <= 140 else None
    )


@pytest.fixture
def buying(overlay, monkeypatch):
    """The marker up over box 1; a scripted mouse."""
    from sniper import overlay as overlay_mod

    ov, bus = overlay
    mouse = Mouse()
    monkeypatch.setattr(overlay_mod, "mouse_state", mouse)
    monkeypatch.setattr(overlay_mod, "primary_button_vk", lambda: 1)
    box_one(ov)
    land(ov, bus, alert())
    assert ov._shop_window.visible and ov._buy_watch_id is not None

    def step(down, at):
        mouse.down, mouse.at = down, at
        ov._buy_watch()

    return ov, step


def test_a_click_in_the_box_takes_every_overlay_down(buying):
    ov, step = buying
    step(False, (120, 120))
    step(True, (120, 120))
    assert ov._shop_window.visible  # pressed, not yet clicked
    step(False, (121, 119))
    assert ov._shop_window.visible is False
    assert ov._shop_marker.shown is None
    assert ov._buy_watch_id is None  # nothing left to watch


@pytest.mark.parametrize(
    "steps",
    [
        [(True, (10, 10)), (False, (120, 120))],  # pressed elsewhere, released on it
        [(True, (120, 120)), (False, (300, 300))],  # dragged off the box
        [(True, (10, 10)), (False, (10, 10))],  # a click somewhere else
    ],
    ids=["pressed outside", "dragged away", "elsewhere"],
)
def test_other_clicks_leave_the_overlays_up(buying, steps):
    ov, step = buying
    step(False, (0, 0))
    for down, at in steps:
        step(down, at)
    assert ov._shop_window.visible
    assert ov._buy_watch_id is not None


def test_a_button_already_held_when_the_marker_appears_does_not_count(overlay, monkeypatch):
    from sniper import overlay as overlay_mod

    ov, bus = overlay
    mouse = Mouse()
    mouse.down, mouse.at = True, (120, 120)  # held through the loading screen
    monkeypatch.setattr(overlay_mod, "mouse_state", mouse)
    monkeypatch.setattr(overlay_mod, "primary_button_vk", lambda: 1)
    box_one(ov)
    land(ov, bus, alert())
    mouse.down = False
    ov._buy_watch()
    assert ov._shop_window.visible


def test_the_purchase_is_logged(buying, monkeypatch):
    from sniper import overlay as overlay_mod

    ov, step = buying
    logged = []
    monkeypatch.setattr(overlay_mod, "event", lambda name, **f: logged.append((name, f)))
    step(False, (120, 120))
    step(True, (120, 120))
    step(False, (120, 120))
    names = [n for n, _f in logged]
    assert "shop_marker_bought" in names
    assert dict(logged)["shop_marker_hidden"]["reason"] == "bought"


def test_the_window_knows_which_box_is_under_a_point(drawn):
    spots = (card_spot("A", 8, 9), card_spot("B", 2, 2))
    drawn.show(RECT, DEFAULT_GRID, spots)
    x0, y0, x1, y1 = box_rects(spots)[0]
    assert drawn.box_at((x0 + x1) / 2, (y0 + y1) / 2) == 1
    bx0, by0, bx1, by1 = box_rects(spots)[1]
    assert drawn.box_at((bx0 + bx1) / 2, (by0 + by1) / 2) == 2
    assert drawn.box_at(5, 5) is None
    drawn.hide()
    assert drawn.box_at((x0 + x1) / 2, (y0 + y1) / 2) is None


def test_the_window_draws_the_panel_in_the_strip_and_no_card_covers_it(drawn):
    built = []

    def build(frame, width, h):
        built.append((width, h))
        tk.Label(frame, text="mods", height=4).pack()

    spots = (card_spot("A", 11, 4), card_spot("B", 11, 5), card_spot("C", 10, 4))
    drawn.show(RECT, DEFAULT_GRID, spots, panel=build)
    c = drawn._canvas
    (item,) = c.find_withtag("panel")
    px, py = c.coords(item)
    sx = RECT.w / RECT.pw
    x0, y0, x1, _y1 = shopgrid.panel_box(DEFAULT_GRID, RECT.pw, RECT.ph)
    assert (px, py) == pytest.approx((x0 * sx, y0 * sx))
    assert built[0][0] == pytest.approx((x1 - x0) * sx)
    panel = (px, py, px + float(c.itemcget(item, "width")), py + float(c.itemcget(item, "height")))
    for n in range(1, 4):
        assert not overlap(c.bbox(f"card{n}"), panel)
    drawn.hide()
    assert c.find_withtag("panel") == ()


def test_a_long_panel_is_rebuilt_smaller_until_it_fits(drawn):
    scales = []

    def build(frame, width, h):
        scales.append(h)
        # taller than the strip unless built at the smallest scale
        tk.Frame(frame, height=2000 if h > RECT.h * 0.7 else 100).pack()

    drawn.show(RECT, DEFAULT_GRID, (card_spot("A", 8, 9),), panel=build)
    assert len(scales) == 4 and scales[-1] == pytest.approx(RECT.h * 0.68)
