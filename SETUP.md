# Setup

## Install

1. Download **`ValdoSniper-Setup.exe`** from the
   [latest Windows build](https://github.com/andrewli8/PoEValdoAssistant/releases/tag/build-latest).
2. Run it. Windows SmartScreen warns because the installer is unsigned:
   click **More info**, then **Run anyway**. The app itself runs on python.org's
   signed `pythonw.exe`, so Defender has no packed exe to flag.
3. The installer needs no admin rights. It installs to
   `%LOCALAPPDATA%\Programs\ValdoSniper`, where `config.yaml`, `.env`, logs and
   your settings live too.
4. Leave **Start Valdo Sniper now** ticked, or start it later from the Start
   menu.

If Defender or Chrome still blocks the installer, download
**`ValdoSniper-portable.zip`** from the same release instead: right-click the
zip, **Properties → Unblock**, unzip it anywhere writable, and double-click
`Valdo Sniper.cmd`.

## First run

1. Install **Tampermonkey** in Chrome.
2. Open `chrome://extensions` → Tampermonkey → **Details** and turn on
   **Allow User Scripts**. On Chrome older than 138, turn on **Developer mode**
   instead.
3. In the overlay, click **Install the browser script** and press **Install**
   on the page that opens.
4. Click **Open the High profit live searches** and log in to the trade site as
   the account that holds the currency. Each tab connects on its own; the
   status strip should show `6 tabs · PoE running · Prices`.
5. Run Path of Exile in **windowed** or **borderless fullscreen** mode, not
   exclusive fullscreen, so the overlay and shop marker can draw over it.

## Automatic travel and purchase (opt-in)

The app normally travels only when you press the hotkey or click an alert.
`auto_travel` is the one exception and is **off by default**. Enable it in
**⚙ Settings → Alerts → Auto travel & buy**, or in `config.yaml`:

```yaml
auto_travel:
  enabled: true
  tiers: [jackpot, super, mega]   # category rule
  min_ev: 40                      # or EV rule, in divines (0 = off)
  cooldown_s: 8
  buy: true                       # click the item's cell at Faustus
  buy_delay_s: 3
```

Auto-buy needs the shop grid calibrated (⚙ → General → Shop marker →
**Calibrate…**) and PoE's client log to know the hideout has loaded. It
spams Ctrl+left-click on the item's cell every `buy_click_interval_s` (0.5s),
keeps clicking for `return_after_s` (8s from the first click), then types
`/hideout` to return. `buy_delay_s` below 1.5 is treated as 1.5 because the
loading screen takes about a second. Set `return_after_s: 0` for one click and
no return. Automation like this is your responsibility — check the game's
terms before enabling it.

## Update and uninstall

- **Update:** download and run a newer `ValdoSniper-Setup.exe`; your
  `config.yaml`, `.env` and settings are kept.
- **Uninstall:** Windows Settings → Apps → **Valdo Sniper**, or the Start menu
  shortcut. Saves and logs in `%LOCALAPPDATA%\Programs\ValdoSniper` are kept.

## Run from source

1. Install Python 3.12+ from python.org.
2. Download or clone this repository.
3. Double-click `start.bat`. The first run builds a private environment.

`start.bat --headless` runs without the overlay; `pip install -e .` and
`python -m sniper` work too.
