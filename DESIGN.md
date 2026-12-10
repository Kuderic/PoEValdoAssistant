# Design

## Architecture

```
+---------------------------+        ws://127.0.0.1:8765
|  Browser (trade site)     |
|  ~5 live search tabs      |  new_listing -->
|  Tampermonkey userscript  | <-- click_travel      +--------------------+
|  - MutationObserver on    |                       |  Python program    |
|    results container      |                       |  - ws server       |
|  - clicks Travel button   |                       |  - price cache     |
|    for a given listing    |                       |    (poe.ninja)     |
+---------------------------+                       |  - margin engine   |
                                                    |  - overlay + sound |
+---------------------------+    focus window       |  - global hotkey   |
|  PoE game client          | <---------------------|  - game focus      |
|  (must be running)        |                       +--------------------+
+---------------------------+
```

Flow: listing appears on a live search tab -> userscript forwards it ->
margin engine scores it -> if above threshold, overlay + sound fire ->
user presses the hotkey **once** -> program sends `click_travel` for that
listing and focuses the game window -> user completes the purchase at
Faustus manually.

The optional, off-by-default `auto_travel` path (see "Automatic travel and
purchase (opt-in)") reuses the same `click_travel` and adds a self-scheduled
travel plus an optional single click at Faustus. It is the app's only
documented exception to the flow above.

Any of the keys (hotkey, second hotkey, pop-up close key) may be a mouse
button: `mouse3` (middle), `mouse4`, `mouse5`, optionally with
ctrl/shift/alt/win. Left and right click are refused. Mouse buttons are
not hooked: one daemon thread polls `GetAsyncKeyState` every 10 ms and
fires on the press edge (held = one press; held when bound = no press).
A low-level mouse hook would run Python on every mouse movement
system-wide and stutter the game's cursor whenever the GIL is busy.

## Userscript install endpoint

The websocket port also answers two plain-HTTP GETs (`server.process_http`,
the `process_request` hook): `/valdo-sniper.user.js` returns the shipped
userscript and `/` a one-link landing page. Websocket upgrades pass straight
through. Tampermonkey intercepts any `*.user.js` URL, so installing is one
click, and the script's `@updateURL`/`@downloadURL` point back at this
endpoint, so Tampermonkey's own update check keeps every browser on the
version the running app expects (`EXPECTED_USERSCRIPT_VERSION`). Read-only,
served on the configured host (127.0.0.1); nothing on this path can act.

## Search presets

`sniper.presets` holds ready-made sets of live searches. **High profit** is
Headhunter, Mageblood, Nimis, Progenesis, Sublime Vision and Wine of the
Prophet: any instant-buyout ("securable") foil map with that reward. A click
opens each one's live page,
`/trade/search/<league>/<id>/live`, as a Chrome tab, `TAB_GAP_MS` (1 s)
apart. The userscript then connects each tab like any other. There are two
buttons: step 2 of the first-run guide, and Settings → Live searches.

- Trade search ids are the query itself, gzipped and base64url-encoded, with
  no league in them, so one id works in every league. The league comes from
  poe.ninja's resolution (`PriceStatus.league`), or an explicit `league:` in
  config. While neither is known, the button explains why and opens nothing.
- The ids are the exact ones the trade site issued. Its compressor's output
  differs from zlib's, so rebuilding an id from a reward name gives
  different bytes, and the site's acceptance of those is untested.
  `tests/test_presets.py` decodes each id and checks its query.
- Rewards that a connected tab already watches are skipped. A second click
  within 30 s is ignored, because the first click's tabs have not connected
  yet and would be opened twice.
- The app sends no request of its own: a user click opens pages in the
  user's browser, as typing the URLs would. `preset_open` is logged.

## Websocket message schemas

All messages are JSON, one object per frame.

Userscript -> Python:

```json
{
  "type": "new_listing",
  "search_id": "string, from the trade site URL",
  "tab_id": "string, per-tab UUID (sessionStorage) so two tabs on one search differ",
  "listing_id": "string, stable ID or generated hash for the result row",
  "item_name": "string",
  "price": { "amount": 123.0, "currency": "divine" },
  "seller": "string account name",
  "reward": "string or null, e.g. \"Foil Mageblood\" from the Reward property",
  "map_area": "string or null: the map's layout (\"Strand\"), its Map Area property (0.8.7+)",
  "mods": ["string, raw mod line texts; may be empty"],
  "row_index": 0,
  "detected_at": "ISO-8601 timestamp, userscript clock",
  "indexed_at": "ISO-8601 or null: GGG's own index time (network capture only)",
  "capture": "\"net\" | \"dom\": which path produced this listing",
  "type_line": "string or null: the item's base type (\"Vermillion Ring\")",
  "stash": { "name": "7", "x": 8, "y": 8 },
  "timing": { "push_to_fetch_ms": 12, "fetch_ms": 180, "hidden": true },
  "generic": false
}
```

`generic: true` marks a listing from a live search that is **not** a Valdo
reward search — see "Generic live searches" below. Such a frame always
carries `reward: null`, even if the item happens to have a reward property:
the server registers rewards for trade-API pricing, and a stray one would
spend requests from an already-tight budget on something nobody asked to
price.

The converse is enforced server-side: a frame with `reward: null` is
treated as generic **whatever its `generic` flag says** (`parse_frame`),
and its tab's `search_kind` is promoted to `"any"`. Every Valdo map carries
the Reward property, so no reward means not Valdo. The tab's own flag can
be wrong: after an in-place search edit the page-load query state is stale,
and with fewer than 5 rows on screen the row fallback cannot decide either,
so a real hit used to arrive `generic: false` and sit silently as
`no_reference`.

`capture` exists because the two paths are silently interchangeable: they
share the `seen` dedup, so whichever fires first wins and the other is a
no-op. Only `net` carries `indexed_at`, so if the DOM path starts winning
the race, index lag quietly disappears from the UI with nothing to point at.
Logging the source makes that visible: `grep capture logs/*.jsonl`.

`indexed_at` comes from `listing.indexed` in the `/api/trade/fetch` payload and
exists only on network-captured listings — the DOM shows nothing better than
"listed 4 minutes ago". `detected_at - indexed_at` is the **index lag**: how
long a listing was already live before it reached us, i.e. the head start every
other sniper had. It is logged per listing as `index_lag_ms` and shown beside
the travel button so a stale alert can be skipped rather than raced. The two
timestamps come from different clocks (GGG's server vs the browser) and
`indexed` is second-granular, so treat it as a multi-second signal, not a
precise measurement; negative values mean the browser clock trails GGG's and
are reported rather than clamped, so skew stays visible.

`stash` (or null) is `listing.stash` from the fetch payload: the seller's
tab name and the item's 0-based cell. Network capture only; the DOM row does
not show it. The overlay draws it as a mini grid under the alert's name
(`_set_stash`) so the item can be found in Faustus' shop the moment the
hideout loads. The payload does not say how big the tab is, so the grid is
12×12 unless a coordinate is 12 or more, then 24×24 (a quad tab). A quad
tab with the item in its top-left quarter is therefore drawn as 12×12; the
exact "col, row" beside the grid stays correct either way. Each listing's
stash is logged in `listing_received` so that assumption can be checked.

`currency` is the short trade id from the currency image's `alt` attribute
("divine", "chaos"), falling back to the visible text ("Divine Orb") only
if the image is missing. `reward` exists because a Valdo map's item name is
a random flavor name ("Twisted Sands") — the Reward property is what the
map is worth, so the price cache and thresholds key off `reward` (falling
back to `item_name` when reward is null).

`row_index` is diagnostics only — rows shift, so it is never used for click
targeting. `click_travel` is routed back over the exact connection
(`tab_id`) that reported the listing.

Listing ID: prefer the row's native `data-id` attribute if present;
otherwise `fnv1a32(seller + "|" + item_name + "|" + amount + "|" + currency
+ "|" + mods.join("~"))` as hex. FNV-1a is implemented identically in JS
and Python with shared test vectors. Python treats the ID as opaque; the
userscript maps ID -> DOM row.

### Dedup and re-listings

A seller who re-prices an item keeps the **same** trade listing id, so the
userscript dedups on `id + amount + currency` (`seenKey()`), not on the id
alone — id-only dedup silently swallowed every re-price, including price
*drops*, which are exactly the snipes worth having. Both capture paths
share the key, so DOM and network never double-send the same price.

Consequences on the Python side:

- `AlertStore.insert` treats a changed price for an id with an **active**
  alert as a replacement, so the overlay never shows a stale price for the
  rest of the expiry window; the countdown restarts and the sound replays,
  because it is a new listing state.
- A re-push at an unchanged price is still a duplicate and is ignored.
- A **consumed** listing never re-alerts, whatever its new price — single
  consumption stays a hard guarantee (see the ToS notes in `alerts.py`).
  A listing you already traveled to therefore stays silent after a
  re-price; that is deliberate, not a gap.

### Network capture (primary detection on live pages)

The live search page receives new item ids on its own websocket, fetches
details via `/api/trade/fetch/...?query=<search>`, and only then renders
the row. The userscript wraps `window.fetch` and `XMLHttpRequest` to read
those responses (the page's own traffic — zero additional requests, so the
no-polling constraint is untouched) and forwards the listing before Vue
renders it, saving ~100–500 ms over DOM observation. Verified against a
real response (2026-08-10, sanitized copy in
`tests/fixtures/trade_fetch_response.json`):

- `result[].id` equals the DOM row's `data-id`, so dedup (`seen`) and the
  click path work unchanged; network-captured listings send
  `row_index: -1` (no row yet).
- price is `listing.price.{amount,currency}` (currency already the short
  trade id), seller is `listing.account.name`, reward is
  `item.properties[type==76].values[0][0]`, mods are
  `item.explicitMods[].description` (plain strings also accepted).
- Responses arriving within 4 s of page init / SPA navigation are
  remembered silently (page-load fetches for already-listed rows — mirrors
  the DOM path's silent attach). Non-live search pages are excluded.
- The DOM MutationObserver + retry ladder + 2 s sweep stay on as the
  authority behind the hook; whichever path sees a listing first wins,
  `seen` dedupes the other. `seen` is FIFO-capped (500), so the sweep's
  "already handled" test is a WeakMap on the row element (`handledRows`),
  not `seen`: on a tab holding more than 500 live rows the cap would
  otherwise evict old keys every sweep and re-send those rows as new
  listings (reproduced: 1,200 rows → 27,400 stale re-sends in 40 s).
- The 2 s sweep reads only rows the observer saw arrive in the last 60 s;
  the whole page is re-read once a minute, and the reward check (which
  also reads every row) runs on those full sweeps once rows have named the
  reward. Reading every row every 2 s made the sweep's cost grow with the
  hours a tab stayed open, in a background tab whose timers Chrome rations.
  `net_stats` reports `rows` (at the last full sweep) and `sweepMsMax`
  (slowest sweep since the last hello) so that cost stays visible.

**Where a listing's delay goes (`timing`).** `index_lag_ms` is GGG's index
time to the listing reaching us. Since 0.8.3 the script runs at
`document-start` and wraps the `WebSocket` constructor, adding one passive
`message` listener to the trade site's live socket (`/api/trade/live/...`;
every other socket, ours included, passes straight through). The rest of
the script still starts at DOMContentLoaded, as it did under
`document-idle`. Each `/api/trade/fetch` call is attributed to the latest
push before it, which splits the delay:

- `index_to_push_ms` (derived server-side) = `index_lag_ms` −
  `push_to_fetch_ms` − `fetch_ms`: GGG's side, plus clock skew and the up
  to 1 s truncation of the second-granular index time;
- `push_to_fetch_ms`: the page reacting to the push. A page bogged down
  by hours of accumulated rows shows up here;
- `fetch_ms`: the details request itself;
- `hidden`: whether the tab was in the background.

All four are logged on `listing_received`. `push_to_fetch_ms` is null when
no push was seen (an older script, or a socket opened before the hook);
`net_stats.liveSockets` says whether the hook found the socket at all.

**Slow tabs (`sniper.tablag`).** A busy tab left open slows down: Mageblood
went from ~1.6 s to 4-6 s over a day and back to ~1.6 s on reload, while
quiet tabs barely moved. Per tab, the server keeps the median delay of the
first 15 network-captured listings after a page load and of the latest 15.
A tab is slow when its recent median is ≥ 2.5 s, ≥ 1.6 × its freshly loaded
median, and ≥ 1 s above the other tabs' (when every tab is slow it is GGG,
and a reload changes nothing). It clears under 2 s or 1.3 ×. The tabs
pill turns amber and an amber bar under the status strip reads
`⟳ RELOAD Mageblood (+2.7s lag)`: the recent median minus the freshly loaded
median, or minus the healthy tabs' median when the page has no fresh
figure (`overlay._reload_notes`). `tab_slow` and
`tab_recovered` are logged. Only a real reload resets a tab: the hello's
`page_id` (one per page load) and `page_age_s` tell it apart from the app
reconnecting, which every app restart does to every tab. A page first seen
already older than 15 minutes has no fresh baseline and is judged against
the other tabs only. Replayed over the logs, the rule flags Mageblood about
4 hours after a reload, at 2.6 s against 1.55 s fresh.

Python -> Userscript:

```json
{ "type": "click_travel", "search_id": "...", "listing_id": "...", "retravel": true }
```

`retravel` is present (and `true`) only for a re-travel to a listing
already traveled to — see "Re-travel" below; a userscript older than 0.8.6
ignores it and answers `already_clicked`.

Userscript replies with `{"type": "click_result", "listing_id": "...",
"ok": true|false, "reason": "..."}` so failures (row gone, button missing,
item no longer available) surface in the overlay instead of failing
silently.

Heartbeat: userscript sends `{"type": "hello", "search_id": ..., "tab_id":
..., "search_reward": ..., "search_kind": ..., "live": ..., "version": ...,
"net_stats": {...}, "page_id": ..., "page_age_s": ..., "live_error": ...,
"live_close_code": ...}` on connect and every 30s;
the overlay shows a per-tab connection indicator so a dead tab is visible
before it costs a snipe. `search_reward` is the majority reward among
visible rows when there are any (their exact spelling), else the search
form's "Map Completion Reward" dropdown (`Foil ` + its value, readable with
no results at all), else the page-load `window.tradeOpts` state, which the
current site no longer ships — it tells the trade pricer what to price
before the first live push arrives. While it is unknown the script looks
again every 2 s (the form can render after the first hello). `search_kind` is `"valdo"` or `"any"`; absent means
`"valdo"`, so an older userscript keeps its scored behaviour.

