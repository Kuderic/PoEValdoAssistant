"""Jackpot tier: a listing with BOTH big net and big yield.

Motivated by a half-price Nimis (+79.5d net, +144 yield, 55.2 difficulty)
that expired unseen. These pin the detection rule, its exclusions
(generic hits, currency mismatches), the ranking guarantee that a jackpot is
the hotkey's top pick (above generic hits too), the alarm, and
the ordered sound worker.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest
from conftest import make_config, make_listing_frame
from test_config_validation import write

from sniper import margin, sound
from sniper.alerts import AlertStore, alert_sound
from sniper.config import AlertsConfig, ConfigError, load_config
from sniper.models import Listing, parse_frame
from sniper.modrules import ModRules
from sniper.prices import PriceBook
from sniper.sound import SoundCommand, SoundWorker

CONFIG = make_config()
BOOK = PriceBook(CONFIG)
NO_RULES = ModRules([])
DEFAULTS = AlertsConfig()


def decision(listing_id: str, net: float, difficulty: float, **listing_overrides):
    """An alert decision with exactly this net and difficulty."""
    frame = parse_frame(make_listing_frame(listing_id=listing_id, **listing_overrides))
    assert isinstance(frame, Listing), frame
    d = margin.evaluate(frame, BOOK, CONFIG.thresholds, NO_RULES)
    assert d.verdict == "alert", d
    return replace(d, net_div=net, difficulty=difficulty)


def store(**kw) -> AlertStore:
    return AlertStore(
        expiry_s=10,
        jackpot_min_net=DEFAULTS.jackpot_min_net,
        jackpot_min_yield=DEFAULTS.jackpot_min_yield,
        **kw,
    )


# ------------------------------------------------------------------- rule


def test_the_missed_nimis_is_a_jackpot_under_the_defaults():
    assert margin.is_jackpot(79.5, 55.2, DEFAULTS.jackpot_min_net, DEFAULTS.jackpot_min_yield)


@pytest.mark.parametrize(
    ("net", "difficulty", "expected"),
    [
        (30, 60, True),  # both exactly at the bar (yield 50)
        (29.9, 10, False),  # huge yield, too little money
        (300, 1000, False),  # huge money, mediocre yield (30)
        (None, 50, False),  # unpriced
        (100, 0, False),  # no difficulty -> no yield
        (-50, 20, False),
    ],
)
def test_both_net_and_yield_must_clear(net, difficulty, expected):
    assert margin.is_jackpot(net, difficulty, 30, 50) is expected


def test_disabled_when_a_threshold_is_none():
    assert not margin.is_jackpot(500, 10, None, 50)
    assert not margin.is_jackpot(500, 10, 30, None)


# ------------------------------------------------------------------ store


def test_view_carries_the_flag():
    s = store()
    s.insert(decision("jp", 80, 55))
    s.insert(decision("meh", 10, 100))
    flags = {v.listing_id: v.jackpot for v in s.views()}
    assert flags == {"jp": True, "meh": False}


def test_store_without_thresholds_never_flags():
    s = AlertStore(expiry_s=10)
    s.insert(decision("jp", 80, 55))
    assert not s.views()[0].jackpot


def test_currency_mismatch_is_never_a_jackpot():
    """The scam guard's case must not be made louder and pushed to the top."""
    s = store()
    d = replace(decision("scam", 150, 25), currency_mismatch=True)
    assert not s.is_jackpot(d)
    ex = decision("ex", 150, 25, price={"amount": 900, "currency": "exalted"})
    assert ex.currency_mismatch and not s.is_jackpot(ex)


@pytest.mark.parametrize(
    ("currency", "amount"), [("chaos", 2000), ("alch", 50)], ids=["chaos", "alchemy"]
)
def test_a_chaos_or_alchemy_listing_is_no_mismatch_and_can_be_a_super_jackpot(currency, amount):
    """A seller under-pricing in chaos or alchemy is a bargain, not bait:
    no MISMATCH warning, and the jackpot tiers apply as for divine."""
    s = super_store()
    d = decision(currency, 150, 25, price={"amount": amount, "currency": currency})
    assert not d.currency_mismatch
    assert s.is_jackpot(d)
    assert s.is_super_jackpot(d)


def test_generic_hit_is_never_a_jackpot():
    s = store()
    d = decision("ring", 150, 25)
    d = replace(d, listing=replace(d.listing, generic=True))
    assert not s.is_jackpot(d)


