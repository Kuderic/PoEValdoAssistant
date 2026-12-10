# Valdo Map Sniper

Watches your live searches on the official PoE trade site for Valdo's Puzzle
Box foil maps, works out what each one is actually **worth to you** — profit
against the reward's real market price, divided by how nasty the map is to
run — alerts with sound and an always-on-top overlay, and travels to the
seller's hideout on a single hotkey press. PoE 3.27+ asynchronous trading:
no whispers, you complete the purchase manually at Faustus.

<img src="docs/overlay-alert.png" alt="Valdo Sniper overlay: an Emperor's Mastery map alerting at +48 divine EV and score +45.5, with its difficulty-scored mods, a deadly-pairing warning, two runner-up alerts, and the live feed of recent listings" width="420">

**Trade etiquette / ToS stance:** by default, one user input = one server
action. The Travel click fires only in direct response to your hotkey press
or overlay click — never on detection, never queued, never retried. Listings
come from the browser's live-search push, never from polling the trade API.
The one deliberate exception is the **opt-in** [`auto_travel`](#automatic-travel-and-purchase-opt-in)
section, which is off by default.

---

## The value model — read this first

Everything the app does comes down to one number.

```
EV     =  (1 − fail chance) × market price  −  asking price  −  running cost
SCORE  =  EV  ÷  difficulty  ×  100
```

**EV** (expected value) is what the map leaves you on average: the reward's
market price, minus what you pay, minus the running cost — a flat charge for
the time and losses that running *any* map incurs (see below). Mods that can
make the map fail scale the market price down by the chance it succeeds
([Failure risks](#failure-risks)), so EV is an average over many buys, not a
guaranteed profit.

**SCORE** is that EV per unit of difficulty. Since EV is already
time-adjusted and difficulty measures how nasty the map is to run, score is
what the map pays you **per unit of pain**. An alert fires when it clears
your threshold and the EV is worth the trip:

```
alert  ⟺  SCORE  ≥  thresholds.min_yield   (5 by default)
       and EV     ≥  thresholds.min_net     (10 divines by default)
```

The EV floor is there because an easy map can reach a high score on a
profit too small to travel for. Set it to 0 to let score alone decide.

Why a rate rather than raw surplus: a clean 25-difficulty map at +20 div and
a Feared + VOID nightmare at +50 div are not the same trade. The second pays
more and is worth less. Score says so, and it is what the hotkey ranks on
when several maps are alerting at once.

The threshold is in those same units, so it reads directly: **"a
100-difficulty map must be expected to make this much."** A 200-difficulty
map needs twice as much; a 50-difficulty map half.

(Earlier versions called these NET and YIELD. The config keys keep their
old names — `min_net`, `min_yield`, `jackpot_min_net`, … — so existing
settings keep working.)

### Difficulty

Each mod on the map contributes, via `mod_scoring` in `config.yaml`:

- **Base rules** set a floor — `The Feared: min_base 100` means any map with
  The Feared starts at 100 difficulty. The **highest** base wins; they don't
  add up.
- **Multipliers** scale the result — `100% Delirious: ×2.0`. These all
  multiply together.
- **Pairings** multiply on top again, for combinations that are worse than
  the sum of their parts (below).

So `difficulty = max(base_default, highest min_base) × every multiplier ×
every pairing`.

### The running cost

`thresholds.running_cost` (default **1** divine) is what running a map costs
you — the time it takes plus what you lose reselling — and it comes off every
listing before anything else looks at it. Running any map costs you something, so
an easy map with a 0.5 div margin is not actually worth doing. It is
subtracted at the source: the EV on screen, the score, the alert cutoff and
the hotkey's ranking all already account for it.

### Deadly pairings

Some mod combinations aren't "harder" — they're unrunnable. `mod_pairings`
catches these, multiplies the difficulty hard, and shows a red banner with a
note saying what actually goes wrong:

| Pairing | × | Why |
|---|---|---|
| No damage + fatal timer | 10 | Impossible unless DPS-check build |
| Delirium + fatal timer | 10 | Impossible unless DPS-check build |
| Blight + melee-range only | 2 | Bricks the CC tower strategy |
| Blight + no travel skills | 2 | Walking between the lanes, monsters leak through |
| Melee-range only + no travel skills | 1.5 | Every monster must be walked up to before it can be hit |
| The Feared + void | 2 | Desolation can always kill the player no matter how tanky they are |
| Increasingly lethal + void | 2 | Damage keeps ramping where dying deletes the character |
| Instability + void | 2 | Unstable players detonate where dying deletes the character |
| Legion + melee-range only | 2 | Makes the Legion much harder to complete in the time limit |
| Legion + no travel skills | 2 | Makes the Legion much harder to complete in the time limit |
| Legion + less damage | 2 | Makes the Legion much harder to complete in the time limit |
| 10% less damage + delirium | 2 | Takes too long to clear unless dps build |
| Delirium + Union of Souls | 2 | Packs take too long to clear unless dps build |
| 10% less damage + Union of Souls | 2 | Packs take too long to clear unless dps build |
| Sirus storms + no travel skills | 1.5 | Slowed with no travel skills, so the storms are hard to escape |
| Ultimatum + no block | 4 | Ultimatum waves hit hard when you cannot block |

These stack multiplicatively, so a map with two 10× pairings lands in the
hundreds of thousands of difficulty and will simply never alert — which is
the point. Multipliers are editable in the ⚙ panel; the match patterns live
in `config.yaml`.

### Failure risks

Some mods don't make a map harder, they make it **fail**, and a failed map
loses everything you paid for it. `mod_risks` gives each one a chance of
failing, which is what makes EV an *expected* value:

```
EV  =  (1 − fail chance) × market price  −  asking price  −  running cost
```

| Risk | Fail chance | Why |
|---|---|---|
| Ultimatum | 10% | Can brick the map even without penalties |
| Ultimatum + less damage or delirium | 25% (replaces the 10%) | Protect the Altar, if it rolls, is likely to fail |
| Ultimatum + fatal timer | 80% (replaces both above) | The fatal timer runs out during the Ultimatum waves |
| Breach | 10% | A Breach can fail to stabilise |
| Breach + less damage or delirium | 100% (replaces the 10%) | Breaches can't be stabilised: unclearable |
| Blight | 10% | Monsters can leak through the towers |
| Blight + rares with extra modifiers | 50% (replaces the 10%) | Buffed rares leak through the towers |
| Blight + no travel skills | 25% (replaces the 10%) | Walking between the lanes, monsters leak through |
| Legion | 10% | The Legion encounter can fail |
| Legion + melee-range only | 25% (replaces the 10%) | Packs fought point-blank often outlast the encounter |
| Legion + no travel skills | 25% (replaces the 10%) | Walking between the packs, the encounter often times out |
| Ruinous Ghosts | 10% | Reaching seven Ruin loses the reward |
| 1 portal | 5% | A disconnect ends the map |
| 1 portal + The Feared | 15% (replaces the 5%) | A death or disconnect at The Feared ends the map |

Every league mechanic (Blight, Legion, Breach, Ultimatum) carries at least a
10% chance of failing, however easy the rest of the map is.

A 200d reward listed at 100d with Ultimatum and less damage on it has an EV of
0.75 × 200 − 100 = **+50d**, not +100d. Several risks on one map combine as
independent chances (25% and 10% together is 32.5%, not 35%). A 100% risk can never come out
positive, so an unclearable Breach never alerts at any price.

Because score, the alert cutoff, jackpots and the hotkey's ranking are all
built on EV, they all account for the risk. On the overlay the EV's own
caption says so (**EV · 48% FAIL**, amber), each risk gets an amber row with
its chance, and a line says what it cost (*"EV counts a 48%
chance of failing (−95d of the reward's value)"*). Feed and runner-up rows carry a `⚠30%` marker.

**Adjust the chances in the ⚙ panel** under *Map scoring → Failure risks* (in percent,
applied live and saved); 0 switches a risk off. To add a new one, copy an
entry in `mod_risks` in `config.yaml`. An `unless:` pattern makes a general
risk step aside for a more specific one, which is how plain Ultimatum (10%),
Ultimatum with less damage or delirium (25%) and Ultimatum with a fatal timer
(80%) avoid stacking.

**The ⚙ panel is in five tabs**: *Alerts* (one table of alert and
jackpot bars, which tiers alert, sounds), *Travel* (hotkeys, auto travel &
buy, the shop marker), *Map scoring* (running cost, failure risks, deadly
pairings, difficulty rules), *Searches* (live-search presets, fast Chrome,
reward price pins) and *General* (always on top, the alert pop-up, files).
Every change applies and saves as you type. The **search box** at the top
looks through all five tabs at once: type part of a mod or setting
name (`ghost`, `jackpot`) to see just those rows, or a section name (`risk`,
`pairing`) to see all of it; each result says which tab it lives on. Esc
clears it. Difficulty rules are listed alphabetically.

---

## Setup

You need Windows, Chrome and Path of Exile. About five minutes:

For a ready-made Windows installer or portable zip from this fork, see
[SETUP.md](SETUP.md) and the
[latest Windows build](https://github.com/Kuderic/PoEValdoAssistant/releases/tag/build-latest).

1. **Download `ValdoSniper.exe`** from the
   [latest release](https://github.com/Kuderic/PoEValdoAssistant/releases/latest).
   Nothing else to install: no Python, no setup.
2. **Put it anywhere you can write to**, `Downloads` included (just not
   `Program Files`: it updates itself in place). Your settings, price cache
   and logs go to `%LOCALAPPDATA%\ValdoSniper`, not next to the exe; ⚙
   Settings → **General** → **Open** shows that folder.
3. **Double-click it.** Windows may say *"Windows protected your PC"* the
   first time: click **More info → Run anyway** (or right-click the exe →
   **Properties** → tick **Unblock** first). If Defender quarantines it, see
   Troubleshooting. The overlay opens with a setup guide:

   <img src="docs/overlay-setup.png" alt="First launch: the overlay says no live searches are connected and lists two clickable steps - install the browser script, open the High profit live searches (6 tabs) - with a link to build your own search instead" width="420">

4. **Install [Tampermonkey](https://www.tampermonkey.net/)** from the Chrome
   Web Store.
5. **Enable user scripts for Tampermonkey (required).** Chrome blocks every
   userscript until you allow it, and Tampermonkey stays installed but
   silently runs nothing:
   1. Open `chrome://extensions` in the address bar.
   2. Find **Tampermonkey** and click **Details**.
   3. Turn on **Allow User Scripts**.

   On older Chrome, before version 138, there is no such toggle. Turn on
   **Developer mode** (top-right of `chrome://extensions`) instead.
   To check it worked, open the Tampermonkey dashboard. It shows no warning
   about user scripts being disabled. Reload any trade tabs that were already
   open.
6. **Click "Install the browser script"** in the overlay and press
   **Install** on the Tampermonkey page that opens. (The app serves it
   itself, at `http://127.0.0.1:8765/valdo-sniper.user.js`.)
7. **Click "Open the High profit live searches"** in the overlay. It opens
   six live searches in Chrome, one tab per reward: Headhunter, Mageblood,
   Nimis, Progenesis, Sublime Vision and Wine of the Prophet. Each tab
   connects on its own, and the status strip turns green:
   `6 tabs · PoE running · Prices`. If it stays at `0 tabs`, step 5 is the
   usual cause. Log in to the trade site first if Chrome isn't already: the
   live search and the travel button both need it.

   You can instead build your own searches. Click *or build your own search
   on the trade site*, set up a foil Valdo map search, press **Search**, then
   **Activate Live Search**. To reopen the preset later (it skips searches
   that are already open), use ⚙ Settings → **Searches** → **Open 6
   tabs**.

Run PoE in **windowed fullscreen**, not exclusive fullscreen, or the overlay
can't stay on top. Sound works either way.

### Updates

**The exe updates itself.** Every hour it asks GitHub whether a newer
release is out. If one is, a green bar at the top of the overlay says so,
and it downloads it in the background and checks it against the checksum
GitHub publishes. Then the bar (and a pill in the status strip) says
**UPDATE v1.2.0 READY**. Click it to restart into the new
version (a few seconds; open trade tabs reconnect by themselves), or ignore
it and the update installs the next time you start Valdo Sniper. It never
restarts by itself, so it can't interrupt a snipe. After the restart the
strip says **✓ updated to v1.2.0** for a couple of minutes; click it to see
what changed.

Updates keep your settings: everything you change in the ⚙ panel is saved
to `scoring_overrides.yaml` in `%LOCALAPPDATA%\ValdoSniper`, and your
`config.yaml`, price cache, logs and `.env` live there too. (Versions before
1.3.4 kept them next to the exe; the first start of a newer one moves them
over by itself.) New default rules (pairings, risks, mod scores) come
with each update.

Tampermonkey picks up the new browser script by itself. If a tab is still on
an old one, the tabs light turns red with *update script*, and clicking it
reinstalls. Hard-reload open trade tabs afterwards, since a tab keeps
running the script it loaded with.

To switch it off, put this in your `config.yaml` (⚙ → **General** → **Open**):

```yaml
updates:
  auto_download: false   # only announce new versions
  # enabled: false       # don't even check
```

### Your own config.yaml

On first start the exe writes a `config.yaml`, all comments, to
`%LOCALAPPDATA%\ValdoSniper` (⚙ Settings → **General** → **Open**).
Anything you put there overrides the built-in defaults **key by key**, so it
only needs what you change; the rest keeps tracking the defaults as they
update. The full list of settings is the
[`config.yaml` in this repo](config.yaml). A list (like `mod_pairings`)
replaces the default list completely rather than adding to it.

### Running from source instead

For development, or if you'd rather not run an exe:

1. Install **Python 3.12 or newer** from
   [python.org](https://www.python.org/downloads/) (tick *"Add python.exe to
   PATH"*), or `winget install -e --id Python.Python.3.12`.
2. Get this folder: *Code → Download ZIP*, or
   `git clone https://github.com/Kuderic/PoEValdoAssistant.git`.
3. Double-click **`start.bat`**. The first run sets up a private Python
   environment (about 20 seconds); after that it starts instantly.

Here `config.yaml` in the folder is the whole config. A source checkout
can't replace itself, so a green bar at the top of the overlay only says a
new version is out:
update with `git pull` (or download the ZIP again) and restart `start.bat`.

`start.bat` passes arguments through: `start.bat --headless` runs without
the overlay, `start.bat --config other.yaml` uses another config. If you
manage Python yourself, `pip install -e .` and `python -m sniper` work too.
Developer extras: `pip install -e .[dev]` (pytest, ruff, PyInstaller).

### Releasing a new version (maintainer)

1. Bump `__version__` in `sniper/__init__.py`, commit and push.
2. `git tag v1.2.0 && git push origin v1.2.0`.

The **Release** GitHub Action runs the tests, builds `ValdoSniper.exe`
(refusing if the tag and `__version__` disagree), proves the exe works with
`--self-check`, and publishes it as a release. Every installed copy picks it
up within the hour: a green bar at the top of its overlay announces it. To build locally: `python tools/build_exe.py`, which
writes `dist/ValdoSniper.exe`.

#### Code signing (maintainer)

An unsigned exe gets SmartScreen's *"Windows protected your PC"* on every
new release and is a regular Defender false positive (`Bearfoos!ml`). The
Release action signs the exe with **Azure Artifact Signing** (formerly
Trusted Signing) once it is configured; until then it publishes unsigned
with a warning. Once configured, a release whose signing fails is not
published. One-time setup (individual validation needs a US or Canadian
government ID; about $10/month for the Basic plan):

1. **Azure:** in a pay-as-you-go subscription, *Subscriptions → Resource
   providers*, register **Microsoft.CodeSigning**.
2. **Create an Artifact Signing account** (Basic). Its region sets the
   endpoint, e.g. East US = `https://eus.codesigning.azure.net/`.
3. On the account's **Access control (IAM)**, give yourself **Artifact
   Signing Identity Verifier**.
4. **Identity validations → New → Public → Individual.** Your legal name
   becomes the publisher shown on the exe. Takes hours to a few days.
5. **Certificate profiles → Create → Public Trust**, using that validation.
6. **Microsoft Entra ID → App registrations → New** (e.g.
   `valdo-sniper-release`). Under *Certificates & secrets → Federated
   credentials → Add*: scenario *GitHub Actions*, this repo, entity type
   **Environment**, name **`release`**.
7. On the signing account's **IAM**, give that app **Artifact Signing
   Certificate Profile Signer**.
8. **GitHub → Settings → Secrets and variables → Actions**, at repository
   level:
   - secrets `AZURE_CLIENT_ID` (the app's client ID), `AZURE_TENANT_ID`,
     `AZURE_SUBSCRIPTION_ID`;
   - variables `ARTIFACT_SIGNING_ENDPOINT`, `ARTIFACT_SIGNING_ACCOUNT`,
     `ARTIFACT_SIGNING_PROFILE`.

The next tag is signed. The action checks the signature and its timestamp,
and re-runs `--self-check` on the signed exe before publishing. SmartScreen
reputation still builds with downloads, so the warning can linger briefly
after the first signed release.

---

## Reading an alert

See the screenshot at the top: the reward name, the latency badge and the
**TELEPORT** button (with your hotkey on it), what the reward is worth, then
the four numbers, then warnings, then the map's mods.

**Hover anything to see what it means.** Every part of the overlay has an
explanation that pops up instantly: the status pills, the latency badge,
each of the four numbers, the price markers, ☠ and ⚠ rows, the jackpot
banner, the countdown bar and the history's column headers. The four numbers
also work their sum through for the listing on screen, e.g. EV shows
`101 worth − 52 price − 1 running = +48.0d` and DIFFICULTY shows
`base 80 × 1.3 × 1.4 = 146`.

| Element | What it tells you |
|---|---|
| **Map: Strand · Reward worth …** | The map's layout (its Map Area), then what the map's reward unique sells for and when that price was last checked on the trade site (`price checked 4m ago`). A price from anywhere else says so (last session / poe.ninja estimate / your price). EV is worked out from it |
| **Stash spot** | Where the item sits in the seller's tab: a mini grid with its cell marked, the rough area (`bottom right`), the tab name and the exact `col, row`. Read it while the hideout loads and the click at Faustus is already aimed. Shown for listings caught from the network (almost all of them). The trade site doesn't give the tab size, so a 12×12 tab is assumed unless the position only fits a quad tab |
| **PRICE** | What you pay, and in which currency. Turns red on a currency mismatch (the classic "20 exalted, not 20 divine" bait) — a full-width banner also appears. Chaos and alchemy prices are never flagged |
| **EV** | Expected value: reward value (scaled by the chance the map succeeds) − asking price − the running cost, in divine (`+48 div`). What the map leaves you on average |
| **SCORE** | The decision number, in the tinted cell: EV ÷ difficulty × 100, i.e. profit per unit of pain. It decides alerts and the hotkey's pick, so an easy map with modest profit can beat a brutal one. Green means it clears your threshold |
| **DIFFICULTY** | How hard the mods make the map; 100 is a typical map. The toughest encounter's base (or the clean-map default) × every dangerous mod and pairing. Plain ≤100, amber >100, red >300 |
| **latency badge** | The delay between the seller listing the map (the trade site's own index time) and your Chrome tab receiving it from the live search: the head start every other sniper had. Not your reaction time. Green under 2s, red past 5s. A busy tab creeps up over hours; when one does, an amber bar under the status strip says `⟳ RELOAD Mageblood (+2.7s lag)` (or whichever tab) |
| **☠ rows** | Deadly pairings, with the reason |
| **Mod list** | Each mod with its contribution (`base 120`, `×2.5`), marked red/amber by severity, modifiers right-aligned. Biggest multiplier at the top, down to the mods that add nothing; the history's hover lists them the same way |

**Use latency to decide whether to bother.** From this app's own logs:
travels clicked within ~2s of detection still lost the item 26% of the time;
4–10s lost 52%. A red latency means someone almost certainly has it already.

Other markers you may see: `ESTIMATED PRICE` (priced from poe.ninja's
median, which is inaccurate for foil Valdos), `CACHED PRICE` (last
session's trade price, refresh pending), `YOUR PRICE` (a price you pinned in
the ⚙ panel). The first two disappear once a fresh trade average lands.

**The sounds are short on purpose.** Every alert sound is built in and
at full volume within a few milliseconds, so nothing is still playing when
you react: press on the sound, don't wait for it to end. Pick the style in
**⚙ Settings → Alerts → Sounds** (clicking one plays it):
**Short** blips, a **Soft jingle** (gentle chimes, the default), or
**Windows** for the longer Windows sounds (Exclamation 1.4 s, tada 1.6 s,
alarms ~4 s). Every alert plays once. Jackpots and super jackpots play
their own fanfare, and the style changes those too: in **Short** a bright
rising run that rings out into a chord, in **Soft jingle** the same run
rung as chimes, in **Windows** the Windows alarms. Each fanfare is about a
second long, starts just as fast as the blips and can't be mistaken for an
ordinary alert. The two buttons under Alert sounds play them and say which
one you'll hear (**▶ Short fanfare**, **▶ Soft jingle fanfare**, **▶
Windows alarm**, or **▶ your .wav**). Each is as loud as the Windows sound it
replaced, so the volume slider means what it did. A `.wav` of your own in
`alerts.sound` / `generic_sound` / `jackpot_sound` / `super_jackpot_sound`
always wins.

**Acting on it:** press the hotkey (default `` ` ``) to travel to the best
alert by score, click the **TELEPORT** button, or click any row — including
a grayed-out one in the history — to travel to that specific listing. All
require PoE to be running; the hotkey is deliberately inert otherwise. After
traveling, the map's mods stay pinned for ~10s so you can read them during
the loading screen, then you buy manually at Faustus. The hotkey works even
while you hold Shift, Ctrl or another key, and holding it down counts as one
press.

**Travel didn't go off?** For example, you pressed it inside a map. While the
listing is still on the card, the button reads **TELEPORT AGAIN**: click it,
or press the hotkey again. The trade tab refreshes that listing (the site
disables a Travel button once used) and travels once more. A press within
2 s of the travel counts as a double-tap and is ignored. If a new alert has
arrived in the meantime, the hotkey takes that one instead, and the keycap
disappears from TELEPORT AGAIN to show it.

Want a second teleport key (say one on a mouse button bound to a key)? Set
**Second hotkey** in ⚙ Settings → Travel. It does exactly what the hotkey
does: one press, one travel. It can't share the hotkey's key or the
pop-up's close key. Leave it empty for none.

**Mouse buttons** work for the hotkey, the second hotkey and the pop-up's
close key: type `mouse3` (middle), `mouse4` or `mouse5` (the side
buttons), alone or with modifiers (`ctrl+mouse4`). Left and right click are
refused, since every click would travel. The button still reaches the game, so
pick one PoE doesn't use for anything else. Buttons are read every 10 ms
rather than hooked, which keeps the cursor smooth in game.

**Keep it minimized if you like (alert pop-up):** with the window
minimized, on either monitor, an alert brings it back showing **only the
alert card** (the status strip and the card, nothing below), **80%
opaque**, without taking the keyboard from the game. Press the **teleport
hotkey** and the whole window opens, solid, as the travel goes out (a
TELEPORT click or a click anywhere on the pop-up opens it too). Rather not
travel? Press **Esc** and it minimizes again; it comes back full size the
next time you open it yourself. Esc still reaches the game as usual, and it
only means anything to the overlay while a pop-up is showing. Turn it off,
change the opacity or pick another close key in **⚙ Settings → General →
Alert pop-up**.

**Travel again:** if a teleport didn't take, click the same listing again
(the pinned card or its history row) after a couple of seconds. The trade
tab refreshes that listing — the site locks a used Travel button until then
— and clicks Travel once. Each click is one travel; nothing repeats on its
own.

### Automatic travel and purchase (opt-in)

`auto_travel` lets the app act **without a hotkey press**: a matching alert
is travelled to by itself and, optionally, the item is bought at Faustus.
It is **off by default** and is the one deliberate exception to the app's
one-input-one-action rule — enable it only if you understand the trade-off.

```yaml
auto_travel:
  enabled: true
  tiers: [jackpot, super, mega]   # category rule
  min_ev: 40                      # or EV rule, in divines (0 = off)
  cooldown_s: 8
  buy: true                       # click the item's cell at Faustus
  buy_delay_s: 3
```

- **Two rules, either one triggers**: the alert's tier is in `tiers`, or its
  EV is at least `min_ev`. Both are editable in **⚙ Settings → Travel →
  Auto travel & buy**. `normal`, `jackpot`, `super` and `mega` are the tier
  names. **Nothing travels while the master `enabled` switch is off** — the
  card shows `ON`/`OFF` next to it. Ticking a tier or turning Buy on also
  turns the master on. The same switch is the **AUTO ON / AUTO OFF** button
  at the top right of the main window (red while on): click it to switch
  auto travel without opening the settings.
- **One at a time, with a brake.** `cooldown_s` allows at most one automatic
  travel per interval. A better alert (higher tier, then higher score)
  arriving during the short `delay_s` replaces the one still queued.
- **Turns itself off when you are away.** After `max_unattended` (2 by
  default) automatic travels with no keyboard or mouse input from you in
  between, auto travel switches off: the button goes to **AUTO OFF**, the
  status line says why, and the change is saved. The last travel's purchase
  still finishes and returns you home, so you are not left in a stranger's
  hideout. Any key press, click or mouse move resets the count. The app's
  own input (focusing the game, the Ctrl+clicks, typing `/hideout`) does
  not. Click **AUTO OFF** to switch it back on. `0` turns the brake off.
- **Buying** waits for PoE's client log to report the seller's hideout, waits
  `buy_delay_s` for the loading screen, then **spams Ctrl+left-click** on the
  item's cell every `buy_click_interval_s` (0.5s by default). It keeps
  clicking for `return_after_s` (8s by default) counted from the first click,
  then opens chat and types **`/hideout`** to return. Set `return_after_s: 0`
  for one click and no return. It uses the calibrated Shop marker grid
  (⚙ → General → Shop marker), so calibrate it first, and run PoE in
  windowed/borderless mode. `buy_delay_s` below 1.5 is treated as 1.5, because
  the area-load line arrives about a second before the zone is usable. There
  is no retry and no second confirmation dialog. Because the click repeats,
  keep the grid calibrated and the return time short: if the shop grid moves
  under the cursor, a later click can land on a different item.
- **Non-Valdo live searches** have no EV and no tier, so they only auto-travel
  when `include_generic: true` (every hit).
- **Saving:** the panel writes these values to `scoring_overrides.yaml`; they
  survive restarts and win over `config.yaml`.
- **Every action is logged**: `auto_travel_scheduled`, `auto_travel`,
  `auto_buy_armed`, `auto_buy_scheduled`, `auto_buy` (with `ok` and the click
  coordinates), `auto_travel_braked` and `auto_unattended_reset`, plus the
  `auto_*_skipped` reasons.

Only the auto-travel path can click or type without you. The hotkey, the
overlay clicks and every other rule are unchanged.

**Shop marker:** once a travel lands, the item's cell is outlined over the
game as the seller's hideout loads, so you can click it the moment the shop
opens. The box is coloured by the alert's tier, as in the app: green for a
normal alert, magenta for a jackpot, gold for a super jackpot, cyan for a
super mega jackpot. Beside the box is its card: a header in the tier
colour naming the tier (★ JACKPOT, ★★ SUPER JACKPOT, ★★★ SUPER MEGA
JACKPOT; none for a normal alert), then the reward and price, then EV,
Score and difficulty (`Nimis   80d` / `EV +28d · Score +52 · Diff 55`).
**The same seller's other alerts are marked too**, each box numbered
(1 = the one you traveled to), since two of one tier share a colour. Cards
never overlap each other or cover a marked box: each sits right by its box
with a small pointer when there is room, and in the margin beside the shop
with a line ending in a dot on its box when the boxes are packed together. While
two or more boxes are drawn, the app labels the same listings to match: the
alert card's stash line reads **Box N** in that box's colour, the runner-up
bands carry a coloured number, and each recent listing gets a coloured
**BOX N** badge in its AGE column (mid row, so a narrow window never cuts it off).
Marked:
any of theirs that alerted in the last 3 minutes, plus any that alert while
you're on the way or in the hideout, which are added to the marker as they
arrive. It goes away when you leave the hideout or after 60s (an item added
late stays up at least 20s). It
only draws: clicks pass straight through to the game and it never takes the
keyboard. It needs **windowed** or **borderless fullscreen** PoE (exclusive
fullscreen hides every overlay). The timing comes from PoE's own log
(`logs/LatestClient.txt` in the game folder, found automatically); without
it the marker goes up as soon as the travel lands.

**Mods panel:** with the marker, the map you traveled to gets its alert card
over the game, right of the Merchant window (in the gap before the
inventory), from the loading screen on: tier, reward, price and currency
(a currency mismatch is flagged in red), EV with the fail chance it
counts, Score, difficulty, the warnings, deadly pairings and failure risks,
then every mod with its scoring note. It's the app's alert card without
the history, scaled to the game, so you can read the mods while the hideout
loads. **Clicking the item's box in the shop (the purchase) takes the panel
and every box down.** A click anywhere else leaves them up. Like the
marker it only draws: clicks go through to the game and it never takes
focus. Turn it off in **⚙ Settings → Travel → Shop marker → Show the
map's mods beside the shop**. On a narrower screen (16:10) it keeps a
readable width and reaches over the inventory, and a map with many long
mods gets a smaller font so the panel still fits.

The grid position was measured at 2560×1440 and scales to other
resolutions. If the box is off on yours: open any Merchant window in game,
then **⚙ Settings → Travel → Shop marker → Calibrate…** and click the
item grid's top-left and bottom-right corners (Enter saves). **Show grid**
draws the grid over the game to check it, and the four numbers there can be
typed in by hand.

---

## Sniping things that aren't Valdo maps

Open a live search for **anything** — a rare with the stats you want, a
unique under a price — and the app alerts on it the moment it lists, with
the same hotkey travel.

Nothing to configure. A tab whose search has no Valdo map-reward filter is
detected automatically and switched to an always-alert lane: no reference
price, no difficulty score, no threshold. Your search already says what you
want and what you will pay, so the app's only job is to put it on screen
fast and let you travel.

```
⚡ LIVE SEARCH
Vermillion Ring                            ⚡ TELEPORT  [ ` ]   latency 1.4s
PRICE DIVINE
12
Doom Coil  ·  Serpent#1234
+45 to maximum Life
+38% to Fire Resistance
```

EV, Score and difficulty are blank because they have no meaning here —
there is no market average to profit against, and the mod scoring reads
*map* modifiers, so a ring's stats would invent a difficulty out of nothing.
These rows show `[search]` in the history list.

Two things worth knowing:

- **These never touch the pricing budget.** A generic tab registers no
  reward, so it costs zero trade-API requests — open as many as you like
  without pushing pricing closer to a rate-limit lockout. (Your browser's
  own fetches still count; see Maintenance.)
- **A non-Valdo hit takes the top of the overlay** above every ordinary
  Valdo alert, so the hotkey travels to it. Only a jackpot or super jackpot
  outranks it. Several of them rank newest first. Valdo alerts still rank
  among themselves by score below it, so a session with no generic tabs
  open behaves exactly as before.

**These get their own sound.** A non-Valdo hit plays two rising notes
instead of the usual single blip, so you can tell one apart from routine
Valdo traffic without looking at the screen. The one exception is a
jackpot alarm still playing: a hit arriving during it stays quiet rather
than cut it off, and waits just below the jackpot. Point
`alerts.generic_sound` at
any `.wav` to change it; `alerts.volume` scales both. Keep any replacement
short — alerts expire in seconds and the next one cancels this one, so a
5-second alarm would still be playing after you'd already travelled.

If a search is too broad it will alert constantly; tighten the filters on
the trade site rather than in the app.

### Alert tiers you don't want

**⚙ Settings → Alerts → Alert tiers** has a switch per tier: **Normal**,
**Jackpot**, **Super** and **Super mega**. Switch one off and its listings
stop alerting: no alert card, sound, pop-up or hotkey target. They still
show in Recent listings, greyed out with `[off]`, and clicking one still
travels. Live searches outside Valdo aren't a tier and always alert.
(`alerts.muted_tiers` in config.yaml.)

### Jackpots

A Valdo listing that is **both** big money and cheap to run (EV ≥ 25d
**and** score ≥ 8 by default) is a jackpot:

<img src="docs/overlay-jackpot.png" alt="A jackpot alert: Nimis at 80 divine, +80 EV, score +144, difficulty 55, with a magenta JACKPOT banner and a magenta frame around the alert card" width="420">

- a magenta **★ JACKPOT** banner and frame, with the name, EV and score
  in magenta and a magenta TELEPORT button;
- it takes the hotkey's top slot over anything else, non-Valdo hits included;
- it stays magenta with `★ JACKPOT` in the live feed, so one you missed is
  obvious later.

It also **plays a fanfare once** (a rising run into a ringing chord, about
a second, at the volume slider) instead of the usual alert sound. An ordinary alert
arriving while it plays stays quiet rather than cut it off. If you travel
to the jackpot and it turns out to be sold already, the alarm stops. The
speaker icon mutes everything. The overlay is never pulled to the front. Set
`alerts.jackpot_alarm: false` to have jackpots play the ordinary alert sound
instead.

Tune the bars in the ⚙ panel's **Alerts** tab, in the *When to alert* table (applied live and saved), or
with `alerts.jackpot_min_net` / `jackpot_min_yield` in `config.yaml`. A
currency mismatch is never a jackpot. A listing priced in chaos or alchemy is
not a mismatch at all: it can only mean a cheaper map, so it gets no warning
and can be a jackpot or super jackpot like a divine one.

#### Super jackpots

The tier above: a jackpot that **also** clears higher bars (EV ≥ 40d **and**
score ≥ 9 by default) is a super jackpot:

<img src="docs/overlay-super-jackpot.png" alt="A super jackpot alert: Nimis at 80 divine, +80 EV, score +144, with a gold SUPER JACKPOT banner, gold frame and gold TELEPORT button; a magenta jackpot runner-up sits below it" width="420">

- a gold **★★ SUPER JACKPOT** banner, frame and TELEPORT button;
- its own, bigger fanfare (a two-octave run into a higher chord, just over
  a second), so you can tell the tiers apart by ear;
- it outranks a jackpot for the hotkey;
- `★★ SUPER` in gold in the live feed.

Tune the bars in the ⚙ panel's **Alerts** tab (the *Super jackpot* row) or with `alerts.super_jackpot_min_net` / `super_jackpot_min_yield`.

#### Super mega jackpots

The top tier: a super jackpot that **also** clears EV ≥ 60d **and** score
≥ 10 (by default) is a super mega jackpot:

- an electric cyan **★★★ SUPER MEGA JACKPOT** banner, frame and TELEPORT
  button;
- its own, biggest fanfare, about 4 dB louder than the other jackpots and
  twice as long (~2 seconds): a chord hit, three fast rising chord hits
  (ta-ta-TA) and a big high chord ringing out, in both Short and Soft jingle;
- it outranks everything for the hotkey, super jackpots included;
- `★★★ MEGA` in cyan in the live feed.

Tune the bars in the ⚙ panel's **Alerts** tab (the *Super mega jackpot*
row) or with `alerts.mega_jackpot_min_net` / `mega_jackpot_min_yield`.

## Tuning it to actually make money

The defaults are a starting point, not an answer. The app logs every listing
and every decision, so tune against your own data rather than guessing.

**Start loose, then tighten.** Set `min_yield` low (1–2), run a
session, then look at what you'd have bought:

```
grep '"event": "decision"' logs/sniper-*.jsonl
```

Every entry carries `net_div`, `difficulty`, `required_net_div` and the
matched `difficulty_mods`. If maps you would never run are alerting, their
difficulty is scored too low — raise those rules. If you're seeing nothing,
the threshold is too high or your mod rules are too harsh.

**Score difficulty for *your* build, not in the abstract.** This is where the
profit is. A map that's trivial for you and brutal for everyone else is
underpriced by the market and is exactly what you want to be buying. Drop the
multipliers on mods you don't care about and raise the ones that actually
stop you. The ⚙ panel edits every rule live and saves to
`scoring_overrides.yaml`, so you can tune mid-session without a restart.

**Add pairings as you learn them.** Any combination that wastes your time is
worth encoding once, with a note, so you never have to re-derive it at 2am
with a 16-second alert timer running.

**Raise the running cost if you're churning low-value maps.** At 1 divine you'll
still see thin margins on cheap rewards; at 3–5 you only see trades worth
stopping for.

**Per-reward thresholds** (`thresholds.per_map`) let you demand more from
contested rewards. Nimis and Svalinn in this app's logs sold out from under a
travel click 51% and 40% of the time respectively; Sublime Vision only 4%. If
a reward is a bloodbath, either demand a much better price or don't search
for it.

**Manual price overrides** (`prices`) always win over any fetched price — use
them when you know better than the market average, e.g. right after a patch.

### Config quick reference

| Key | Does |
|---|---|
| `thresholds.min_yield` | Minimum SCORE to alert (5), also in the ⚙ panel |
| `thresholds.min_net` | Minimum EV to alert, in divines (10), also in the ⚙ panel. 0 turns it off |
| `thresholds.running_cost` | Divine cost of running a map, off every listing |
| `thresholds.void_min_net` | Minimum EV for a map with the VOID mod to alert, in divines (0 = same bars as any map), also in the ⚙ panel |
| `thresholds.per_map` | Per-reward threshold overrides |
| `mod_scoring.base_default` | Difficulty of a clean, unmodded map |
| `mod_scoring.rules` | Per-mod `min_base` / `multiplier`, optional `warning` |
| `mod_pairings` | Deadly combinations: `multiplier` + `note` |
| `mod_risks` | Chance (0–1) a mod combination makes the map fail; it scales EV down by the chance of success. Chances also in the ⚙ panel |
| `mod_warnings` | `block` rules — logged, never alerted, at any price |
| `hotkey.combo` / `.consume` | Travel key (a key, a combo like `ctrl+f5`, or a mouse button: `mouse3`, `mouse4`, `mouse5`); `all` clears every alert per press, `top` keeps runners-up (a *failed* travel gives them back either way) |
| `hotkey.secondary` | Optional second teleport key, same job as `combo` (one press = one travel); `""` (default) = none. Must not share `combo`'s key. Also in ⚙ Settings → Travel |
| `hotkey.raise_overlay` | `true` (default): every press also brings the overlay to the front without taking focus from the game. If the overlay is minimized, only a press with a live alert restores it. `false` leaves it where it is. Also a toggle in ⚙ Settings |
| `window.always_on_top` | `true` (default): the overlay stays above every window, the game included. `false`: an ordinary window that goes behind whatever you click; an alert pop-up or the hotkey still brings it forward once, without taking focus. Also a toggle in ⚙ Settings → General |
| `popup.enabled` / `.opacity` / `.dismiss_key` | Alert pop-up while minimized (on) / its opacity (0.8, from 0.2) / the key that minimizes it again (`esc`; empty = none). All three also in ⚙ Settings → General |
| `shop_overlay.enabled` / `.seconds` | Outline the item in Faustus' shop after a travel (on) / for how long (60s). Toggle and calibration also in ⚙ Settings → Travel |
| `shop_overlay.panel` | `true` (default): with the marker, the map's alert card and mods right of the Merchant window until you click the item's box. Also a toggle in ⚙ Settings → Travel |
| `shop_overlay.grid` / `.client_log` | The Merchant grid measured at some resolution (default: 2560×1440) / PoE's log path when it isn't found automatically |
| `auto_travel.enabled` / `.tiers` / `.min_ev` | Opt-in automatic travel (off): category rule (normal/jackpot/super/mega) and/or EV bar in divines. Also in ⚙ Settings → Travel, and the **AUTO** button top right switches it on and off |
| `auto_travel.cooldown_s` / `.delay_s` | One automatic travel per cooldown (8s) / pause before its Travel click (0.5s) |
| `auto_travel.buy` / `.buy_delay_s` | Ctrl+left-click the item's cell at Faustus after the hideout loads (off) / how long to wait first (3s; below 1.5 is treated as 1.5) |
| `auto_travel.buy_click_interval_s` | How often the buy Ctrl+left-click repeats (0.5s; minimum 0.1) |
| `auto_travel.return_after_s` | Keep clicking this long after the first click, then type `/hideout` (8s; 0 = one click, no return) |
| `auto_travel.max_unattended` | Switch auto travel off after this many automatic travels with no keyboard or mouse input from you (2; 0 = never). Also in ⚙ Settings → Travel |
| `auto_travel.include_generic` | Let non-Valdo live-search hits auto-travel too (off) |
| `alerts.expiry_seconds` | How long an alert stays travel-able (16) |
| `alerts.volume` | 0.0–1.0, also in the ⚙ panel |
| `alerts.sound_style` | `short`: built-in 0.1–0.2 s blips. `jingle` (default): soft 0.35–0.4 s chimes. Jackpots get a ~1 s fanfare in each (bright / chimed / the Windows alarm). `windows`: the longer Windows sounds. Also in ⚙ Settings → Alerts. Your own `.wav` settings win either way |
| `alerts.jackpot_min_net` / `jackpot_min_yield` | Jackpot bars (25 / 8), also in the ⚙ panel |
| `alerts.jackpot_alarm` / `jackpot_sound` | Play an alarm on a jackpot (once; a super jackpot its own alarm, once) instead of the ordinary sound / its .wav |
| `alerts.super_jackpot_min_net` / `super_jackpot_min_yield` / `super_jackpot_sound` | Super jackpot bars (40 / 9), also in the ⚙ panel / its alarm .wav |
| `alerts.mega_jackpot_min_net` / `mega_jackpot_min_yield` / `mega_jackpot_sound` | Super mega jackpot bars (60 / 10), also in the ⚙ panel / its own .wav |
| `trade_pricing.cache_max_age_minutes` | How stale a restored price may be (720) |
| `updates.auto_download` / `enabled` | Download new releases in the background (on) / check for them at all (on) |
| `updates.repo` | GitHub repository releases are checked against (`Kuderic/PoEValdoAssistant`) |
| `browser.fast_chrome` | Open links/live searches in the dedicated anti-throttled Chrome profile (off; needs Tampermonkey + trade login there). Also in ⚙ Settings → Searches |

---

## How pricing works

Reward prices come from the **official trade API**: the cheapest unidentified
copies of each reward's unique, outlier-filtered and averaged. poe.ninja's
per-map medians proved inaccurate for foil Valdos and are only a fallback;
poe.ninja is still used for currency rates and to resolve `league: auto`.

- **Startup is not blind.** Last session's prices are restored from
  `price_cache.json`, so the first listing is judged immediately while a
  refresh runs behind it. Anything older than `cache_max_age_minutes` is
  discarded as too stale to trade on.
- **Without a cache**, listings for an unpriced reward are *held back* rather
  than judged against a bad price — the overlay shows `Calculating prices…`
  with a per-reward panel of what's done, in flight, and queued.
- **Rate limits are respected from the API's own headers**, so pacing adapts
  instead of guessing. If you get limited anyway, the header pill turns red
  (`RATE LIMITED 47s`) and unpriced rewards show as `Est. prices 5/8`.
- **Check a price before an alert arrives.** Whenever no alert is showing,
  the card lists every reward you're searching with its price, how long ago
  it was fetched and where it came from:

  <img src="docs/overlay-prices.png" alt="The idle card: a WATCHING table listing Emperor's Mastery 101d from last session 5h ago in amber, Headhunter with no listings in red, Mageblood 290d 3h ago overdue in amber, Nimis 160.5d 4m ago in green, and Progenesis being re-fetched" width="420">

  Green is a fresh trade price. Amber means check it first: overdue for a
  re-check, last session's price, a poe.ninja estimate, or one you pinned.
  Red means no buyable listings. While an alert is up, its card says what
  its own reward is worth and when that was checked. Hovering a row in the
  history also shows its reward's current price and age.
- Prices refresh every `refresh_minutes` (30 by default); a `↻` before a
  price marks the reward being recalculated, and the `↻` at the end of a row
  re-prices it now. Every
  active reward re-prices each cycle, so lowering this multiplies the request
  rate by however many live searches you have open — 10 minutes was enough to
  earn a 30-minute API backoff.

- **A price that's plainly wrong is fixable on the spot.** ⚙ Settings →
  **Searches** → **Reward prices** pins your own figure (in divine) for any active
  reward; blank means automatic. It beats every other source, applies to
  listings from then on, and shows the automatic price beside the field so
  you can see what you're overriding. Alerts priced from it are flagged
  `✋ YOUR PRICE`. Pins are session-only — they're gone on restart, on
  purpose. For a correction you want permanently, use `prices:` in
  `config.yaml`.

**Opening many tabs has a cost.** Every live search makes its own detail
fetches against the same rate-limit budget the app uses for pricing. If your
latency figures climb as you add tabs, that's the trade-off — close the
searches you aren't actually racing for. **⚙ Settings → Searches → Fast
Chrome** opens links and live searches in a dedicated Chrome profile with
anti-throttling flags, so hidden tabs fetch at full speed; that profile needs
Tampermonkey and the trade login once.

---

## Maintenance

- **Trade site DOM changed?** All selectors live in the `SELECTORS` block at
  the top of the userscript. Save the results page (Ctrl+S), extract the
  container into `tests/fixtures/results_snapshot.html`, run
  `python tools/build_harness.py`, then open `tests/harness/harness.html`
  (file://) — fix selectors until it's green.
- **Mod patterns**: every listing's full mod list is logged; tune
  `mod_scoring` match strings against real wording from `logs/*.jsonl`.
- **Capture health**: `python tools/capture_report.py` shows which capture
  path is winning (network vs DOM), the index-latency distribution, and the
  userscript's own counters explaining why. Run it if latency stops showing.
- **Latency**: `python tools/latency_report.py` prints p50/p90/p99 for the
  detection → UI hot path (target under 150 ms; typically ~16 ms).
- **Tests**: `pytest` · **Lint**: `ruff check . && ruff format .`
- **README screenshots**: `python tools/screenshots.py` renders the real
  overlay with sample data into `docs/overlay-*.png` (the window shows
  briefly while it captures).
- **Record/replay**: `python tools/record.py` captures real frames;
  `python tools/replay.py [file]` feeds them back through the pipeline.
  `python tools/echo_server.py` is a bare frame viewer for userscript work.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `cannot bind ws://127.0.0.1:8765` | Another sniper/echo server is running — close it |
| `could not register global hotkey` | Run the terminal elevated, or pick another combo |
| Overlay shows `0 tabs` | Tab not connected: check **Allow User Scripts** is on for Tampermonkey (`chrome://extensions` → Details), the script is enabled, and you pressed *Live search*. Look for `[valdo]` lines in the tab's DevTools console |
| `N tabs · M stale` | A tab stopped heartbeating (crashed/asleep) — reload it |
| `N tabs · update script` (red) | A tab runs an older browser script: click the pill to reinstall, then hard-reload the tab |
| Windows says *"Windows protected your PC"* | A new release has no download reputation yet. Click **More info → Run anyway**, or right-click the exe → **Properties** → **Unblock**. Updates the app installs itself don't ask |
| Defender quarantines `ValdoSniper.exe` (`Trojan:Win32/Bearfoos…!ml`) | A machine-learning false positive, common for PyInstaller apps. Windows Security → **Protection history** → the detection → **Allow on device**. To stop repeats, keep the exe in its own folder (e.g. `C:\Games\ValdoSniper`) and add that folder under **Exclusions**; don't exclude Downloads. Or run from source |
| "Valdo Sniper could not start" box | The message says why (often a typo in your `config.yaml`); it is also saved to `logs/crash.txt` |
| Update pill says *failed* | The download didn't finish or didn't match GitHub's checksum, so nothing was installed. It retries by itself; or click the pill and download the exe by hand into the same folder |
| `start.bat` says Python not found | Install Python 3.12+ with *Add to PATH* ticked, then run it again. Delete the `.venv` folder to force a clean reinstall |
| `RATE LIMITED` / `Est. prices N/M` | Trade API refused us; margins fall back to poe.ninja medians and every affected alert is flagged. Close some searches |
| Amber bar says `⟳ RELOAD <reward> (+2.7s lag)` | That tab's listings now arrive seconds later than when it was freshly loaded; the bracket is how much later (the median of its recent listings). A busy live search slows down as its results pile up over hours; reload the tab (F5) and it is fast again, and the bar clears |
| Big red bar says `⛔ LIVE SEARCH STOPPED <reward>` or `all tabs` (with an error sound; it pops the window up if minimized) | That tab's live search is down. Either its connection to the trade site closed and stayed closed for 20 s (an expired session, a dropped connection, or, with many live tabs open, Chrome holding a background tab back until you look at it), or the site showed "Live Search retry limit exceeded" or "Rate-limiting is active for your account". The tab stays open but no listings arrive from it. Click the tab to bring it to the front; if the bar stays, press F5 in it (after a minute, if rate-limited; log in again if your session expired). The bar clears once it is live again |
| Alert shows no latency | The DOM path captured it, or the tab is on an old userscript. `python tools/capture_report.py` says which |
| Shop marker never shows | Run PoE windowed or borderless fullscreen; check it's on in ⚙ Settings → Travel. The note under it says whether PoE's log was found; the marker needs the listing's stash position, which listings caught from the page (not the network) don't have |
| Shop marker is beside the item | ⚙ Settings → Travel → **Calibrate…** with a Merchant window open, or **Show grid** to see how far off it is |
| Alerts but hotkey does nothing | `PoE not running` in the status strip — the hotkey is deliberately inert without the game |
| Travel says `item no longer available` | Someone beat you to it — the runner-up is promoted to the top slot, press again to take it. Check the latency figure on the alerts you're losing |
| Config error on startup naming a rule | Two `mod_scoring` rules share a label; labels must be unique (the ⚙ panel keys on them) |
| Firefox | Not supported — Chrome only (`ws://127.0.0.1` from HTTPS pages) |
