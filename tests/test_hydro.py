import math

import pandas as pd
import pytest

from hydro.anomaly import detect_rules, score
from hydro.config import CROPS
from hydro.controller import Controller
from hydro.simulator import simulate
from hydro.water_balance import water_balance

OK = {"ph": 6.0, "tds_ppm": 500, "level_pct": 70, "lux": 20000, "filtered_ntu": 2.0, "greywater_pct": 80}


@pytest.fixture(scope="module")
def sim():
    return simulate("lettuce", days=30, seed=42)


def steady(ctl, reading, n=5, start=0):
    out = None
    for i in range(n):
        out = ctl.step(reading, start + i, 12.0)
    return out


# ---------------- controller rules ----------------
def test_refill_goes_through_uv_when_greywater_is_clean():
    out = steady(Controller(), {**OK, "level_pct": 40})
    assert out["refill_pump"] and out["uv_lamp"] and not out["fresh_valve"]


def test_turbid_greywater_falls_back_to_mains():
    out = steady(Controller(), {**OK, "level_pct": 40, "filtered_ntu": 25})
    assert out["fresh_valve"] and not out["refill_pump"]


def test_refill_hysteresis_stops_at_upper_limit():
    ctl = Controller()
    assert steady(ctl, {**OK, "level_pct": 40})["refill_pump"]
    assert steady(ctl, {**OK, "level_pct": 60}, start=10)["refill_pump"]      # still filling
    assert not steady(ctl, {**OK, "level_pct": 86}, n=8, start=20)["refill_pump"]


def test_dry_run_protection_stops_circulation():
    assert not steady(Controller(), {**OK, "level_pct": 10})["circulation_pump"]


def test_no_level_reading_never_fills():
    out = steady(Controller(), {**OK, "level_pct": float("nan")})
    assert not (out["refill_pump"] or out["fresh_valve"])


def test_single_ultrasonic_glitch_is_ignored():
    ctl = Controller()
    steady(ctl, {**OK, "level_pct": 60})
    out = ctl.step({**OK, "level_pct": 2.0}, 10, 12.0)
    assert not out["refill_pump"] and "level_glitch" in ctl.alarms


def test_low_tds_triggers_nutrient_dose_then_waits_to_mix():
    ctl = Controller()
    first = ctl.step({**OK, "tds_ppm": 350}, 0, 12.0)
    second = ctl.step({**OK, "tds_ppm": 350}, 5, 12.0)
    later = ctl.step({**OK, "tds_ppm": 350}, 16, 12.0)
    assert first["nutrient_dose"] and not second["nutrient_dose"] and later["nutrient_dose"]


def test_high_ph_doses_ph_down():
    assert Controller().step({**OK, "ph": 6.9}, 0, 12.0)["ph_down_dose"]


def test_sudden_ph_jump_pauses_dosing():
    ctl = Controller()
    ctl.step({**OK, "ph": 6.2}, 0, 12.0)
    out = ctl.step({**OK, "ph": 6.9}, 1, 12.0)          # +0.7 in a minute: probe problem
    assert not out["ph_down_dose"] and "ph_jump" in ctl.alarms


def test_grow_light_only_in_photoperiod_and_when_dark():
    ctl = Controller()
    assert ctl.step({**OK, "lux": 500}, 0, 19.0)["grow_light"]
    assert not ctl.step({**OK, "lux": 25000}, 1, 12.0)["grow_light"]
    assert not ctl.step({**OK, "lux": 0}, 2, 23.5)["grow_light"]


# ---------------- closed-loop simulation ----------------
@pytest.mark.parametrize("crop", ["lettuce", "basil"])
def test_controller_holds_ph_and_tds_in_band(crop):
    df = simulate(crop, days=10, seed=1, faults=False)
    sp = CROPS[crop]
    assert df["true_ph"].between(sp.ph_low, sp.ph_high).mean() > 0.95
    assert df["true_tds_ppm"].between(sp.tds_low, sp.tds_high).mean() > 0.95


def test_greywater_is_never_used_without_uv(sim):
    refills = sim[sim["refill_pump"] == 1]
    assert len(refills) > 0 and (refills["uv_lamp"] == 1).all()


def test_reservoir_never_overflows(sim):
    assert sim["reservoir_overflow_l"].iloc[-1] == 0


# ---------------- water balance ----------------
def test_water_balance_math():
    df = pd.DataFrame({
        "timestamp": pd.to_datetime(["2025-02-01", "2025-03-03"]),
        "greywater_in_l": [0, 200], "greywater_used_l": [0, 90], "fresh_used_l": [0, 10],
        "uptake_l": [0, 80], "evap_l": [0, 12], "nutrient_ml": [0, 100],
        "ph_down_ml": [0, 30], "ph_up_ml": [0, 0]})
    wb = water_balance(df, harvest_kg=4.0, crop="lettuce")
    assert wb["total_topup_l"] == 100 and wb["greywater_share_pct"] == 90
    assert wb["water_l_per_kg"] == 25 and wb["soil_baseline_l"] == 1000
    assert wb["water_saved_vs_soil_pct"] == 90 and wb["fresh_water_saved_vs_soil_pct"] == 99
    assert "soil_baseline_l" not in water_balance(df, harvest_kg=4.0, crop="tomato")


# ---------------- anomaly detection ----------------
def test_rules_catch_every_injected_fault(sim):
    s = score(detect_rules(sim)["any"], sim["fault"])
    assert s["recall"] > 0.95 and s["precision"] > 0.8
    assert all(v >= 0.8 for v in s["share_of_each_fault_flagged"].values())


def test_clean_run_has_few_false_alarms():
    df = simulate("lettuce", days=10, seed=3, faults=False)
    assert detect_rules(df)["any"].mean() < 0.01