`live_error` is `null`, or `"socket_closed"` / `"retry_limit"` /
`"rate_limited"` once the page's live search has died while the tab stays
open. From the site's trade.js:
after 5 failed reconnects `scheduleLiveSearch` shows the toast "Live Search
retry limit exceeded / Please refresh the page and try again" (timeout 0)
and calls `cancelLive`; a socket closed with code 1013 shows "Rate-limiting
is active for your account" and is not retried. The script matches either
text inside `div.toast-container` (the container is in the progenesis
snapshot; the toast markup is not, so no inner class is relied on), via a
MutationObserver plus the 2 s sentinel, and re-hellos at once. The flag
sticks until a new search is opened in the tab (a refresh reruns the script
clear); the toast that set it is remembered so it cannot re-fire on that
next search.

`"socket_closed"` (0.8.8+) comes from the live socket itself, not a toast:
the push clock's constructor wrapper also tracks each live socket's
`open`/`close` events (`liveSock`). Once a `/live` page has had no OPEN live
socket for `LIVE_DOWN_MS` (20 s), the flag is set and a hello goes out at
once. A retry that never opens keeps the outage's original start. The close
and open events re-check immediately, and a one-shot timer catches the
deadline: unlike the 2 s interval, it is not held back in a background tab.
The flag clears, with another immediate hello, the moment a live socket
opens. Why 20 s: after an unexpected close trade.js waits
`min(10 + attempts*5, 60)` s before each retry (30 s on a 1012 restart) and
toasts "retry limit exceeded" only after the 5th failure, minutes later.
In that window the tab pushes nothing: an expired session, a dropped
connection, or a background tab whose retry Chrome delays until it is
brought to the front, which happens with many live tabs open. A blip that the
first retry fixes (10 s) stays silent. A toast reason replaces
`socket_closed`, never the reverse. `live_close_code` is the last close's
code (`null` before any), logged with `live_search_stopped`; the server
also logs `live_search_resumed` when a tab's error clears.

Either way, the server keeps such a tab listed even if its URL is no longer
`/live`, logs `live_search_stopped` once, and the overlay shows a big red
LIVE SEARCH STOPPED bar naming the tab (or "all tabs"), with a hint
for the reason. It also adds `stopped: <tab>` to the tabs pill and plays the
Windows error sound once per tab as it goes down (never a listing alert
sound, so it cannot be mistaken for a snipe). If the window is minimized and
the alert pop-up is on, it pops up as for an alert, cropped to show the bar.

