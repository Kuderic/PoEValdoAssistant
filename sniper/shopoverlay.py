"""The in-game shop marker window and the two-click grid calibration.

The marker is a borderless, always-on-top Tk window laid exactly over the
game's client area. Its background is a transparent colour key, so only the
drawn box shows; WS_EX_TRANSPARENT makes every click fall through to the
game and WS_EX_NOACTIVATE keeps the keyboard with the game - it never takes
focus, and it never sends the game anything. It only draws.

It shows over windowed / borderless-fullscreen PoE; exclusive fullscreen
draws over everything and hides it.

Tk thread only.
"""

from __future__ import annotations

import contextlib
import tkinter as tk
from collections.abc import Callable

from sniper.gamewindow import GameRect
from sniper.logging_setup import event
from sniper.shopgrid import (
    ShopGrid,
    ShopSpot,
    cell_box,
    from_corners,
    grid_side,
    panel_box,
    place,
)

try:
    import win32con
    import win32gui
except ImportError:  # non-Windows dev machine: the marker is a no-op
    win32gui = None
    win32con = None

KEY = "#010203"  # the colour key: pixels this colour are see-through
MARK = "#39ff88"  # a normal alert's box (a jackpot tier's box takes its colour)
MARK_EDGE = "#000000"  # a dark halo so the box reads on any item art
GRID = "#ffd34d"  # the grid's outline (and every cell, in the test view)
LABEL_BG = "#0b0e11"
LABEL_FG = "#f2f4f5"
STATS_FG = "#b9c3cc"  # the card's EV · Score · Diff line, a step under the name
PANEL_BG = "#12171c"  # the mods panel: the app's own dark card colour
PANEL_EDGE = "#2a333c"
# the mods panel is built at these font scales in turn until it fits the
# height beside the Merchant window (a map with many long mods)
PANEL_SCALES = (1.0, 0.88, 0.78, 0.68)
# what fills the mods panel: (frame, its width, the game height to scale
# fonts by), all in Tk pixels. The overlay supplies it; this module only
# places the frame.
PanelBuilder = Callable[[tk.Frame, float, float], None]
# tier order for who gets the best card spot (ShopSpot.title's first word)
TIER_RANK = {"": 0, "JACKPOT": 1, "SUPER JACKPOT": 2, "SUPER MEGA JACKPOT": 3}


def _rank(spot: ShopSpot) -> int:
    return TIER_RANK.get(spot.title.lstrip("★ "), 0)


def box_colour(spot: ShopSpot) -> str:
    """A box's colour: its alert tier's (ShopSpot.colour, the app's jackpot
    colours), green for a normal alert. The app shows the same colour."""
    return spot.colour or MARK


Rect = tuple[float, float, float, float]  # x0, y0, x1, y1


def _hits(a: Rect, b: Rect, margin: float = 0.0) -> bool:
    return (
        a[0] < b[2] + margin
        and b[0] < a[2] + margin
        and a[1] < b[3] + margin
        and b[1] < a[3] + margin
    )


