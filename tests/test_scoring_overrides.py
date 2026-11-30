"""scoring_overrides.yaml round-trip: tuning-panel save -> config-load merge."""

from sniper.config import (
    ModScoringConfig,
    ModScoringRule,
    apply_scoring_overrides,
    save_scoring_overrides,
)

BASE = ModScoringConfig(
    base_default=25,
    rules=(
        ModScoringRule(label="The Feared", match="area contains the feared", min_base=100),
        ModScoringRule(label="Reflect", match="reflect", multiplier=1.1),
        ModScoringRule(label="VOID", match="sent to the void", multiplier=2.0, warning="red"),
    ),
)


def test_missing_file_is_noop(tmp_path):
    assert apply_scoring_overrides(BASE, tmp_path / "nope.yaml") is BASE


def test_round_trip_preserves_patterns_and_warnings(tmp_path):
    path = tmp_path / "scoring_overrides.yaml"
    tuned = ModScoringConfig(
        base_default=30,
        rules=(
            ModScoringRule(label="The Feared", match="area contains the feared", min_base=150),
            ModScoringRule(label="Reflect", match="reflect", multiplier=1.25),
            ModScoringRule(label="VOID", match="sent to the void", multiplier=2.5, warning="red"),
        ),
    )
    save_scoring_overrides(tuned, path)

    merged = apply_scoring_overrides(BASE, path)
    assert merged.base_default == 30
    by_label = {r.label: r for r in merged.rules}
    assert by_label["The Feared"].min_base == 150
    assert by_label["Reflect"].multiplier == 1.25
    assert by_label["VOID"].multiplier == 2.5
    # non-numeric fields come from the base config, not the overrides file
    assert by_label["VOID"].warning == "red"
    assert by_label["The Feared"].match == "area contains the feared"


def test_partial_overrides(tmp_path):
    path = tmp_path / "scoring_overrides.yaml"
    path.write_text('rules:\n  "Reflect": { multiplier: 1.5 }\n', encoding="utf-8")
    merged = apply_scoring_overrides(BASE, path)
    by_label = {r.label: r for r in merged.rules}
    assert by_label["Reflect"].multiplier == 1.5
    assert by_label["The Feared"].min_base == 100  # untouched
    assert merged.base_default == 25


def test_threshold_and_hotkey_round_trip(tmp_path):
    path = tmp_path / "scoring_overrides.yaml"
    save_scoring_overrides(BASE, path, min_yield=42.5, hotkey_combo="f9", min_net=7.0)
    from sniper.config import load_extra_overrides

    extra = load_extra_overrides(path)
    assert extra == {"min_yield": 42.5, "min_net": 7.0, "hotkey_combo": "f9"}
    # scoring merge is unaffected by the extra keys
    merged = apply_scoring_overrides(BASE, path)
    assert merged.base_default == BASE.base_default


def test_extra_overrides_absent(tmp_path):
    from sniper.config import load_extra_overrides

    assert load_extra_overrides(tmp_path / "nope.yaml") == {}
    path = tmp_path / "scoring_overrides.yaml"
    save_scoring_overrides(BASE, path)  # no threshold/combo passed
    assert load_extra_overrides(path) == {}


def saved_and_loaded(tmp_path, overrides: dict):
    """What the app runs with when scoring_overrides.yaml holds `overrides`."""
    from pathlib import Path

    import yaml

    from sniper.config import load_config

    root = Path(__file__).resolve().parent.parent
    (tmp_path / "scoring_overrides.yaml").write_text(yaml.safe_dump(overrides), encoding="utf-8")
    sc = load_config(root / "config.yaml", state_dir=tmp_path).mod_scoring
    return {r.label: r.multiplier for r in sc.rules}, {r.label: r.fail_chance for r in sc.risks}


def test_a_retired_default_saved_by_the_panel_gives_way_to_the_new_one(tmp_path):
    """The panel saves every value; 1.8 was Increasingly lethal's default
    until it became 2.3, so a saved 1.8 is not the user's choice. Same for
    the fail chances 1.3.13 raised."""
    multipliers, chances = saved_and_loaded(
        tmp_path,
        {
            "rules": {"Increasingly lethal": {"min_base": None, "multiplier": 1.8}},
            "risks": {"Breach": 0.05, "Blight": 0.05, "Legion": 0.05, "1 portal": 0.03},
        },
    )
    assert multipliers["Increasingly lethal"] == 2.3
    assert (chances["Breach"], chances["Blight"], chances["Legion"]) == (0.10, 0.10, 0.10)
    assert chances["1 portal"] == 0.05
    # 15% was its default until the Feared case split off: also not a choice
    _m, chances = saved_and_loaded(tmp_path, {"risks": {"1 portal": 0.15}})
    assert chances["1 portal"] == 0.05


def test_a_value_the_user_chose_still_wins(tmp_path):
    multipliers, chances = saved_and_loaded(
        tmp_path,
        {
            "rules": {"Increasingly lethal": {"min_base": None, "multiplier": 1.9}},
            "risks": {"Breach": 0.07},
        },
    )
    assert multipliers["Increasingly lethal"] == 1.9
    assert chances["Breach"] == 0.07