`live` is `false` when the tab is on a plain (non-live) search page — its
URL does not end in `/live`. Those results were never pushed, so the
userscript forwards none of its rows (it still marks them seen, so they
cannot resurface as pushes once live search is activated) and the server
leaves the tab out of the searches and drops any listing it sends
(`listing_ignored`, reason `not_live`). Absent means `true` (scripts older
than 0.8.4). The check runs at send time, because the site switches between
a plain and a live search in place, without a reload.

## Generic live searches

A tab whose query has no `map_completion_reward` filter is watching
something other than a Valdo reward — any item the user built a search for.
The userscript decides this from, in order: the search form's "Map
Completion Reward" dropdown (a picked reward = Valdo; "Any" = generic unless
one of the first rows carries the Reward property, i.e. a Valdo search left
on Any); the page-load `tradeOpts` state; then 5+ rows with no reward. The
dropdown is in the DOM even while its filter group is collapsed, so a fresh
generic tab is known before its first result, and the script re-hellos the
moment its `search_kind` changes instead of waiting for the 30 s heartbeat.
Those listings take a bypass lane (`margin._generic_decision`): no
reference lookup, no mod scoring, no threshold, no warm-up hold. They alert
on arrival, because the user's own live search already encodes what they
want and what they will pay, and the only thing the app can usefully add is
speed.

Detection is deliberately asymmetric. A stale or unreadable `tradeOpts`
also looks like "no reward filter", so **unknown means Valdo**: the cost of
guessing wrong that way is a tab keeping its existing behaviour, whereas
the opposite mistake turns a Valdo tab into one that alerts on every
listing regardless of profit.

Generic alerts carry `difficulty = 0`, which makes `net_yield`
return `None` — they can never enter the Score column or perturb the Valdo
ranking maths. A generic alert holds the top slot above every ordinary
Valdo alert (only a jackpot tier outranks it): it comes from a
search the user built by hand for one item, so it is the rare one worth
interrupting for.
Generic alerts rank newest first among themselves (they have no efficiency
figure); Valdo alerts keep their natural order below, so a session with no
generic tabs open ranks exactly as it always did.

**Jackpot tier.** A Valdo alert whose net AND yield both clear
`alerts.jackpot_min_net` / `jackpot_min_yield` (`margin.is_jackpot`) is a
jackpot. It outranks every other alert, generic hits included: it clears
both bars, so it is what the hotkey takes.
Generic hits and currency mismatches are never jackpots (the scam guard's
case must not be pushed to the top). Chaos and alchemy prices are not
mismatches at all (see Scam guard), so they can be jackpots. A jackpot
gets a magenta banner, frame and feed row, and plays an alarm once (a super
jackpot its own alarm, once; `alerts.alert_sound` picks a
batch's one sound: super, then jackpot, then generic, then Valdo). The
play count (`sound.JACKPOT_PLAYS` / `SUPER_JACKPOT_PLAYS`, both 1) is baked
into the WAV (`sound.repeat_wav`, cached per volume), so
it is still one async PlaySound that a mute can cut off.
`alerts.sound_style` picks what an empty sound setting plays
(`sound.builtin_wav(kind, style)`, synthesised once into the temp folder,
named by a hash of its recipe). `short` is the `SHORT_NOTES`
blips for the routine kinds: 0.11-0.17s, full level within 2ms. `jingle`
(the default since 1.3.17) is the `JINGLE_NOTES` chimes: overlapping near-pure sines with a 6ms
attack and a bell decay, 0.35-0.40s, half level within 5ms. Jackpot and
super jackpot get a fanfare in each style. `short`: `FANFARE_NOTES`
(`synth_fanfare`), a rising run whose overlapping notes ring into a chord,
with octave, a detuned shimmer and vibrato easing in, 0.98s / 1.15s, at
their loudest-100ms level within ~2ms. `jingle`: `CHIME_FANFARE_NOTES`
(`synth_chime_fanfare`), the same run as the jingle's bells (no vibrato
or shimmer, its 6ms attack), 1.16s / 1.24s. 1.3.14-1.3.15 shared one
fanfare between the two, which read as "the style does nothing" when
previewed. Played once: 1.3.13 repeated the
pattern (`sound_plays`), which was grating on jackpots and unwanted on
routine alerts, so it was withdrawn (an old key is ignored). `windows` is
the Windows files. All built-in sounds match their loudest 100ms RMS to
the Windows sound they replace (`SHORT_LEVELS`). The ⚙ panel's Alert
sounds row (with previews of both jackpot sounds, each button naming what
it plays in the picked style: `_jackpot_sound_name`) switches it live,
saves it as `sound_style` in scoring_overrides.yaml (wins over config.yaml)
and plays the pick. 1.3.11's `short_sounds: false` still maps to `windows`
unless `sound_style` is set. Long sounds made the user wait for them to finish before
pressing; PlaySound itself returns in under 1ms here, idle or interrupting. Until the alarm has
finished (its WAV's length), a routine alert sound is skipped so it cannot
cut it off. A travel that fails because the listing is gone
(`click_result` reason `row_gone` or `item_no_longer_available`) stops the
alarm early once every jackpot in the batch that set it off is gone
(`jackpot_sound_stopped` is logged); any other failure leaves it ringing,
since the listing may still be there. The banner is not clickable, and the
window is never pulled forward.

A **super jackpot** is a jackpot that also clears
`alerts.super_jackpot_min_net` / `super_jackpot_min_yield`
(`AlertStore.is_super_jackpot`). Requiring the jackpot first keeps every
jackpot exclusion and means super bars set below the jackpot bars cannot
skip a tier. `AlertView.super_jackpot` implies `jackpot`, so code that only
knows jackpots still treats one correctly.

A **super mega jackpot** is the top tier, the same chain one step further:
a super jackpot that also clears `alerts.mega_jackpot_min_net` /
`mega_jackpot_min_yield` (60 / 10 shipped; `AlertStore.is_mega_jackpot`).
`mega_jackpot` implies `super_jackpot` and `jackpot`. The rank key is
(mega, super, jackpot, generic, yield or recency). The overlay styles all
three tiers through one `_Tier` palette (magenta, gold, cyan for mega).
Each tier plays its own fanfare once (sound kinds `jackpot` / `super` /
`mega`; the mega fanfare is built to be unmissable: `SHORT_LEVELS` 0.21
vs 0.13 (~4dB louder), ~2s vs ~1.1s, a chord hit at 0ms, three rising
overlapping chord hits 0.14s apart and a big high chord over a low root;
`Alarm04.wav` in the Windows style), and `alert_sound` picks the highest
tier in a batch.
None of this touches the click path: one press is still one travel.

## Scam guard

The MISMATCH banner fires when the listing's currency differs from the
currency of the map's reference price (e.g., reference in divine, listed
in exalted — the classic "20 exalted instead of 20 divine" bait). The
overlay shows both currencies prominently. Margin is still computed
correctly via chaos normalization; a mismatch warns, it never blocks.

Chaos and alchemy (`margin.SAFE_LISTING_CURRENCIES`) never count as a
mismatch: chaos is the normalization unit and alchemy a cheap orb with a
solid poe.ninja rate, so a Valdo map listed in either is a seller
under-pricing it, never bait. No banner, no red price, and the jackpot
tiers apply. An alchemy price needs poe.ninja's rate (there is no manual
fallback for it in `currency_rates`); without one it is `no_rate`.

## Failure risks