def place_cards(
    boxes: list[Rect],
    sizes: list[tuple[float, float]],
    bounds: tuple[float, float],
    gap: float,
    grid: Rect,
    avoid: tuple[Rect, ...] = (),
) -> list[tuple[float, float, str]]:
    """Where each box's card goes: (left, top, how it joins its box), in
    the order given (the caller puts the most important first, so it gets
    the best spot). A card never covers another card or ANY marked box, and
    stays inside `bounds`.

    It goes right next to its box when there is room - above, below, flush
    left/right above or below, beside - joined by a pointer ("pointer").
    When the boxes are too crowded for that, it goes in the margin beside
    the shop grid (the side nearer its box first), as close to its box's
    height as it fits, joined by a line ("line"). No card goes over the
    `avoid` rects either (the mods panel)."""
    width, height = bounds
    placed: list[Rect] = list(avoid)
    out: list[tuple[float, float, str]] = []

    def clamp(x: float, y: float, w: float, h: float) -> tuple[float, float]:
        return min(max(x, 0.0), max(0.0, width - w)), min(max(y, 0.0), max(0.0, height - h))

    def free(r: Rect) -> bool:
        return (
            r[0] >= 0
            and r[1] >= 0
            and r[2] <= width
            and r[3] <= height
            and not any(_hits(r, q, gap / 2) for q in placed)
            and not any(_hits(r, o) for o in boxes)
        )

    for box, (w, h) in zip(boxes, sizes, strict=True):
        x0, y0, x1, y1 = box
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        choice = None
        for x, y in (
            (cx - w / 2, y0 - gap - h),  # above
            (cx - w / 2, y1 + gap),  # below
            (x0, y0 - gap - h),
            (x1 - w, y0 - gap - h),
            (x0, y1 + gap),
            (x1 - w, y1 + gap),
            (x1 + gap, cy - h / 2),  # right
            (x0 - gap - w, cy - h / 2),  # left
        ):
            x, y = clamp(x, y, w, h)
            if free((x, y, x + w, y + h)):
                choice = (x, y, "pointer")
                break
        if choice is None:
            left_x = grid[0] - 2 * gap - w
            right_x = grid[2] + 2 * gap
            sides = [left_x, right_x] if cx < (grid[0] + grid[2]) / 2 else [right_x, left_x]
            for x in sides:
                # nearest free height to the box's own, searching outwards
                for k in range(0, int(height)):
                    step = (k + 1) // 2 * (1 if k % 2 else -1) * 2
                    y = cy - h / 2 + step
                    r = (x, y, x + w, y + h)
                    if free(r):
                        choice = (x, y, "line")
                        break
                    if y < -h and y + h > height + h:
                        break
                if choice:
                    break
        if choice is None:  # nowhere free at all: above it regardless
            x, y = clamp(cx - w / 2, y0 - gap - h, w, h)
            choice = (x, y, "pointer")
        x, y, _join = choice
        placed.append((x, y, x + w, y + h))
        out.append(choice)
    return out


def _px(h: int, at_1440: float) -> int:
    """A stroke / font size that scales with the game's height."""
    return max(1, round(at_1440 * h / 1440))