def test_jackpot_outranks_a_higher_yield_non_jackpot():
    """The hotkey must take the alert that is ringing, even when a tiny
    easy map has a better ratio (here +20d at difficulty 10 = yield 200)."""
    s = store()
    s.insert(decision("easy", 20, 10))  # yield 200, net below 30
    s.insert(decision("jp", 80, 55))  # yield 145, jackpot
    assert [v.listing_id for v in s.views()] == ["jp", "easy"]
    assert s.consume_best().decision.listing.listing_id == "jp"


def _generic(lid: str):
    g = decision(lid, 0, 0)
    return replace(g, listing=replace(g.listing, generic=True))


@pytest.mark.parametrize("newer", ["generic", "jackpot"])
@pytest.mark.parametrize("tier", ["super", "jackpot"])
def test_a_jackpot_outranks_a_generic_hit(newer, tier):
    """The jackpot is the alert that is ringing, so it holds the top slot
    and the hotkey takes it, whichever arrived first."""
    s = super_store()
    jp = decision("jp", 80, 55) if tier == "super" else decision("jp", 20, 55)
    first, second = (jp, _generic("ring"))
    if newer == "jackpot":
        first, second = second, first
    s.insert(first)
    time.sleep(0.02)
    s.insert(second)
    top = s.views()[0]
    assert top.listing_id == "jp" and top.jackpot
    assert top.super_jackpot is (tier == "super")
    assert s.views()[1].listing_id == "ring"
    assert s.consume_best().decision.listing.listing_id == "jp"


def test_a_generic_hit_still_outranks_ordinary_valdo_alerts():
    s = store()  # bars 30d / 50 yield: "easy" is not a jackpot
    s.insert(_generic("ring"))
    time.sleep(0.02)
    s.insert(decision("easy", 20, 10))  # yield 200, but not a jackpot
    assert [v.listing_id for v in s.views()] == ["ring", "easy"]


def test_a_generic_hit_waits_under_the_jackpot():
    """The jackpot stays on top; the generic hit is the next target."""
    s = super_store(consume_mode="top")  # travel leaves the generic behind
    s.insert(decision("super", 80, 55))
    s.insert(_generic("ring"))
    assert s.views()[0].listing_id == "super"
    s.consume_best()  # traveled to the jackpot
    assert s.views()[0].listing_id == "ring"


def test_restored_runner_up_keeps_its_jackpot_flag():
    s = store(consume_mode="all")
    s.insert(decision("jp", 80, 55))
    s.insert(decision("jp2", 60, 50))
    best = s.consume_best()
    assert s.settle_travel(best.decision.listing.listing_id, ok=False)
    assert s.views()[0].jackpot


# ----------------------------------------------------------------- config


def test_config_defaults():
    assert DEFAULTS.jackpot_min_net == 25
    assert DEFAULTS.jackpot_min_yield == 8


def test_jackpot_keys_load_and_validate(tmp_path):
    path = write(tmp_path)
    text = path.read_text(encoding="utf-8").replace(
        "volume: 0.5 }", "volume: 0.5, jackpot_min_net: 40, jackpot_min_yield: 70 }"
    )
    path.write_text(text, encoding="utf-8")
    alerts = load_config(path).alerts
    assert (alerts.jackpot_min_net, alerts.jackpot_min_yield) == (40, 70)

    bad = text.replace("jackpot_min_yield: 70", "jackpot_min_yield: -1")
    path.write_text(bad, encoding="utf-8")
    with pytest.raises(ConfigError, match="jackpot_min"):
        load_config(path)


def test_alarm_keys_load(tmp_path):
    path = write(tmp_path)
    text = path.read_text(encoding="utf-8").replace(
        "volume: 0.5 }", "volume: 0.5, jackpot_alarm: false, jackpot_sound: 'x.wav' }"
    )
    path.write_text(text, encoding="utf-8")
    alerts = load_config(path).alerts
    assert (alerts.jackpot_alarm, alerts.jackpot_sound) == (False, "x.wav")
    assert DEFAULTS.jackpot_alarm is True and DEFAULTS.jackpot_sound == ""


def test_removed_jackpot_volume_key_is_rejected(tmp_path):
    """jackpot_volume no longer exists (the alarm plays at the volume
    slider); a config that still sets it gets a clear error naming the
    allowed keys."""
    path = write(tmp_path)
    old = path.read_text(encoding="utf-8")
    path.write_text(old.replace("volume: 0.5 }", "volume: 0.5, jackpot_volume: 1 }"), "utf-8")
    with pytest.raises(ConfigError, match="unknown key"):
        load_config(path)