`mod_risks` (`config.ModRisk`, matched like a pairing but one pattern is
allowed) model mods that can make the map FAIL rather than be harder:
Protect the Altar under less damage/delirium, an
unclearable Breach. Blight, Legion and Breach also carry a 5% floor
(Ultimatum's plain entry is 10%), each stepping aside via `unless` for its
mechanic's bigger risk so the floor never stacks on it. A failed map pays nothing and the asking price is spent,
so `margin.evaluate` computes an expected value:

    net = (1 - p) x reference - listing price - running_cost
    p   = 1 - prod(1 - fail_chance_i)   (independent risks)

`risk_cost_div = p x reference` is carried on the Decision for display only;
it is already inside `net_div`. Everything downstream (yield, the cutoff,
jackpot, hotkey ranking) reads `net_div`, so none of it needs to know about
risks. A risk at 0 is skipped at compile time. Chances are tuned in the ⚙
panel (stored under `risks:` in scoring_overrides.yaml); patterns stay in
config.yaml. Difficulty multipliers and failure risks must not describe the
same thing twice: the old Ultimatum pairings were removed when the risk
replaced them.

## Mod warnings and difficulty scoring

The userscript scrapes the map's mod lines into `mods`. Two rule engines
consume them (both: case-insensitive substring by default, `regex: true`
for regex, `match_all` for combos where every pattern must hit):

**`mod_warnings`** — hard rules with severity:

- `warn` — chip on the overlay; the alert still fires.
- `block` — listing downgraded to log-only: no sound, no overlay alert,
  regardless of profit.

**`mod_scoring`** — difficulty scoring that raises the alert cutoff:

- Each rule can set `min_base` (raises the base score floor), `multiplier`
  (scales the final score), and/or `warning: red|yellow` (colored ‼ chip on
  the overlay: VOID red; BLIGHT yellow).
- `score = max(base_default, min_bases of matched rules) x product of
  matched multipliers`. base_default is 25 (a clean Valdo map is assumed
  meaningfully hard); min-bases take the max, not the sum.
- `required_net_div = thresholds.min_yield (or per_map) x
  score / 100` — the base threshold is calibrated for a 100-difficulty
  map; a 200-difficulty map needs 2x the profit, a 50-difficulty map only
  half. Example: The Feared (base 100) + 100% Delirious (x1.8) = 180
  points -> 1.8x the base threshold.
- Alert ranking and the hotkey's best-pick use **yield** (shown as SCORE)
  — net divine per 100 difficulty (`margin.net_yield`) — not raw surplus.
  `net_div` is shown as EV (expected value): the flat running cost is
  already subtracted and failure risks scale the market price down.
  Code and config keep the names net/yield; only the overlay says EV/SCORE.
  The hotkey should take the map that pays best for what it costs to run.
  A clean 25-difficulty map at +20 div (80/100D) outranks a Feared+VOID
  map at +50 div (4/100D). This is the overlay's SCORE feed column, and
  the same unit as the threshold — yield >= threshold is the alert
  condition, together with a flat floor `net >= thresholds.min_net`: an
  easy map can reach a high yield on a profit too small to travel for.
  A map with the VOID mod (`margin.is_void_map`: "sent to the void") must
  clear `thresholds.void_min_net` instead when that is higher (0 = off; ⚙
  Alerts tab, saved as `void_min_net`).
- Baseline rule values (config.yaml): Feared 100 / Twisted 50 / Einhar 80 /
  invitation bosses 60 / porcupines 20 (inert while base_default is 25);
  multipliers: ghosts 3-4 x2.2, void x2 (+warning), fatal x2, delirium
  x1.8, increasingly lethal x2.3, reflect x1.1. (Bismuth's warning and 30%
  fail risk were removed once GGG fixed it bugging out maps.)
- A changed default must reach users who saved the panel (it saves every
  value, so the old default sits in scoring_overrides.yaml): add the old
  value to `RETIRED_MULTIPLIERS` / `RETIRED_FAIL_CHANCES` in config.py. A
  saved value equal to a retired default is ignored, so the new default
  applies; anything else the user set still wins.
- `ModScoring.annotate` lists mods biggest multiplier first (a row with
  none counts as ×1; a higher base breaks ties, then the listing's order),
  so the alert card and the history hover both read hardest-first.
- The alert's line under the reward leads with the map's layout
  (`map_area`, its Map Area property; `Map: Strand`).
- Match texts are best-effort guesses at the live mod wording; every
  listing's full mod list lands in `logs/*.jsonl`, so verify and tune the
  patterns against real captures.

## Price cache and margin engine

**Primary reward pricing — official trade API unid averages (added
2026-08-09; poe.ninja's per-map medians proved inaccurate in practice):**

- For every *active* reward (a connected tab's `search_reward`, plus
  rewards seen in listings within the last 30 min), the trade pricer
  searches the **unidentified** version of the unique —
  `POST /api/trade/search/{league}` with `name` (verified: `name` matches
  unid uniques; base-type search is a 1c gamble bin), `identified: false`,
  `status: securable` (instant buyout only - `trade_pricing.listing_status`;
  `any` let offline sellers' stale prices and negotiable `~price` listings
  undercut the market: Headhunter read ~161d against a real 184d),
  `mutated: false` (Foulborn: No - Foulborn uniques trade at their own
  prices and a Valdo reward is never Foulborn), no foil filter (foil doesn't matter; foils list at
  market parity) — then fetches the cheapest `max_listings` and stores
  the **average** in the PriceBook.
- Cadence: the loop wakes every 15s so a newly-opened live search is
  priced within seconds; each reward re-prices every
  `trade_pricing.refresh_minutes` (30 min default, floor 5). Every active
  reward re-prices each cycle, so the request rate scales with the number
  of open live searches — 10 min earned a 30-minute API backoff on a busy
  session. Requests are paced from the API's own `X-Rate-Limit-*` headers
  (a blind 3s only until the first response teaches us the real budget),
  and 429/Retry-After backs off exponentially. `POESESSID` from .env is
  attached when present.
- ToS stance: these are supplementary PRICING queries like poe.ninja was
  — a handful of requests per refresh cycle — not listing polling for
  snipes (which remains push-only via the live-search tabs).
- Reference precedence: session override (⚙ panel) -> manual `prices:` ->
  trade average -> poe.ninja median (fallback until the first trade fetch,
  or once the trade average is older than `cache_max_age_minutes`, 12h).
  A trade average past its TTL (2x refresh: its search was closed, or the
  API is backing off) is still used and shows as overdue; ninja's per-map
  median is far worse (a 199d Headhunter read 342d). Currency rates still
  come from ninja.
- Listing hold: a Valdo listing whose reward has no primary (trade or
  manual) price is held, not judged on the ninja median - until the startup
  warm-up ends, and after it for up to 5 min per reward (`MIDSESSION_HOLD_S`,
  a search opened mid-session). Rewards the trade API has no listings for,
  and rewards the warm-up already gave up on, are not held.

### Session price overrides

A reference price is occasionally just wrong - a thin unid market, an
average that lands badly - and every profit figure downstream inherits the
error. The ⚙ panel's **Reward prices** section pins a corrected price, in
divine, per active reward; blank means automatic. Rules:

- The pin wins over every automatic source and counts as a *primary* price,
  so it also releases a reward the startup warm-up is holding (exactly the
  case of a unique the trade API cannot price at all).
- It applies to listings from then on, like the scoring edits; alerts
  already on the overlay keep the numbers they were judged with.
- The automatic price stays visible beside the field (`· auto 203 divine`)
  and keeps refreshing underneath, so clearing the pin returns to a current
  price rather than a frozen one.
- Anything priced from a pin is flagged `✋ YOUR PRICE` on the alert and
  `your price` (amber) on its Watching row - the profit came from a typed
  number, not the market.
- **Never persisted.** Unlike the scoring panel, pins are not written to
  `scoring_overrides.yaml`: a correction that outlived the market that
  justified it would be worse than the error it fixed.


- Source: poe.ninja economy API. **Verified 2026-08-09** (docs at
  poe.ninja/docs/api; the old `/api/data/*` endpoints are dead):
  - `GET /poe1/api/economy/leagues` — first entry is the current challenge
    league (currently "Covens"); `league: auto` in config resolves this
    at startup.
  - `GET /poe1/api/economy/stash/current/item/overview?league=X&type=ValdoMap`
    — foil Valdo maps ARE tracked as a distinct type (~1500 lines). Each
    line's `variant` is the reward name ("Foil Mageblood"), matching our
    `reward` field; several map-name lines share one reward, so the
    reference price is the **median chaosValue per variant** (robust to
    single price-fixed listings).
  - `GET /poe1/api/economy/stash/current/currency/overview?league=X&type=Currency`
    — `chaosEquivalent` per currency name for chaos<->divine normalization.
  - Etiquette (their docs): descriptive User-Agent with contact, ETag
    conditional requests, don't poll faster than a few minutes. Responses
    are CDN-cached ~30 min.
- Manual `prices:` entries in `config.yaml` (keyed by reward) always
  override the API; the API fills everything else.
- Cache refresh every 10 minutes, off the hot path.
- Profit = reference price - listing price, normalized to **divine orbs**
  (chaos <-> divine via poe.ninja rates). Thresholds
  (`thresholds.min_yield`, `thresholds.per_map`) are absolute
  divine amounts, not percentages; listings below threshold are logged but
  do not alert. Margin % is still computed for display. Alert ranking (and
  the hotkey's best-pick) uses profit per 100 difficulty — see the scoring
  section above.
- **What the ValdoMap overview prices (verified 2026-08-09):** each line is
  the market price of the *map itself* (stash-listed, keyed map name +
  reward variant), NOT the price of the foil unique reward. E.g. Foil
  Mageblood maps: median ~203 div vs regular Mageblood unique ~230 div;
  foil uniques have no separate poe.ninja lines. The within-reward spread
  is wide (43-225 div for Foil Mageblood) because bad mods (void on death,
  unmodifiable, etc.) discount a map heavily - the median is a fair mid
  reference, and mod warnings exist precisely to catch the discounted-for-
  a-reason listings.

## Live tuning panel

The overlay's ⚙ button opens a panel editing the base threshold, hotkey
combo, `base_default`, every scoring rule's `min_base`/`multiplier` (match
patterns and warning colors stay in config.yaml), and each active reward's
reference price (session-only — see "Session price overrides"). "Apply"
swaps the scoring engine live (affects listings from then on); "Apply +
Save" also writes `scoring_overrides.yaml` next to config.yaml, which is
merged over `mod_scoring` at startup — so quick tweaks survive restarts
without touching the commented main config. Price pins are the one thing
deliberately left out of that file.

Layout: a pinned header (search box + the save/error note, so feedback is
always in view) over five tabs of cards. Alerts: When to alert (one
EV/SCORE table: the alert bars and the three jackpot tiers, then the Void
EV bar), Alert tiers, Sounds. Travel: Hotkeys, Auto travel & buy, Shop
marker. Map scoring: Costs (running cost), Failure risks, Deadly pairings,
Base difficulty, Difficulty multipliers (both rule lists alphabetical).
Searches: Live searches (with fast Chrome), Reward prices. General: Window
(always on top, the alert pop-up), Files. The auto travel master switch
is also the AUTO ON/OFF button in the status strip (`Overlay._toggle_auto`):
it applies at once and saves through the same `_save_overrides` as the
panel. The search filters rows by
label and hover hint; a query matching a section title shows the whole
section; rows are hidden with `grid_remove()` so they return in place.

## Hover help

Every part of the overlay explains itself on hover (`overlay.HELP`, bound
with `Overlay._bind_help`):
- **Instant.** The popup opens the moment the pointer arrives. An earlier
  350 ms delay read as a sluggish UI. It is ONE window, built at startup
  (`_build_help_win`) and only re-filled, moved, shown and withdrawn, so a
  hover never pays for creating a window (~50 ms from `<Enter>` to visible).
  It is bound with `add="+"` so it never displaces a widget's own hover
  handler (the travel button's tint), and any click closes it. Help is
  display-only: it never acts on a listing.
- **One target, many widgets.** A stat cell is a frame, a caption and a
  value. Moving between them neither hides nor re-places the popup.
  `member_of` widens a target to everything inside a container, for rows
  rebuilt every render inside a frame that persists (the price panel). The
  frame is bound once and each new row per render, so handlers never stack.
- **Never over what it explains.** Stat help opens below the whole stats
  row, and price-panel help below the whole table. Popups stay inside the
  overlay's width and flip above when they would leave the screen.
- **Worked examples must match.** EV, SCORE and DIFFICULTY add a live line
  that works the sum through for the listing on screen
  (`_net_breakdown`, `_yield_breakdown`, `_difficulty_breakdown`). Each
  builder returns nothing unless its parts reproduce the figure shown, for
  example when a conversion from another currency is not on screen, or when
  the running cost was changed after the alert was scored.

Reward prices show in the idle card's Watching panel (below) and under a
Valdo alert's name (`Reward worth 101d · price checked 2m ago`; prices
normally come from trade, so only another source - last session, poe.ninja,
a pinned price - is named). There is no separate Watching line at the top of
the overlay any more: it repeated the panel and pushed the alert card down. `RewardPrice.age_s` is the age at push time. The
overlay counts on from when the push arrived, and re-renders both lines every
30 s, so the age keeps ticking between pushes.

**Watching panel.** With no alert on screen, the card drops its four
dashes and the space goes to a table of every searched reward - including
one whose tab just opened and has no price yet ("pricing…") - then a line
for any tab that is not a Valdo reward search (`⚡ 1 other live search`,
`1 tab still loading its search…`). Each row: a trust dot, the reward, a
note (age or why to double-check), the price, and ↻. Dot, note and price
are coloured by how far to trust it (`_price_status`):
- green: a trade price no older than 1.5 × `trade_pricing.refresh_minutes`;
- amber: overdue (older than that, e.g. rate limited), last session's
  price, a poe.ninja estimate, or a pinned price;
- red: no buyable listings;
- ↻: being re-fetched (state from `WarmupStatus`).

Each row's ↻ is a **recheck** button (`App.request_price_recheck`). One click
queues one fetch for that reward: it jumps the scheduled queue, wakes the
price loop's nap (`_price_nap`), and goes through the same `TradePricer`,
so rate-limit headers and the 429 backoff still apply; a request that hits
a backoff is kept and runs after it lifts. While queued the row reads
`recheck queued` (state "queued") and the ↻ is blank; a repeat click while
queued or fetching is ignored.

This lets a price be judged before an alert arrives. The panel replaces the
old warm-up panel, which showed only while pricing was busy. It hides while
an alert is up, because the alert's own reward-value line covers that.
Hovering a history row adds that reward's current price and age, so a
listing can still be judged after its alert has gone.

## Click-to-travel and the confirmation dialog

- Every alert row on the overlay (top pick and runners-up) is clickable;
  a click sends `click_travel` for exactly that listing. One user click =
  one server action, same PoE-process gate as the hotkey. Clicking
  consumes only the clicked alert (runners-up stay), while the hotkey
  keeps its configured consume mode and always targets the top pick.
- Hot items (verified from the in-demand-confirmation.html snapshot,
  2026-08-09): there is **no modal** — after the Travel click, the same
  `direct-btn` gains class `expired` and its text becomes
  "In demand. Teleport anyway?". The userscript watches that row's button
  for 3 seconds after its single travel click and clicks it **at most
  once** when the in-demand text appears, reporting
  `click_result {ok: true, reason: "auto_confirmed"}`. This completes the
  same single user-initiated action — never a second travel, never
  retried, inert outside the 3s window.
- Sold items (verified from the progenesis snapshot, 2026-08-09): the row
  swaps its buttons (`.btns` gets `display: none`) for
  `<span class="error">Item no longer available</span>`. The same 3s
  post-click watch reports `click_result {ok: false, reason:
  "item_no_longer_available"}`; if the error span is already present when
  `click_travel` arrives, the click is not attempted at all. The overlay
  shows TRAVEL FAILED in a red bar at the very top of the window (plain
  words, e.g. "item already sold"; it clears after 10s, on the next press,
  on a travel that works, or on a click) and drops the traveled pin, and the AlertStore hands
  back the runners-up that press had cleared (see "Hotkey and focus path"),
  so the next-best alert takes the top slot and is targetable immediately.
- Re-travel (verified from the progenesis snapshot, 2026-08-09): the site
  disables a Travel button once used or left too long — `direct-btn expired
  disabled`, `title="Item must be refreshed"` — and every row has its own
  Refresh button (`.left button.refresh`, hidden on sold rows). Clicking a
  listing on the overlay that was already traveled to (by hotkey or click)
  sends `click_travel` with `retravel: true`, unless the last travel to it
  was under 2 s ago (`RETRAVEL_GAP_S`: a double-click is not a request to
  travel twice). The userscript then clicks the row's Refresh, waits up to
  5 s for the Travel button to come back enabled with its normal label, and
  clicks it **once** (`ok: true, reason: "refreshed"`; `"retravel"` when the
  button was still enabled and no refresh was needed). It fails with
  `refresh_timeout`, `refresh_missing`, `retravel_busy` or
  `item_no_longer_available` and never retries: one user click = one
  travel. The refresh is the site's own one-listing read, the same request
  the user's own Refresh click makes. The hotkey re-travels too, in one
  case only: a press that finds no live alert, while the traveled listing
  is still pinned on the card (`alerts.traveled_display_seconds` since its
  last travel; a failed travel drops it, as it drops the overlay's pin).
  This exists because a travel pressed inside a map does not go off. The
  site still marks the button used, and the second press used to be ignored
  as "no active alert". A live alert always takes the press first. The same
  2 s gap applies: a press within it logs `hotkey_noop` `just_traveled`.
  A re-travel by hotkey logs `hotkey_press` with `retravel: true`. On the
  card, the TELEPORT button reads TRAVELING… (inert) for the first 2 s after
  a travel, then TELEPORT AGAIN (clickable). Its keycap shows only when the
  hotkey would do the same, i.e. no live alert is queued.

## Automatic travel and purchase (opt-in)

`config.auto_travel` (`AutoTravelConfig`) is the one deliberate exception to
the default one-input-one-action posture. It is off by default and confined
to its own config section; with it off, the app behaves exactly as before.

Flow (`App._schedule_auto` → `_auto_travel_after` → `_travel(auto=True)`):

1. A newly inserted alert is checked before anything else can consume it.
   It must be a live `alert` (not muted, not below threshold/blocked) and
   match either rule: its tier is in `AutoTravelConfig.tiers`, or
   `net_div >= min_ev` (when `min_ev > 0`). Non-Valdo hits have no EV and
   are not a tier, so they require `include_generic: true`.
2. The game must be detected running, and at most one completed travel per
   `cooldown_s`. A short `delay_s` lets another alert preempt the queued one:
   priority is (tier, EV per 100 difficulty), and the better candidate
   cancels the pending task.
3. On firing, the listing is consumed exactly as a hotkey press consumes it
   (`AlertStore.consume`), the overlay is pushed, and `_travel(auto=True)`
   sends one `click_travel` over the exact tab connection. There is no
   retry: a failure returns the app to normal alerting. The travel also
   focuses PoE exactly as the hotkey path does.
4. With `buy`, an automatic travel arms `PendingPurchase` (listing, seller,
   stash cell, deadline of `PURCHASE_ARM_S` = 20s). `AreaEntered` from
   `clientlog` schedules the click only when the area id contains
   "Hideout" (all player hideouts do, e.g. `HideoutTemplarLab`), then waits
   at least `BUY_MIN_DELAY_S` (1.5s; `buy_delay_s` defaults to 3) for the
   loading screen and starts a **Ctrl+left-click loop** on the cell's
   centre. The Ctrl modifier is what completes a Merchant's Tab purchase
   (the same as a vendor buy); a plain click only opens the item. The loop
   clicks at 0, `buy_click_interval_s` (0.5), 2×… until `return_after_s`
   (8s) from the first click, capped at `MAX_AUTO_BUY_CLICKS` (200), then
   focuses the game and types `/hideout` + Enter. `return_after_s: 0` means
   one click and no return; disabling the feature mid-loop stops both. The
   coordinates come from `shopgrid.cell_box` in the game's physical pixels,
   mapped through `GameRect.to_tk` into the process's screen coordinates
   (`auto.cell_click_screen`). A failed travel
   (`item_no_longer_available`, `row_gone`) cancels the armed purchase and
   the running loop.
5. Every step logs a structured event (`auto_travel_scheduled`,
   `auto_travel`, `auto_buy_armed`, `auto_buy_scheduled`, `auto_buy`,
   `auto_buy_skipped`, `auto_travel_skipped`), and the overlay's status line
   shows one `AutoAction` line per step. The panel (Alerts → Auto travel &
   buy) edits the config live and persists it under `auto_travel` in
   `scoring_overrides.yaml`.

AFK brake (`auto_travel.max_unattended`, 2 by default; 0 = off). After
that many automatic travels with no keyboard or mouse input from the
player, the app switches auto travel off by itself
(`App._count_auto_travel`). It logs `auto_travel_braked`, notes "AUTO OFF ·
N auto travels with no input from you", and puts `AutoSwitched(enabled=False,
reason="unattended")` on the bus. The overlay mirrors that on the AUTO
button and in the panel and saves it, without sending it back. The travel
that trips the brake keeps its armed purchase (`_auto_finish_id`, checked by
`_buy_allowed`), so the player is not left in a stranger's hideout. A
switch by the player (`set_auto_travel`) clears that. Input comes from
`sniper.playerinput`: `InputWatch.poll`, run every 0.25 s by
`App.input_watch_loop`, compares GetLastInputInfo's stamp. A mouse move
counts, and nothing is hooked. Input the app synthesizes runs inside
`playerinput.injecting()`: the focus ALT tap, the Ctrl+clicks and
`/hideout`. Input stamped inside one of those spans (plus 0.3 s) is not the
player's. A hotkey press, an overlay travel click and any panel change also
reset the count. A player input that lands within a poll of an injection
can be masked, but the player's next input is not.

Deliberate limits: the click loop is capped at 200 clicks, there is no
retry after a failure, no purchase confirmation, and no click while PoE is
not running or not focused (each click re-focuses first). A delay below 1.5s
is clamped because the area-load line is written about a second before the
zone is usable. The auto-buy path needs the client log and the calibrated
shop grid; without either, the travel still happens and the purchase is
skipped with a logged reason. `/hideout` is typed through `VkKeyScanW`, so
the command respects the active keyboard layout.

## Hotkey and focus path

- `keyboard` registers one global hotkey (default in `config.yaml`). The
  combo's trigger key is hooked directly (`keyboard.hook_key`), not via
  `add_hotkey`: in keyboard 0.13.5 add_hotkey only matches when the held
  keys are exactly the combo (a press while Shift/Ctrl/a skill key was down
  never arrived, not even in the log) and fires on every auto-repeat. The
  hook acts on the first key-down until key-up, ignores extra held keys, and
  still requires the combo's own modifiers (`ctrl+f9` needs Ctrl).
  Multi-step combos (`a, b`) are rejected.
- An AlertStore keeps the non-expired above-threshold alerts; the hotkey
  always targets the one with the **highest profit per 100 difficulty**
  (a jackpot first, see the Jackpot tier above). The
  overlay shows the top pick large plus up to 2 runners-up. Alerts expire
  after N seconds (config) to avoid traveling to a stale row.
- A press consumes: with `hotkey.consume: all` (default) the whole store is
  cleared, so a second press without a new alert does nothing; with
  `consume: top` only the best is popped and runners-up stay targetable.
  Either way one press = at most one click, and a consumed listing can
  never be clicked again (dedup against a consumed-ID LRU).
- **A travel that fails gives the runners-up back.** The listing that failed
  stays consumed forever (it is the one we just learned is unavailable), but
  the alerts the press cleared as collateral are restored with their
  original expiry, so the next-best immediately becomes the top pick and one
  further press can take it. This matters because the failure usually
  arrives *after* the userscript's optimistic `ok`: it replies the moment it
  clicks, then watches the row for ~3s and reports
  `item_no_longer_available` if the sale lands first. So `ok: true` settles
  nothing in the AlertStore - only a failure, or the next press, releases
  the held collateral. A send that never left (dead tab) settles the same
  way, since no `click_result` is coming for it.
- On press: send `click_travel`, then focus the PoE window via
  `pygetwindow`/`pywin32`. Focus switching is a local OS action and is the
  only thing automated besides the single click bound to the press.
- `hotkey.raise_overlay` (⚙ panel toggle, on by default): every press also
  brings the overlay to the front (a minimized overlay is restored only when
  the press had a live alert, `HotkeyPressed.has_alert`), via
  `SetWindowPos(HWND_TOPMOST, SWP_NOACTIVATE)` / `SW_SHOWNOACTIVATE`
  (`gamewindow.raise_without_focus`) - never activating it, so the game
  keeps the keyboard. The press publishes `HotkeyPressed` on the bus first.
- `window.always_on_top` (⚙ panel toggle, on by default). Off, the overlay
  and its Settings window are ordinary (`-topmost` false), so a click on the
  game puts them behind; `raise_without_focus(topmost=False)` then raises
  with `HWND_TOPMOST` followed at once by `HWND_NOTOPMOST`, which lands the
  window above every ordinary window, still without activating it.
- Hotkey is inert (no-op with a soft warning) if the PoE process is not
  detected.
- A press while the alert pop-up shows also opens the whole window (see
  Alert pop-up).

## Alert pop-up

For users who keep the overlay minimized (`popup`: `enabled` true,
`opacity` 0.8, `dismiss_key` esc; all three in the ⚙ panel's General tab,
saved as `popup_enabled` / `popup_opacity` / `popup_key` in
scoring_overrides.yaml).

- **Show.** A new alert (after its sound) finds the main window minimized
  (`wm state` iconic): its normal size is remembered, the height limit
  lifted, `-alpha` set and the height cut to the alert card's bottom edge
  (`_popup_height`: the packed slaves' requested heights + padding down to
  `_card`, + `POPUP_GAP`) - all while still minimized, so Tk applies it as
  the window comes back and the full-size window never flashes up. Then
  `raise_without_focus` restores it with `SW_SHOWNOACTIVATE`: the game keeps
  the keyboard. A window already on screen is left alone. While the pop-up
  is up, every alerts render re-crops it after the layout pass (the card
  follows its content).
- **Expand** (`HotkeyPressed`, `Traveled`, or `<FocusIn>` - the user
  clicked into it): opaque, the remembered height, the usual minimum size;
  a width the user dragged is kept.
- **Dismiss.** `sniper.hotkey.KeyHook` hooks the close key globally, never
  suppressed (Esc still closes the game's panels), and it is a local action
  only, so no game gate. Its hook-thread callback checks the overlay's
  `popup_showing` Event and only then puts `PopupKeyPressed` on the bus. The
  overlay minimizes with `SW_SHOWMINNOACTIVE` (Tk's iconify is
  `SW_MINIMIZE`, which activates the next window in the Z order) and
  restores size and opacity once the window is minimized, so the next manual
  open is the normal window. A 100 ms `after` watch ends the pop-up the same
  way when the user minimizes it by hand.
- **Never call `ShowWindow` from the Tk thread with Python bindings that
  the call can fire.** Tk handles a minimize synchronously inside the call,
  and pywin32 has released the GIL around it, so a Python `<Unmap>` (or
  `<Leave>`...) callback crashes the interpreter (`PyEval_RestoreThread`
  fatal error, found in a real-window test). `minimize_without_focus`
  therefore calls it from a helper thread: the messages then reach Tk
  through its event loop, where callbacks are safe. That is also why being
  minimized is polled, not bound to `<Unmap>`.
- The close key and the teleport hotkey must not share a trigger key
  (`trigger_key`): keyboard keys a hook's removal by its trigger, so
  removing the second hook would fail. The panel refuses it; a config that
  does it runs without a close key (logged `popup_key_ignored`).
- Logged: `popup_shown`, `popup_expanded` (reason), `popup_dismissed`
  (reason, key), `popup_key_bound`.

## Muted alert tiers

`alerts.muted_tiers` (⚙ Alerts → Alert tiers, saved as `muted_tiers` in
scoring_overrides.yaml) lists tiers that never alert: `normal`, `jackpot`,
`super`, `mega` (`config.ALERT_TIERS`). `App._on_decision` asks
`AlertStore.tier_of` for an alert verdict and, when that tier is muted,
publishes the feed row with verdict `"muted"` (greyed, `[off]`, no tier
colour), logs `alert_muted` (tier) and stops: nothing enters the store, so
no card, sound, pop-up, shop-marker join or hotkey target. The listing
stays in `_recent`, so a click on its feed row still travels. Generic
(non-Valdo) listings are not a tier and always alert. The panel's toggles
call `App.set_muted_tiers` (logged `muted_tiers_updated`).

## Shop marker

After a travel lands, the item's cell (`listing.stash {name, x, y}`) is
outlined over the game while the seller's hideout loads, so it can be
clicked in Faustus' Merchant window at once. Draw-only: the marker never
clicks, sends input or reads the game's memory, so the one-press-one-action
rule is untouched. The opt-in automatic purchase (see "Automatic travel and
purchase") reuses the same grid geometry, but it is a separate path and
only runs with `auto_travel.buy` on.

- **Which items**: the marker belongs to one seller, since their hideout
  is where the travel goes. `spots[0]` is the item traveled to; the
  others are that seller's other alerts. The overlay remembers every alert
  it sees (`AlertsChanged`, first-seen time). At travel time it adds the
  seller's alerts seen within `SAME_SELLER_S` (180s) with a known cell and
  not found gone by a failed travel. An alert of theirs arriving later,
  while the marker is armed or up, joins it (`ShopMarker.add`). On screen
  it is drawn at once and the marker stays up at least `ADDED_MIN_S` (20s)
  more. At most 8 spots. Matching is on the account name
  (`listing.account.name`).
- **How a box looks**: its colour is its alert tier's (`ShopSpot.colour` =
  the overlay's `_Tier.accent`: magenta jackpot, gold super, cyan mega;
  "" = a normal alert, `MARK` green), the same colour the app paints that
  tier. With several boxes each gets a number badge (1 = traveled to), as
  same-tier boxes share a colour. Each box has a card (`_card`): a header
  band in the tier colour with the number (when several) and
  `ShopSpot.title` (the overlay's tier title: "★ JACKPOT", "★★ SUPER
  JACKPOT", "★★★ SUPER MEGA JACKPOT"; no band for a single normal box),
  then `caption` (reward) and `price`, then `stats` (`overlay._shop_stats`:
  EV · Score · Diff as the alert card shows them, empty for a non-Valdo
  listing). The tab name is left out. `place_cards` places them in
  priority order (the traveled item, then the higher tiers): a card never
  overlaps another card or ANY marked box and stays inside the window. It
  tries the spots around its box (above, below, flush left/right, beside)
  and is joined by a pointer (`_pointer`); when the boxes are packed too
  tight, it goes in the margin beside the shop grid, as near its box's
  height as fits, joined by a line ending in a dot in its box's middle
  (`_leader`; the dot says which box when the line crosses a neighbour).
  Cards are raised over every line. `draw` does all of this without
  touching the window, so it can be tested and previewed off screen; only
  the calibration Test writes a line above the shop.
- **Box labels in the app**: while `ShopMarker.boxes(now)` (the spots armed
  or on screen) holds two or more, the overlay maps listing id -> box
  number (`_shop_refresh_boxes`, re-run on arm/add/show/hide and every
  250ms tick while armed or up) and re-renders: the alert card's stash line
  reads "Box N · where" in the box colour, the mini grid fills its cell in
  that colour and outlines the seller's other marked cells in the same tab,
  runner bands get a coloured number badge, and feed rows get a coloured `BOX N` badge over their AGE column (mid row:
  a tag after the reward name was cut off by the window edge).
  One box is never ambiguous, so it gets no label.
- **When** (`shopgrid.ShopMarker`, fed by the overlay): the `Traveled` view
  supplies the item and an ok `ClickOutcome` for the same listing arms
  it. The first area load within `ARM_S` (20s) after that is the seller's
  hideout: the marker goes up. Any later load (leaving) takes it down, as
  does `shop_overlay.seconds` (60). With no client log the marker goes up as
  soon as the travel lands. Failed travels and listings without a stash
  spot never arm it. A travel reports twice: "sent" (ok) at once, then the trade
  site's answer up to ~2s later. The first arms the marker, so when the
  second says the listing is gone (`GONE_REASONS`: sold, row gone),
  `ShopMarker.drop` cancels it if that was the item traveled to (the travel
  never happened: the next area load is not that shop, and the box would
  sit over your own hideout or map for a minute) or removes just that box
  otherwise (logged `shop_marker_dropped`). Other failures, such as the
  "travel just sent" refusal of a quick second press, leave it alone.
- **Area loads** (`clientlog.ClientLogWatcher`, own daemon thread): tails
  `<game dir>/logs/LatestClient.txt` (else `Client.txt`; the game dir comes
  from the running process's exe, `shop_overlay.client_log` overrides) and
  publishes `AreaEntered` for each line matching
  `] Generating level N area "<id>"`. That line is written as the load
  starts, about 1s before the localised "You have entered ...". Verified
  against a real 3.30 log: `Generating level 60 area "HideoutTemplarLab"`,
  then "You have entered Cartographer's Hideout", with a 1.08s loading
  screen. `ClientLogStatus` says which file is followed (or none).
- **Where** (`shopgrid.place` / `cell_box`): PoE scales its UI with client
  height, the inventory panel is pinned right, and the Merchant window is
  centred in the space left of it. So one measurement (`ShopGrid`: grid
  left/top/size at width x height, physical pixels) gives size and top in
  proportion to height, and the grid centre a height-proportional distance
  left of the client centre. Default measured from a 2560x1440 capture: the
  blue border spans x 412-1261, y 345-1195 (12 cells of 70.8px). It was
  checked on that capture and, scaled down, over a 1280x720 window.
  A cell past 11 means a quad tab (24 cells per side), as on the alert card.
- **Drawing** (`shopoverlay.ShopMarkerWindow`): a borderless Tk Toplevel
  over the game's client rect with a `-transparentcolor` key background and
  `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`.
  Clicks fall through, and focus stays with the game: Tk never maps it, so
  it is shown with `SW_SHOWNOACTIVATE` + `SetWindowPos(SWP_NOACTIVATE)` and
  hidden with `SW_HIDE`. The app is DPI-unaware, so
  `gamewindow.game_client_rect` reads the client rect twice: in Tk's
  virtualised coordinates (where to draw) and, under a temporary
  per-monitor-aware thread context, in physical pixels (what PoE lays out
  in).
- **Mods panel** (`shop_overlay.panel`, ⚙ Travel toggle, saved as
  `panel` in shop_overlay.yaml; on by default): with the marker, the
  traveled alert (`spots[0]`, remembered as `_shop_view` when the travel
  arms the marker) is drawn as the app's alert card without the history:
  tier band, currency-mismatch banner, reward, price + currency, EV (its
  caption names the fail chance) / Score / Difficulty, warning chips,
  pairings, risks, the annotated mods (`_render_mods` with game-scaled
  fonts). It is a Tk Frame embedded in the marker's canvas
  (`create_window`), so it shares the marker's click-through, no-activate
  window and comes and goes with it. Where (`shopgrid.panel_box`, from the
  2560x1440 capture): the strip between the Merchant window's frame (grid
  right + 39) and the inventory (880 from the right edge), from the
  Merchant title (105 above the grid) down to 60 above the bottom, all
  scaled with height; narrower than `PANEL_MIN_W` (330) it keeps that width
  and reaches over the inventory. It takes the height its content needs;
  too tall, it is rebuilt at `PANEL_SCALES` (1.0 down to 0.68) until it
  fits. Cards are placed around it (`place_cards(avoid=...)`). The
  settings Test shows it too (the top alert, else a note), to check where
  it lands.
- **Purchase click**: while the marker is up the overlay reads the mouse
  every `BUY_POLL_MS` (15 ms): `GetAsyncKeyState` on the primary button
  (`VK_RBUTTON` when the buttons are swapped: it reads physical buttons)
  and `GetCursorPos`, both in the app's DPI-virtualised coordinates, the
  same as Tk's (checked at 125% scaling). A press inside a box released
  inside the same box is the purchase: every box, card and the panel come
  down (logged `shop_marker_bought`, then `shop_marker_hidden` reason
  `bought`). A button already held when the marker appears, a press
  outside, or a drag off the box do not count. Reading button state sends
  nothing to the game, so the one-press-one-action rule is untouched.
- **Calibration** (`shopoverlay.Calibrator`, ⚙ Travel): a dimmed layer
  over the game takes two clicks on the grid's corners (`from_corners`
  refuses tiny or far-from-square boxes), previews 12x12 lines, and Enter
  saves. Settings live in `shop_overlay.yaml` in the state folder (toggle +
  grid), separate from `scoring_overrides.yaml` so neither save can clobber
  the other. They win over `config.yaml`'s `shop_overlay`.
- Logged: `client_log`, `shop_marker_armed` (seller, spots),
  `shop_marker_bought` (box, listing, cell), `shop_panel_changed`,
  `shop_marker_added` (a later same-seller alert, on screen or not),
  `shop_marker_shown` (spots, game size, calibrated or not), `shop_marker_hidden` (reason),
  `shop_marker_skipped`, `shop_calibration_started/done`.

## Packaging and self-update

**One-file exe.** `tools/build_exe.py` runs PyInstaller (`--onefile
--windowed`) on `tools/exe_entry.py`, a two-line shim over
`sniper.__main__._run`, so the exe and a source checkout run the same code.
`config.yaml` and the browser script are bundled inside; `sniper.paths`
resolves them (`resource()`) from the bundle when frozen and from the repo
otherwise. The build ends with `ValdoSniper.exe --self-check`, which loads
the config, reads the bundled browser script and imports every native
module, exiting non-zero if anything is missing. The window icon is
generated from `sniper/icon.py`'s pixel map, so there is no binary in git.

**Where state lives.** Frozen, per-user files live in
`%LOCALAPPDATA%/ValdoSniper` (`paths.state_dir`), not beside the exe:
people run the exe straight from Downloads. The process `chdir`s there (so
`logs/` and `.env` resolve there) and `Config.state_dir` is that folder:
the user's `config.yaml`, `scoring_overrides.yaml` and `price_cache.json`
are written there and survive updates. Before 1.3.4 they sat beside the
exe; `paths.migrate_state` moves them on first start (never overwriting a
file already in the new folder; an untouched config template is deleted)
and the moved names are logged as `state_dir`. Only the updater's
transient `.new` / `.part` / `.old` stay beside the exe, since its swap is a
rename. Without `LOCALAPPDATA`, or if the folder cannot be created, the
exe's folder is used as before. ⚙ Settings → General → Open shows the folder. `load_config(path, defaults=bundled, state_dir=...)`
layers the user's optional `config.yaml` over the bundled defaults
(`merge_config`: mappings merge key by key, lists are replaced), so a user
file holding one key keeps every other default current as releases change
them. A commented template is written on first start. A source checkout is
unchanged: its `config.yaml` is the whole config and state sits beside it.

**Version.** `sniper.__version__` is the single source (pyproject reads it
dynamically). A release is a `vX.Y.Z` tag; the workflow refuses to build if
the tag disagrees with `__version__`, because an exe that under-reports its
version would update itself in a loop.

**Self-update (`sniper.updater`).** An asyncio task, off the hot path,
20 s after start and then every `updates.check_interval_hours` (0.25,
i.e. 15 min; at least 0.1):
`GET /repos/{repo}/releases/latest` with `If-None-Match` (a 304 does not
count against GitHub's 60/hour unauthenticated limit). `Retry-After` and
an exhausted `X-RateLimit-Remaining` + `X-RateLimit-Reset` are honoured;
403/429/5xx and transport errors back off exponentially (5 min doubling,
6 h cap). The User-Agent is `valdo-sniper-updater/<version>`, with no
personal details. Drafts and prereleases are ignored.

When the release is newer and the app is frozen with `auto_download` on,
the `ValdoSniper.exe` asset is streamed to `ValdoSniper.exe.part`, checked
against the asset's `size` and the `sha256:` `digest` GitHub publishes,
and only then renamed to `.new`, with `.new.json` (version, size) written
last. A crash mid-way therefore never leaves anything that counts as
staged. `UpdateStatus` events drive the overlay's update pill: available /
downloading / ready / failed / installed. Every state but installed also
shows a bar at the very top of the window (`overlay._update_banner`; green,
amber for failed), above the TRAVEL FAILED and RELOAD bars
(`_pack_top_bar` keeps that order whichever appears first). Clicking it does
what the pill does; its ✕ hides it until the state or version changes.

**Install.** Never automatic mid-session. Clicking the pill when an update
is `ready` closes the overlay cleanly (hotkey unhooked, loop stopped, logs
flushed), then `apply_staged` renames the running exe to `.old` (Windows
allows renaming a running exe, not deleting it), renames `.new` into place
and starts it with `--wait-pid <old pid>` and `--updated-from <old
version>`. The new process waits for the old one to exit before binding
the websocket port, deletes `.old`, and shows "updated to vX" briefly. The
relaunch sets `PYINSTALLER_RESET_ENVIRONMENT=1` and strips `_PYI*`
variables, or the child would reuse the parent's unpacked (old) bundle. A
staged update not installed by click installs at the next launch, before
anything binds. A staged build that is not newer than the running one
(e.g. the user installed a newer exe by hand) is discarded, never
installed. A source checkout only announces (`available`): git or a ZIP
owns those files.

None of this touches the click path or the hotkey: one press is still one
travel.

## Known risks / open questions

- Mixed content: pathofexile.com is HTTPS; Chrome permits `ws://127.0.0.1`
  from secure pages, Firefox may not. Target Chrome first; if Firefox
  support is needed, route through `GM_xmlhttpRequest` or wss with a local
  self-signed cert.
- Trade site DOM is unversioned and can change; selectors live in one
  constants block at the top of the userscript, discovered from a real
  snapshot in Milestone 1.
- The site caps concurrent live searches per account; the tool assumes the
  user manages which searches are open.
- Listing rows may lack a stable ID; if so, hash (seller, item, price,
  position) and accept rare collisions.
- Multiple listings pushed quickly: addressed — the AlertStore ranks by
  divine profit and the hotkey targets the best non-expired alert (see
  "Hotkey and focus path"), so a burst can no longer bury a better listing.