class ShopMarkerWindow:
    def __init__(self, root: tk.Misc, font_family: str = "Segoe UI"):
        self._family = font_family
        win = tk.Toplevel(root)
        win.withdraw()  # never mapped by Tk: shown with SW_SHOWNOACTIVATE
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.config(bg=KEY)
        with contextlib.suppress(tk.TclError):  # not Windows
            win.attributes("-transparentcolor", KEY)
        self._canvas = tk.Canvas(win, bg=KEY, highlightthickness=0, bd=0)
        self._canvas.pack(fill="both", expand=True)
        win.update_idletasks()
        self._win = win
        self._hwnd = 0
        if win32gui is not None:
            try:
                self._hwnd = int(win.wm_frame(), 16)
                ex = win32gui.GetWindowLong(self._hwnd, win32con.GWL_EXSTYLE)
                ex |= (
                    win32con.WS_EX_LAYERED
                    | win32con.WS_EX_TRANSPARENT  # clicks go to the game
                    | win32con.WS_EX_NOACTIVATE  # the game keeps the keyboard
                    | win32con.WS_EX_TOOLWINDOW  # no taskbar button
                    | win32con.WS_EX_TOPMOST
                )
                win32gui.SetWindowLong(self._hwnd, win32con.GWL_EXSTYLE, ex)
            except Exception as e:
                event("shop_marker_init_failed", reason=repr(e))
                self._hwnd = 0
        self.visible = False
        self._panel: tk.Frame | None = None  # the mods panel, when drawn
        # box n -> its rect, relative to the window; and the window's origin
        self.boxes: dict[int, Rect] = {}
        self._origin = (0, 0)

    def show(
        self,
        rect: GameRect,
        grid: ShopGrid,
        spots: tuple[ShopSpot, ...],
        test: bool = False,
        panel: PanelBuilder | None = None,
    ) -> None:
        """Mark each spot over the game (see draw) and show the window
        without taking focus."""
        if not self._hwnd or not spots:
            return
        self.draw(rect, grid, spots, test, panel)
        self._origin = (rect.x, rect.y)
        self._win.geometry(f"{rect.w}x{rect.h}+{rect.x}+{rect.y}")
        try:
            win32gui.ShowWindow(self._hwnd, win32con.SW_SHOWNOACTIVATE)
            win32gui.SetWindowPos(
                self._hwnd,
                win32con.HWND_TOPMOST,
                rect.x,
                rect.y,
                rect.w,
                rect.h,
                win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW,
            )
        except Exception as e:
            event("shop_marker_show_failed", reason=repr(e))
            return
        self.visible = True

    def box_at(self, x: float, y: float) -> int | None:
        """The number of the box under a screen point (Tk coordinates),
        None when it is over none of them (or the marker is down)."""
        if not self.visible:
            return None
        wx, wy = x - self._origin[0], y - self._origin[1]
        for n, (x0, y0, x1, y1) in self.boxes.items():
            if x0 <= wx <= x1 and y0 <= wy <= y1:
                return n
        return None

    def draw(
        self,
        rect: GameRect,
        grid: ShopGrid,
        spots: tuple[ShopSpot, ...],
        test: bool = False,
        panel: PanelBuilder | None = None,
    ) -> None:
        """Outline each spot's cell in its alert tier's colour (box_colour),
        numbered when there are several (1 = the item traveled to), each with
        a card beside it: a header in the tier colour naming the tier, then
        the reward and price, then EV, Score and difficulty. Cards are
        placed so they never overlap (place_cards). `test` also draws every
        cell line, to check the calibration. `panel` fills the mods panel,
        drawn right of the Merchant window (draw_panel); cards keep clear
        of it."""
        c = self._canvas
        c.delete("all")
        self._drop_panel()
        pw, ph = rect.pw, rect.ph

        def tk_xy(px: float, py: float) -> tuple[float, float]:
            return px * rect.w / pw, py * rect.h / ph  # window-relative

        left, top, size = place(grid, pw, ph)
        gx0, gy0 = tk_xy(left, top)
        gx1, gy1 = tk_xy(left + size, top + size)
        thin = _px(rect.h, 2)
        c.create_rectangle(gx0, gy0, gx1, gy1, outline=GRID, width=thin)
        if test:
            first = spots[0]
            side = grid_side(first.x, first.y)
            for i in range(1, side):
                lx, _ = tk_xy(left + size * i / side, 0)
                _, ly = tk_xy(0, top + size * i / side)
                c.create_line(lx, gy0, lx, gy1, fill=GRID, width=1)
                c.create_line(gx0, ly, gx1, ly, fill=GRID, width=1)
        many = len(spots) > 1
        boxes: dict[int, Rect] = {}
        thick = _px(rect.h, 5)
        pad = thick / 2
        badge_font = (self._family, -_px(rect.h, 18), "bold")
        # the traveled item last, so it sits on top where cells coincide
        # (two items at the same cell in different tabs)
        for n, spot in reversed(list(enumerate(spots, 1))):
            colour = box_colour(spot)
            x0, y0, x1, y1 = cell_box(grid, pw, ph, spot.x, spot.y)
            bx0, by0 = tk_xy(x0, y0)
            bx1, by1 = tk_xy(x1, y1)
            box = (bx0 - pad, by0 - pad, bx1 + pad, by1 + pad)
            boxes[n] = box
            c.create_rectangle(*box, outline=MARK_EDGE, width=thick + 2)
            c.create_rectangle(*box, outline=colour, width=thick)
            if many:  # same-tier boxes share a colour: the number tells them apart
                r = _px(rect.h, 13)
                cx, cy = box[0] + r, box[1] + r
                c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=colour, outline=MARK_EDGE)
                c.create_text(cx, cy, text=str(n), fill=MARK_EDGE, font=badge_font)
        self.boxes = dict(boxes)
        avoid = () if panel is None else (self.draw_panel(rect, grid, panel),)
        if test:
            self._test_note(rect, gx0, gx1, gy0)
            return
        # cards: built at the origin, measured, placed (the traveled item and
        # the higher tiers first, so they get the spots right by their boxes),
        # then moved into place - after every box, so no outline crosses one
        order = sorted(boxes, key=lambda n: (n != 1, -_rank(spots[n - 1]), n))
        sizes = [self._card(n, spots[n - 1], many, rect.h) for n in order]
        gap = _px(rect.h, 10)
        spots_at = place_cards(
            [boxes[n] for n in order], sizes, (rect.w, rect.h), gap, (gx0, gy0, gx1, gy1), avoid
        )
        for n, (w, h), (x, y, join) in zip(order, sizes, spots_at, strict=True):
            c.move(f"card{n}", x, y)
            card = (x, y, x + w, y + h)
            colour = box_colour(spots[n - 1])
            if join == "line":
                self._leader(boxes[n], card, colour, rect.h)
            else:
                self._pointer(boxes[n], card, colour)
        c.tag_raise("card")  # no line crosses a card

    def draw_panel(self, rect: GameRect, grid: ShopGrid, build: PanelBuilder) -> Rect:
        """The mods panel in the strip right of the Merchant window
        (shopgrid.panel_box), as tall as its content and no taller than the
        strip: `build` fills a frame at each of PANEL_SCALES until it fits.
        A real widget on the canvas, so the text wraps and lays out like the
        app's; the window stays click-through. Its rect, window-relative."""
        x0, y0, x1, y1 = panel_box(grid, rect.pw, rect.ph)
        sx, sy = rect.w / rect.pw, rect.h / rect.ph
        left, top = x0 * sx, y0 * sy
        width, room = (x1 - x0) * sx, (y1 - y0) * sy
        frame = None
        need = 0
        for scale in PANEL_SCALES:
            if frame is not None:
                frame.destroy()
            frame = tk.Frame(
                self._canvas,
                bg=PANEL_BG,
                highlightthickness=max(1, _px(rect.h, 2)),
                highlightbackground=PANEL_EDGE,
            )
            build(frame, width, rect.h * scale)
            frame.update_idletasks()
            need = frame.winfo_reqheight()
            if need <= room:
                break
        height = min(need, room)
        self._canvas.create_window(
            left, top, window=frame, anchor="nw", width=width, height=height, tags="panel"
        )
        self._panel = frame
        return left, top, left + width, top + height

    def _drop_panel(self) -> None:
        if self._panel is not None:
            self._panel.destroy()
            self._panel = None

    def _card(self, n: int, spot: ShopSpot, numbered: bool, h: int) -> tuple[float, float]:
        """Draw box n's card at the origin (tag "card{n}"); its size."""
        c = self._canvas
        tag = (f"card{n}", "card")
        colour = box_colour(spot)
        m = _px(h, 8)
        head = "  ".join(b for b in (str(n) if numbered else "", spot.title) if b)
        y = 0.0
        items = []
        head_id = None
        if head:
            head_id = c.create_text(
                m,
                _px(h, 3),
                text=head,
                anchor="nw",
                fill=MARK_EDGE,
                font=(self._family, -_px(h, 15), "bold"),
                tags=tag,
            )
            y = c.bbox(head_id)[3] + _px(h, 3)
        y += _px(h, 4)
        main = "   ".join(b for b in (spot.caption, spot.price) if b)
        main_id = c.create_text(
            m,
            y,
            text=main,
            anchor="nw",
            fill=LABEL_FG,
            font=(self._family, -_px(h, 18), "bold"),
            tags=tag,
        )
        items.append(main_id)
        y = c.bbox(main_id)[3]
        if spot.stats:
            stats_id = c.create_text(
                m,
                y + _px(h, 1),
                text=spot.stats,
                anchor="nw",
                fill=STATS_FG,
                font=(self._family, -_px(h, 15), "bold"),
                tags=tag,
            )
            items.append(stats_id)
            y = c.bbox(stats_id)[3]
        width = max(c.bbox(i)[2] for i in [*items, *([head_id] if head_id else [])]) + m
        height = y + _px(h, 6)
        back = c.create_rectangle(
            0, 0, width, height, fill=LABEL_BG, outline=colour, width=_px(h, 2), tags=tag
        )
        c.tag_lower(back, items[0] if head_id is None else head_id)
        if head_id is not None:
            band = c.create_rectangle(
                0, 0, width, c.bbox(head_id)[3] + _px(h, 3), fill=colour, outline=colour, tags=tag
            )
            c.tag_raise(band, back)
        return width, height

    def _pointer(self, box: Rect, card: Rect, colour: str) -> None:
        """A small arrow from a card next to its box to the box, so it is
        plain whose card it is when boxes sit side by side."""
        c = self._canvas
        if card[3] <= box[1] or card[1] >= box[3]:  # above or below
            above = card[3] <= box[1]
            base_y, tip_y = (card[3], box[1]) if above else (card[1], box[3])
            half = max(3.0, abs(tip_y - base_y))
            x = min(max((box[0] + box[2]) / 2, card[0] + half + 2), card[2] - half - 2)
            tip_x = min(max(x, box[0] + 2), box[2] - 2)
            points = (x - half, base_y, x + half, base_y, tip_x, tip_y)
        else:  # beside
            right = card[0] >= box[2]
            base_x, tip_x = (card[0], box[2]) if right else (card[2], box[0])
            half = max(3.0, abs(tip_x - base_x))
            y = min(max((box[1] + box[3]) / 2, card[1] + half + 2), card[3] - half - 2)
            points = (base_x, y - half, base_x, y + half, tip_x, y)
        c.create_polygon(*points, fill=colour, outline=MARK_EDGE, tags="card")

    def _leader(self, box: Rect, card: Rect, colour: str, h: int) -> None:
        """A line from a card in the margin to the middle of its box, ending
        in a dot there: it may cross a neighbouring box on the way, so the
        dot says which box it means. Level with the box's middle when it can
        be, with one bend otherwise. Cards are raised over it afterwards."""
        c = self._canvas
        right_of = card[0] >= box[2]
        bx, by = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        sx = card[0] if right_of else card[2]
        sy = min(max(by, card[1] + _px(h, 6)), card[3] - _px(h, 6))
        if abs(sy - by) < 1:
            points: tuple[float, ...] = (sx, by, bx, by)
        else:
            elbow = box[2] + _px(h, 16) if right_of else box[0] - _px(h, 16)
            points = (sx, sy, elbow, sy, elbow, by, bx, by)
        c.create_line(*points, fill=MARK_EDGE, width=_px(h, 2) + 2)
        c.create_line(*points, fill=colour, width=_px(h, 2))
        r = _px(h, 6)
        c.create_oval(bx - r, by - r, bx + r, by + r, fill=colour, outline=MARK_EDGE)

    def _test_note(self, rect: GameRect, gx0: float, gx1: float, gy0: float) -> None:
        """The calibration check says what to look for, over the grid."""
        c = self._canvas
        font = (self._family, -_px(rect.h, 22), "bold")
        m = _px(rect.h, 6)
        tid = c.create_text(
            (gx0 + gx1) / 2,
            max(gy0 - _px(rect.h, 70), _px(rect.h, 34)),
            text="Test: the yellow lines should sit on the shop's grid",
            fill=LABEL_FG,
            font=font,
            anchor="s",
        )
        bx = c.bbox(tid)
        if bx:
            back = c.create_rectangle(
                bx[0] - m,
                bx[1] - m // 2,
                bx[2] + m,
                bx[3] + m // 2,
                fill=LABEL_BG,
                outline=MARK,
            )
            c.tag_lower(back, tid)

    def hide(self) -> None:
        self._canvas.delete("all")
        self._drop_panel()
        self.boxes = {}
        if self._hwnd and self.visible:
            try:
                win32gui.ShowWindow(self._hwnd, win32con.SW_HIDE)
            except Exception as e:
                event("shop_marker_hide_failed", reason=repr(e))
        self.visible = False