# ------------------------------------------------------------------ alarm


def _views(*specs):
    """(listing_id, net, difficulty) -> the store's ranked views."""
    s = store()
    for lid, net, diff in specs:
        s.insert(decision(lid, net, diff))
    return s.views()


def test_a_jackpot_plays_the_alarm_and_anything_else_its_own_sound():
    jp, meh = _views(("jp", 80, 55), ("meh", 10, 100))
    assert alert_sound([jp]) == "jackpot"
    assert alert_sound([meh]) == "valdo"
    assert alert_sound([meh, jp]) == "jackpot"  # the biggest news in a batch wins
    assert alert_sound([]) == "valdo"


def test_jackpot_alarm_off_plays_the_ordinary_sound():
    (jp,) = _views(("jp", 80, 55))
    assert alert_sound([jp], jackpot_alarm=False) == "valdo"


def test_jackpot_alarm_has_its_own_default_sound():
    assert sound.JACKPOT_WAV not in (sound.DEFAULT_WAV, sound.GENERIC_WAV)
    assert sound.source_path("", sound.JACKPOT_WAV) == sound.JACKPOT_WAV


# ------------------------------------------------------------------ sound


def test_sound_worker_runs_commands_in_order_and_coalesces():
    """A later command must never be overtaken by an earlier one, and a
    burst queued behind a busy worker plays only its last command."""
    gate = threading.Event()
    seen: list[str] = []

    def backend(cmd: SoundCommand) -> None:
        seen.append(cmd.kind)
        if cmd.kind == "first":
            gate.wait(2)

    worker = SoundWorker(backend)
    worker.submit(SoundCommand("first"))
    time.sleep(0.05)  # worker is now blocked inside "first"
    worker.submit(SoundCommand("valdo"))
    worker.submit(SoundCommand("stop"))
    gate.set()
    assert worker.wait_idle()
    # the burst behind "first" collapsed to its LAST command, the stop
    assert seen == ["first", "stop"]


def test_sound_worker_survives_backend_errors():
    errors: list[Exception] = []
    seen: list[str] = []

    def backend(cmd: SoundCommand) -> None:
        if cmd.kind == "boom":
            raise RuntimeError("no audio device")
        seen.append(cmd.kind)

    worker = SoundWorker(backend, on_error=errors.append)
    worker.submit(SoundCommand("boom"))
    assert worker.wait_idle()
    worker.submit(SoundCommand("valdo"))
    assert worker.wait_idle()
    assert seen == ["valdo"] and len(errors) == 1


# --------------------------------------------------------- settings panel


def test_settings_panel_jackpot_bars_round_trip(tmp_path):
    """The ⚙ panel saves the bars into the overrides file; the next start
    must pick them up over config.yaml."""
    from sniper.config import SCORING_OVERRIDES_NAME, ModScoringConfig, save_scoring_overrides

    cfg = write(tmp_path)
    save_scoring_overrides(
        ModScoringConfig(base_default=25.0, rules=()),
        tmp_path / SCORING_OVERRIDES_NAME,
        jackpot_min_net=45,
        jackpot_min_yield=80,
    )
    alerts = load_config(cfg).alerts
    assert (alerts.jackpot_min_net, alerts.jackpot_min_yield) == (45, 80)


def test_live_threshold_change_applies_to_new_alerts_only():
    s = store()
    s.insert(decision("before", 40, 60))  # yield 67: jackpot at 30/50
    s.set_jackpot_thresholds(50, 100)
    s.insert(decision("after", 40, 60))  # same numbers, now below the bar
    flags = {v.listing_id: v.jackpot for v in s.views()}
    # the live alert keeps the flag it rang with
    assert flags == {"before": True, "after": False}
    assert s.is_jackpot(decision("big", 80, 55))


# ----------------------------------------------------------- super jackpot


def super_store(**kw) -> AlertStore:
    return AlertStore(
        expiry_s=10,
        jackpot_min_net=10,
        jackpot_min_yield=10,
        super_jackpot_min_net=30,
        super_jackpot_min_yield=50,
        **kw,
    )


def test_super_jackpot_needs_both_super_bars_and_implies_jackpot():
    s = super_store()
    s.insert(decision("super", 80, 55))  # +80d, yield 145
    s.insert(decision("rich", 40, 200))  # +40d but yield 20: jackpot only
    s.insert(decision("easy", 20, 10))  # yield 200 but +20d: jackpot only
    flags = {v.listing_id: (v.jackpot, v.super_jackpot) for v in s.views()}
    assert flags == {"super": (True, True), "rich": (True, False), "easy": (True, False)}


