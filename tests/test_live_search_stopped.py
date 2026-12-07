"""A tab whose live search the trade site has stopped must be loud.

The site shows "Live Search retry limit exceeded / Please refresh the page and
try again" after 5 failed reconnects, and "Rate-limiting is active for your
account" when the server cuts the socket - then calls cancelLive(). The tab
and the userscript stay up and keep checking in, so before this the app
showed a healthy tab that would never push another listing.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tkinter as tk
from pathlib import Path

import pytest
import websockets
from conftest import make_config
from test_server import running_server  # noqa: F401 - pytest fixture

import sniper.server as srv
from sniper.bus import Bus, TabsChanged
from sniper.models import Hello, parse_frame
from sniper.overlay import Overlay
from sniper.server import EXPECTED_USERSCRIPT_VERSION as CURRENT

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = (ROOT / "userscript" / "valdo-sniper.user.js").read_text(encoding="utf-8")


def hello(**extra) -> dict:
    return {"type": "hello", "search_id": "s", "tab_id": "t1", **extra}


@pytest.mark.parametrize(
    ("sent", "parsed"),
    [
        ("retry_limit", "retry_limit"),
        ("rate_limited", "rate_limited"),
        (None, None),
        ("something else", None),
        (["retry_limit"], None),  # unhashable: must not raise
    ],
)
def test_hello_carries_the_live_error(sent, parsed):
    frame = parse_frame(hello(live_error=sent))
    assert isinstance(frame, Hello)
    assert frame.live_error == parsed


async def test_a_stopped_tab_stays_listed_and_is_logged(running_server, monkeypatch):  # noqa: F811
    server, config, decisions, clicks = running_server
    logged: list[dict] = []
    real_event = srv.event
    monkeypatch.setattr(
        srv,
        "event",
        lambda name, **f: (
            logged.append({"event": name, **f})
            if name == "live_search_stopped"
            else real_event(name, **f)
        ),
    )
    url = f"ws://127.0.0.1:{config.server.port}"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps(hello(search_reward="Foil Mageblood")))
        await asyncio.sleep(0.2)
        assert server.tab_snapshot()[0]["live_error"] is None
        # cancelLive may also move the page off its live URL: still listed
        stopped = hello(search_reward="Foil Mageblood", live=False, live_error="retry_limit")
        await ws.send(json.dumps(stopped))
        await ws.send(json.dumps(stopped))  # next heartbeat: logged once only
        await asyncio.sleep(0.2)
        assert [t["live_error"] for t in server.tab_snapshot()] == ["retry_limit"]
        assert len(logged) == 1
        assert logged[0]["reason"] == "retry_limit"
        assert logged[0]["search_reward"] == "Foil Mageblood"
        # a plain non-live page with no error is still dropped, as before
        await ws.send(json.dumps(hello(live=False)))
        await asyncio.sleep(0.2)
        assert server.tab_snapshot() == []


def tab(reward, live_error=None, tab_id=None):
    return {
        "tab_id": tab_id or reward,
        "search_reward": reward,
        "hello_age_s": 5,
        "version": CURRENT,
        "search_kind": "valdo",
        "live_error": live_error,
    }


@pytest.fixture
def overlay():
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    bus = Bus()
    ov = Overlay(root, bus, make_config())
    sounds: list[str] = []
    ov._play_sound = lambda kind="valdo": sounds.append(kind)
    yield ov, bus, sounds
    root.destroy()


def test_the_overlay_bars_the_stopped_tab_and_sounds_once(overlay):
    ov, bus, sounds = overlay
    bus.put(TabsChanged((tab("Foil Mageblood", "retry_limit"), tab("Foil Nimis"))))
    ov._drain_once()
    assert ov._dead_bar.winfo_manager() == "pack"
    assert ov._dead_label.cget("text") == "⛔  LIVE SEARCH STOPPED  Mageblood"
    assert "F5" in ov._dead_hint.cget("text")
    assert "stopped: Mageblood" in ov._tabs_label._label.cget("text")
    assert sounds == ["error"]
    # heartbeats with the same dead tab: no repeat alarm
    bus.put(TabsChanged((tab("Foil Mageblood", "retry_limit"), tab("Foil Nimis"))))
    ov._drain_once()
    assert sounds == ["error"]
    # refreshed: the new page load reports no error and the bar clears
    bus.put(TabsChanged((tab("Foil Mageblood"), tab("Foil Nimis"))))
    ov._drain_once()
    assert ov._dead_bar.winfo_manager() == ""
    assert "stopped" not in ov._tabs_label._label.cget("text")


def test_a_rate_limit_says_to_wait(overlay):
    ov, bus, sounds = overlay
    bus.put(TabsChanged((tab("Foil Mageblood", "rate_limited"),)))
    ov._drain_once()
    assert "rate-limiting" in ov._dead_hint.cget("text")


def test_a_stopped_tab_is_not_counted_as_still_loading(overlay):
    ov, bus, sounds = overlay
    bus.put(TabsChanged((tab(None, "retry_limit", tab_id="t1"), tab("Foil Nimis"))))
    ov._drain_once()
    assert not any("still loading" in line for line in ov._watch_extra)


# --------------------------------------------------------------- userscript

HARNESS = r"""
const SELECTORS = { toastContainer: '.toast-container' };
__CONSTS__
const hellos = [];
const hello = () => hellos.push(liveError);
const console = { warn() {} };
function toast(title, msg) { return { textContent: `${title} ${msg}` }; }
const top = { children: [] };
const document = { querySelectorAll: () => [top, { children: [] }] };
__BODY__
const log = [];
top.children.push(toast('Disconnected from server', 'Retrying connection in 15 seconds...'));
checkLiveError(); log.push(liveError);
const dead = toast('Live Search retry limit exceeded', 'Please refresh the page and try again');
top.children.push(dead);
checkLiveError(); log.push(liveError);
checkLiveError();  // still on screen: no second hello
// the user opens a new search in place; the timeout-0 toast stays up
liveError = null;
checkLiveError(); log.push(liveError);
top.children.push(toast('Live Search error', 'Rate-limiting is active for your account'));
checkLiveError(); log.push(liveError);
process.stdout.write(JSON.stringify({ log, hellos }));
"""


def test_the_script_spots_both_messages_once_each():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    consts = SCRIPT[SCRIPT.index("const LIVE_ERRORS = [") :]
    consts = consts[: consts.index("];") + 2]
    body = SCRIPT[SCRIPT.index("  let liveError = null;") : SCRIPT.index("  /** React the moment")]
    code = HARNESS.replace("__CONSTS__", consts).replace("__BODY__", body)
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=20, check=True)
    result = json.loads(out.stdout)
    assert result["log"] == [None, "retry_limit", None, "rate_limited"]
    assert result["hellos"] == ["retry_limit", "rate_limited"]


# ------------------------------------------------- live socket closed (0.8.8)


def test_hello_carries_socket_closed_and_the_close_code():
    frame = parse_frame(hello(live_error="socket_closed", live_close_code=1006))
    assert (frame.live_error, frame.live_close_code) == ("socket_closed", 1006)
    for bad in ("1006", True, None, 1.5):
        assert parse_frame(hello(live_close_code=bad)).live_close_code is None


async def test_a_closed_socket_is_logged_and_its_return_too(running_server, monkeypatch):  # noqa: F811
    server, config, decisions, clicks = running_server
    logged: list[dict] = []
    real_event = srv.event
    monkeypatch.setattr(
        srv,
        "event",
        lambda name, **f: (
            logged.append({"event": name, **f})
            if name.startswith("live_search_")
            else real_event(name, **f)
        ),
    )
    url = f"ws://127.0.0.1:{config.server.port}"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps(hello(search_reward="Foil Mageblood")))
        closed = hello(search_reward="Foil Mageblood", live_error="socket_closed")
        await ws.send(json.dumps({**closed, "live_close_code": 1006}))
        await asyncio.sleep(0.2)
        assert [t["live_error"] for t in server.tab_snapshot()] == ["socket_closed"]
        await ws.send(json.dumps(hello(search_reward="Foil Mageblood", live_close_code=1006)))
        await asyncio.sleep(0.2)
        assert [t["live_error"] for t in server.tab_snapshot()] == [None]
    assert [(e["event"], e.get("reason"), e.get("close_code"), e.get("was")) for e in logged] == [
        ("live_search_stopped", "socket_closed", 1006, None),
        ("live_search_resumed", None, None, "socket_closed"),
    ]


def test_a_closed_socket_says_to_click_the_tab(overlay):
    ov, bus, sounds = overlay
    bus.put(TabsChanged((tab("Foil Mageblood", "socket_closed"), tab("Foil Nimis"))))
    ov._drain_once()
    assert ov._dead_label.cget("text") == "⛔  LIVE SEARCH STOPPED  Mageblood"
    assert "bring it to the front" in ov._dead_hint.cget("text")
    assert sounds == ["error"]


def test_every_tab_closing_at_once_is_one_alarm(overlay):
    ov, bus, sounds = overlay
    both = (tab("Foil Mageblood", "socket_closed"), tab("Foil Nimis", "socket_closed"))
    bus.put(TabsChanged(both))
    ov._drain_once()
    assert ov._dead_label.cget("text") == "⛔  LIVE SEARCH STOPPED  all tabs"
    assert sounds == ["error"]


def test_mixed_reasons_say_to_refresh(overlay):
    ov, bus, sounds = overlay
    bus.put(TabsChanged((tab("Foil Mageblood", "socket_closed"), tab("Foil Nimis", "retry_limit"))))
    ov._drain_once()
    assert "gave up reconnecting" in ov._dead_hint.cget("text")


def test_a_tab_going_down_pops_the_window_up_once(overlay):
    ov, bus, sounds = overlay
    pops: list[bool] = []
    ov._popup_on_alert = lambda: pops.append(ov._dead_bar.winfo_manager() == "pack")
    bus.put(TabsChanged((tab("Foil Mageblood", "socket_closed"),)))
    ov._drain_once()
    assert pops == [True]  # with the bar already packed, so it is measured in
    bus.put(TabsChanged((tab("Foil Mageblood", "socket_closed"),)))
    ov._drain_once()
    assert pops == [True]


SOCKET_HARNESS = r"""
let now = 0;
const performance = { now: () => now };
const timers = [];
const setTimeout = (fn, ms) => { timers.push({ fn, at: now + ms }); return timers.length; };
const clearTimeout = (id) => { if (id) timers[id - 1].fn = null; };
function advance(ms) {
  const end = now + ms;
  for (;;) {
    const due = timers.filter((t) => t.fn && t.at <= end).sort((a, b) => a.at - b.at)[0];
    if (!due) break;
    now = due.at;
    const f = due.fn; due.fn = null; f();
  }
  now = end;
}
let live = true;
const isLivePage = () => live;
const console = { warn() {}, info() {} };
const SELECTORS = { toastContainer: '.toast-container' };
const top = { children: [] };
const document = { querySelectorAll: () => [top] };
const hellos = [];
const hello = () => hellos.push(liveError);
__CONSTS__
__SOCK__
__BODY__
liveSock.onChange = liveSocketChanged;
class FakeWS {
  constructor() { this.l = {}; trackLiveSocket(this); }
  addEventListener(t, f) { (this.l[t] ||= []).push(f); }
  fire(t, e = {}) { (this.l[t] || []).forEach((f) => f(e)); }
}
const out = {};
// a blip the site's first retry (10 s) fixes: silent
let a = new FakeWS(); a.fire('open');
a.fire('close', { code: 1006 });
advance(10_000);
let b = new FakeWS(); advance(500); b.fire('open');
advance(30_000);
out.blip = hellos.slice();
// down for good: a failed retry keeps the outage's start, flagged at 20 s
b.fire('close', { code: 1006 });
advance(10_000);
let c = new FakeWS(); advance(500); c.fire('close', { code: 1006 });
advance(9_000);
out.before = hellos.slice();
advance(1_000);
out.down = hellos.slice();
out.code = liveSock.closeCode;
// back: cleared at once
let d = new FakeWS(); d.fire('open');
out.back = hellos.slice();
// the user leaves the live page: a closed socket there is not an outage
live = false;
d.fire('close', { code: 1000 });
advance(60_000);
out.notLive = hellos.slice();
// a retry-limit toast overrides socket_closed, and a reopen does not clear it
live = true;
let e = new FakeWS(); e.fire('open'); e.fire('close', { code: 1006 });
advance(21_000);
top.children.push({ textContent: 'Live Search retry limit exceeded Please refresh the page' });
checkLiveError();
let f = new FakeWS(); f.fire('open');
out.toast = hellos.slice(out.notLive.length);
process.stdout.write(JSON.stringify(out));
"""


def test_the_script_flags_a_live_socket_that_stays_closed():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    consts = SCRIPT[SCRIPT.index("const LIVE_ERRORS = [") :]
    consts = consts[: consts.index("const LIVE_DOWN_MS")]
    consts += "const LIVE_DOWN_MS = 20_000;\n"
    assert "const LIVE_DOWN_MS = 20_000;" in SCRIPT
    sock = SCRIPT[SCRIPT.index("const liveSock = ") : SCRIPT.index("function installPushClock")]
    body = SCRIPT[SCRIPT.index("  let liveError = null;") : SCRIPT.index("  /** React the moment")]
    code = (
        SOCKET_HARNESS.replace("__CONSTS__", consts)
        .replace("__SOCK__", sock)
        .replace("__BODY__", body)
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=20, check=True)
    result = json.loads(out.stdout)
    assert result["blip"] == []
    assert result["before"] == []
    assert result["down"] == ["socket_closed"]
    assert result["code"] == 1006
    assert result["back"] == ["socket_closed", None]
    assert result["notLive"] == ["socket_closed", None]
    assert result["toast"] == ["socket_closed", "retry_limit"]