class Calibrator:
    """A dimmed, full-size layer over the game: the user clicks the shop
    grid's top-left and bottom-right corners, previews the 12x12 grid, and
    Enter saves it. Esc cancels. Clicks land here, not in the game.

    `on_done(grid | None)` fires once (None = cancelled)."""

    def __init__(
        self,
        root: tk.Misc,
        rect: GameRect,
        on_done: Callable[[ShopGrid | None], None],
        font_family: str = "Segoe UI",
    ):
        self._rect = rect
        self._on_done = on_done
        self._points: list[tuple[float, float]] = []  # physical, client-relative
        self._grid: ShopGrid | None = None
        self._finished = False
        self._family = font_family
        win = tk.Toplevel(root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.attributes("-alpha", 0.55)
        win.config(bg="black", cursor="crosshair")
        win.geometry(f"{rect.w}x{rect.h}+{rect.x}+{rect.y}")
        c = tk.Canvas(win, bg="black", highlightthickness=0, bd=0, cursor="crosshair")
        c.pack(fill="both", expand=True)
        self._win, self._canvas = win, c
        c.bind("<Button-1>", self._click)
        c.bind("<Motion>", self._motion)
        win.bind("<Escape>", lambda e: self._finish(None))
        win.bind("<Return>", lambda e: self._grid is not None and self._finish(self._grid))
        win.protocol("WM_DELETE_WINDOW", lambda: self._finish(None))
        self._draw()
        win.lift()
        win.focus_force()

    def _font(self, size: int):
        return (self._family, -_px(self._rect.h, size), "bold")

    def _say(self) -> str:
        if self._grid is not None:
            return (
                "Do the yellow lines sit on the shop's grid?   "
                "Enter = save  ·  click = start again  ·  Esc = cancel"
            )
        if not self._points:
            return (
                "Open Faustus' Merchant window in game, then click the TOP-LEFT "
                "corner of its item grid.   Esc = cancel"
            )
        return "Now click the BOTTOM-RIGHT corner of the item grid.   Esc = cancel"

    def _draw(self, error: str = "") -> None:
        c, rect = self._canvas, self._rect
        c.delete("static")
        c.create_text(
            rect.w / 2,
            _px(rect.h, 60),
            text=self._say(),
            fill="white",
            font=self._font(26),
            tags="static",
        )
        if error:
            c.create_text(
                rect.w / 2,
                _px(rect.h, 110),
                text=error,
                fill="#ff6b6b",
                font=self._font(22),
                tags="static",
            )
        for px, py in self._points:
            x, y = px * rect.w / rect.pw, py * rect.h / rect.ph
            r = _px(rect.h, 8)
            c.create_oval(x - r, y - r, x + r, y + r, outline=MARK, width=2, tags="static")
        if self._grid is not None:
            left, top, size = place(self._grid, rect.pw, rect.ph)
            sx, sy = rect.w / rect.pw, rect.h / rect.ph
            for i in range(13):
                lx = (left + size * i / 12) * sx
                ly = (top + size * i / 12) * sy
                width = 3 if i in (0, 12) else 1
                c.create_line(
                    lx, top * sy, lx, (top + size) * sy, fill=GRID, width=width, tags="static"
                )
                c.create_line(
                    left * sx, ly, (left + size) * sx, ly, fill=GRID, width=width, tags="static"
                )

    def _motion(self, e) -> None:
        c = self._canvas
        c.delete("cross")
        if self._grid is None:
            c.create_line(e.x, 0, e.x, self._rect.h, fill="white", tags="cross")
            c.create_line(0, e.y, self._rect.w, e.y, fill="white", tags="cross")

    def _click(self, e) -> None:
        if self._grid is not None:  # start again
            self._grid = None
            self._points = []
        self._points.append(self._rect.to_physical(e.x, e.y))
        error = ""
        if len(self._points) == 2:
            try:
                self._grid = from_corners(*self._points, self._rect.pw, self._rect.ph)
                self._canvas.delete("cross")
            except ValueError as exc:
                error = f"{exc} - try again"
                self._points = []
        self._draw(error)

    def _finish(self, grid: ShopGrid | None) -> None:
        if self._finished:
            return
        self._finished = True
        self._win.destroy()
        self._on_done(grid)