def test_super_jackpot_outranks_a_jackpot_with_a_better_yield():
    s = super_store()
    s.insert(decision("easy", 25, 10))  # jackpot, yield 250
    s.insert(decision("super", 80, 55))  # super, yield 145
    assert [v.listing_id for v in s.views()][0] == "super"
    assert s.consume_best().decision.listing.listing_id == "super"


def test_super_bars_below_the_jackpot_bars_cannot_skip_the_jackpot_tier():
    s = AlertStore(
        expiry_s=10,
        jackpot_min_net=50,
        jackpot_min_yield=50,
        super_jackpot_min_net=1,
        super_jackpot_min_yield=1,
    )
    s.insert(decision("meh", 20, 100))
    assert not s.views()[0].super_jackpot


def test_currency_mismatch_is_never_a_super_jackpot():
    s = super_store()
    assert not s.is_super_jackpot(replace(decision("scam", 150, 25), currency_mismatch=True))


def test_super_thresholds_change_live():
    s = super_store()
    s.set_jackpot_thresholds(10, 10, 100, 500)
    s.insert(decision("super", 80, 55))
    assert not s.views()[0].super_jackpot
    s.set_jackpot_thresholds(10, 10)  # super bars left as they are
    assert not s.is_super_jackpot(decision("x", 80, 55))


def test_a_super_jackpot_plays_its_own_alarm():
    s = super_store()
    s.insert(decision("super", 80, 55))
    s.insert(decision("jp", 40, 200))
    s.insert(_generic("g"))
    sup, jp, generic = s.views()
    assert alert_sound([jp, sup]) == "super"
    assert alert_sound([jp]) == "jackpot"
    assert alert_sound([generic]) == "generic"
    assert alert_sound([generic, sup]) == "super"


def test_super_jackpot_has_its_own_sound_and_config(tmp_path):
    assert sound.SUPER_JACKPOT_WAV not in (sound.JACKPOT_WAV, sound.GENERIC_WAV)
    path = write(tmp_path)
    text = path.read_text(encoding="utf-8").replace(
        "volume: 0.5 }", "volume: 0.5, super_jackpot_min_net: 70, super_jackpot_min_yield: 90 }"
    )
    path.write_text(text, encoding="utf-8")
    alerts = load_config(path).alerts
    assert (alerts.super_jackpot_min_net, alerts.super_jackpot_min_yield) == (70, 90)
    path.write_text(text.replace("super_jackpot_min_yield: 90", "super_jackpot_min_yield: -1"))
    with pytest.raises(ConfigError, match="super_jackpot"):
        load_config(path)


def test_settings_panel_super_bars_round_trip(tmp_path):
    from sniper.config import ModScoringConfig, save_scoring_overrides

    path = write(tmp_path)
    save_scoring_overrides(
        ModScoringConfig(),
        path.with_name("scoring_overrides.yaml"),
        super_jackpot_min_net=55,
        super_jackpot_min_yield=88,
    )
    alerts = load_config(path).alerts
    assert (alerts.super_jackpot_min_net, alerts.super_jackpot_min_yield) == (55, 88)


# ------------------------------------------------------ super mega jackpot


def mega_store() -> AlertStore:
    """The shipped bars: jackpot 15/8, super 30/10, super mega 40/20."""
    return AlertStore(
        expiry_s=10,
        jackpot_min_net=15,
        jackpot_min_yield=8,
        super_jackpot_min_net=30,
        super_jackpot_min_yield=10,
        mega_jackpot_min_net=40,
        mega_jackpot_min_yield=20,
    )


def test_the_shipped_mega_bars_are_ev_60_and_score_10(tmp_path):
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    alerts = load_config(root / "config.yaml", state_dir=tmp_path).alerts
    assert (alerts.mega_jackpot_min_net, alerts.mega_jackpot_min_yield) == (60, 10)


def test_super_mega_needs_both_bars_and_implies_super_and_jackpot():
    s = mega_store()
    s.insert(decision("mega", 45, 200))  # +45d, score 22.5
    s.insert(decision("rich", 45, 300))  # +45d but score 15: super only
    s.insert(decision("easy", 35, 100))  # score 35 but +35d: super only
    flags = {v.listing_id: (v.jackpot, v.super_jackpot, v.mega_jackpot) for v in s.views()}
    assert flags == {
        "mega": (True, True, True),
        "rich": (True, True, False),
        "easy": (True, True, False),
    }


def test_super_mega_outranks_a_super_jackpot_with_a_better_score():
    s = mega_store()
    s.insert(decision("easy", 35, 50))  # super, score 70
    s.insert(decision("mega", 45, 200))  # mega, score 22.5
    assert s.views()[0].listing_id == "mega"
    assert s.consume_best().decision.listing.listing_id == "mega"


def test_currency_mismatch_is_never_a_super_mega_jackpot():
    s = mega_store()
    assert not s.is_mega_jackpot(replace(decision("scam", 150, 25), currency_mismatch=True))


def test_mega_thresholds_change_live_and_stay_when_not_given():
    s = mega_store()
    s.set_jackpot_thresholds(15, 8, 30, 10, 100, 100)
    assert not s.is_mega_jackpot(decision("x", 45, 200))
    s.set_jackpot_thresholds(15, 8, 30, 10)  # mega bars left as they are
    assert not s.is_mega_jackpot(decision("x", 45, 200))
    s.set_jackpot_thresholds(15, 8, 30, 10, 40, 20)
    assert s.is_mega_jackpot(decision("x", 45, 200))


def test_a_super_mega_jackpot_plays_its_own_fanfare():
    s = mega_store()
    s.insert(decision("mega", 45, 200))
    s.insert(decision("sup", 35, 100))
    mega, sup = s.views()
    assert alert_sound([sup, mega]) == "mega"
    assert alert_sound([sup]) == "super"
    assert sound.MEGA_JACKPOT_WAV not in (sound.JACKPOT_WAV, sound.SUPER_JACKPOT_WAV)


def test_settings_panel_mega_bars_round_trip(tmp_path):
    from sniper.config import ModScoringConfig, save_scoring_overrides

    path = write(tmp_path)
    save_scoring_overrides(
        ModScoringConfig(),
        path.with_name("scoring_overrides.yaml"),
        mega_jackpot_min_net=50,
        mega_jackpot_min_yield=25,
    )
    alerts = load_config(path).alerts
    assert (alerts.mega_jackpot_min_net, alerts.mega_jackpot_min_yield) == (50, 25)


# ------------------------------------------------------- 1.3.17's bars


def test_the_shipped_bars(tmp_path):
    alerts = load_config("config.yaml", state_dir=tmp_path).alerts
    bars = (
        alerts.jackpot_min_net,
        alerts.jackpot_min_yield,
        alerts.super_jackpot_min_net,
        alerts.super_jackpot_min_yield,
        alerts.mega_jackpot_min_net,
        alerts.mega_jackpot_min_yield,
    )
    assert bars == (25, 8, 40, 9, 60, 10)
    assert (DEFAULTS.jackpot_min_net, DEFAULTS.mega_jackpot_min_yield) == (25, 10)


def test_old_default_bars_pinned_by_a_save_give_way_to_the_new_ones(tmp_path):
    from sniper.config import save_scoring_overrides

    save_scoring_overrides(
        CONFIG.mod_scoring,
        tmp_path / "scoring_overrides.yaml",
        jackpot_min_net=15,
        jackpot_min_yield=8,
        super_jackpot_min_net=30,
        super_jackpot_min_yield=10,
        mega_jackpot_min_net=40,
        mega_jackpot_min_yield=7,  # never a default: the user's own choice
    )
    alerts = load_config("config.yaml", state_dir=tmp_path).alerts
    assert alerts.jackpot_min_net == 25
    assert alerts.jackpot_min_yield == 8
    assert alerts.super_jackpot_min_net == 40
    assert alerts.super_jackpot_min_yield == 9
    assert alerts.mega_jackpot_min_net == 60
    assert alerts.mega_jackpot_min_yield == 7


def test_the_shipped_alert_bars_are_ev_10_and_score_5(tmp_path):
    thresholds = load_config("config.yaml", state_dir=tmp_path).thresholds
    assert (thresholds.min_net, thresholds.min_yield) == (10, 5)


@pytest.mark.parametrize(
    ("net", "score", "want"), [(7, 4, (10, 5)), (12, 2.5, (12, 5)), (6, 3, (6, 3))]
)
def test_old_default_alert_bars_pinned_by_a_save_give_way(tmp_path, net, score, want):
    from sniper.config import save_scoring_overrides

    save_scoring_overrides(
        CONFIG.mod_scoring, tmp_path / "scoring_overrides.yaml", min_net=net, min_yield=score
    )
    thresholds = load_config("config.yaml", state_dir=tmp_path).thresholds
    assert (thresholds.min_net, thresholds.min_yield) == want  # own choices stay
