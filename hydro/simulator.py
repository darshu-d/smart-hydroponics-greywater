"""Simulate the greywater hydroponic tower minute by minute and log it every 5 minutes.

This is a *simulation* (no field data from the prototype was logged). The physics is
simple but in the right direction and size for a 40 L NFT tower of leafy greens:

* **Weather**: warm humid climate (Chennai-like). Air temperature and humidity follow a
  day cycle; daylight changes with random cloud cover.
* **Plants**: water uptake grows with plant size (logistic growth) and rises with heat
  and light. Nutrient uptake changes the TDS, and nitrate uptake slowly pushes pH up.
* **Greywater**: bathroom/sink greywater arrives in morning and evening bursts. A
  sediment + activated-charcoal filter clears it, but gets worse as it clogs, and is
  cleaned every ``filter_clean_days``. Filtered water is alkaline (soaps) and has
  some dissolved solids.
* **Sensors** add noise. Labelled faults are injected so the anomaly detector can be
  scored: ultrasonic spikes, a stuck TDS reading, a DHT11 dropout and a pH probe offset.

Run ``python -m hydro.simulator`` to write ``data/simulated_30d_<crop>.csv``.
"""
from __future__ import annotations

import argparse
import math

import numpy as np
import pandas as pd

from hydro.config import CROPS, DATA_DIR, DEFAULT_CROP, SYSTEM, SystemConfig
from hydro.controller import ACTUATORS, Controller

# Injected sensor faults: (name, start day, start hour, duration hours)
FAULTS = [
    ("level_spike", 6, 10.0, 3.0),     # ultrasonic echo glitches (reads near-empty)
    ("tds_stuck", 12, 8.0, 8.0),       # TDS module frozen at one value
    ("dht_dropout", 18, 13.0, 3.0),    # DHT11 returns NaN
    ("ph_offset", 23, 9.0, 4.0),       # fouled pH probe reads +0.6 high
]


def simulate(crop: str = DEFAULT_CROP, days: int = 30, seed: int = 42, cfg: SystemConfig = SYSTEM,
             filter_clean_days: int = 7, faults: bool = True, log_every_min: int = 5) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    sp = CROPS[crop]
    ctl = Controller(sp, cfg)

    # true state
    vol = cfg.reservoir_l * 0.80
    tds = sp.tds_target
    ph = sp.ph_target
    water_t = 26.0
    grey_l = cfg.greywater_tank_l * 0.5
    grey_ntu = 4.0
    days_since_clean = 0.0
    totals = dict.fromkeys(["greywater_in_l", "greywater_used_l", "greywater_overflow_l",
                            "fresh_used_l", "uptake_l", "evap_l", "reservoir_overflow_l", "nutrient_ml",
                            "ph_down_ml", "ph_up_ml"], 0.0)
    cloud = rng.uniform(0.35, 1.0, days + 1)
    day_temp = rng.normal(0, 1.0, days + 1)
    fault_windows = [(n, (d * 24 + h) * 60, (d * 24 + h + dur) * 60) for n, d, h, dur in FAULTS] \
        if faults else []
    stuck_tds = None
    rows = []
    seen = dict.fromkeys(ACTUATORS, False)          # any activity since the last log row
    out = dict.fromkeys(ACTUATORS, False)

    for t in range(days * 24 * 60):
        day, hour = t // 1440, (t % 1440) / 60

        # ---- environment -----------------------------------------------------------
        air_t = 30 + day_temp[day] + 4.0 * math.sin(2 * math.pi * (hour - 9) / 24)
        rh = float(np.clip(72 - 2.2 * (air_t - 30) + rng.normal(0, 0.5), 35, 95))
        sun = math.sin(math.pi * (hour - 6) / 12) if 6 <= hour < 18 else 0.0
        lux = 30000 * cloud[day] * sun
        light_frac = min(1.0, lux / 20000 + (0.45 if out["grow_light"] else 0.0))
        water_t += (air_t - 2.5 - water_t) / 240

        # ---- plants ----------------------------------------------------------------
        age = day + hour / 24 + 7                       # seedlings transplanted at ~7 days
        growth = 1 / (1 + math.exp(-(age - 0.55 * sp.days_to_harvest) / (0.12 * sp.days_to_harvest)))
        per_plant_l_day = 0.03 + 0.20 * growth
        factor = max(0.2, 1 + 0.04 * (air_t - 28)) * (0.35 + 0.95 * light_frac) * (1.2 - 0.004 * rh)
        uptake = cfg.plants * per_plant_l_day / 1440 * factor if out["circulation_pump"] else 0.0
        evap = 0.4 / 1440 * max(0.3, 1 + 0.05 * (water_t - 25))
        ratio = 0.85 + 0.45 * growth                     # nutrients taken per litre, vs. solution
        mass = tds * vol - tds * ratio * uptake
        vol = max(0.5, vol - uptake - evap)
        tds = max(0.0, mass / vol)
        ph += 0.20 / 1440 * (0.3 + growth) * (1 if out["circulation_pump"] else 0.3)
        totals["uptake_l"] += uptake
        totals["evap_l"] += evap

        # ---- greywater supply and filter -------------------------------------------
        days_since_clean += 1 / 1440
        if days_since_clean >= filter_clean_days:
            days_since_clean = 0.0
        if (7 <= hour < 8 or 20 <= hour < 21):           # morning and evening use
            inflow = 4.0 / 60 * rng.uniform(0.6, 1.4)     # ~8 L/day diverted from one sink
            raw_ntu = rng.uniform(40, 140)
            eff = max(0.55, 0.975 - 0.018 * days_since_clean)
            new_ntu = raw_ntu * (1 - eff)
            space = cfg.greywater_tank_l - grey_l
            took = min(space, inflow)
            if took > 0:
                grey_ntu = (grey_ntu * grey_l + new_ntu * took) / (grey_l + took)
                grey_l += took
            totals["greywater_in_l"] += inflow
            totals["greywater_overflow_l"] += inflow - took
        grey_ntu = max(1.0, grey_ntu * (1 - 0.0004))      # slow settling in the tank

        # ---- actuators from the previous minute act on the tank --------------------
        if out["refill_pump"] and grey_l > 0:
            add = min(cfg.refill_lpm, grey_l)
            ph = (ph * vol + 7.6 * add) / (vol + add)
            tds = (tds * vol + 180 * add) / (vol + add)
            vol += add
            grey_l -= add
            totals["greywater_used_l"] += add
        if out["fresh_valve"]:
            add = cfg.refill_lpm
            ph = (ph * vol + 7.2 * add) / (vol + add)
            tds = (tds * vol + 120 * add) / (vol + add)
            vol += add
            totals["fresh_used_l"] += add
        if out["nutrient_dose"]:
            tds += cfg.dose_ml * 220 / vol
            ph -= 0.04 * 40 / vol
            totals["nutrient_ml"] += cfg.dose_ml
        if out["ph_down_dose"]:
            ph -= 0.13 * cfg.ph_dose_ml * 40 / vol
            totals["ph_down_ml"] += cfg.ph_dose_ml
        if out["ph_up_dose"]:
            ph += 0.13 * cfg.ph_dose_ml * 40 / vol
            totals["ph_up_ml"] += cfg.ph_dose_ml
        if vol > cfg.reservoir_l:
            totals["reservoir_overflow_l"] += vol - cfg.reservoir_l
            vol = cfg.reservoir_l

        # ---- sensors -----------------------------------------------------------------
        level = 100 * vol / cfg.reservoir_l
        reading = {
            "ph": ph + rng.normal(0, 0.03),
            "tds_ppm": tds * (1 + rng.normal(0, 0.015)),
            "water_temp_c": water_t + rng.normal(0, 0.2),
            "air_temp_c": air_t + rng.normal(0, 0.4),
            "humidity_pct": rh + rng.normal(0, 1.5),
            "lux": max(0.0, lux * (1 + rng.normal(0, 0.04))),
            "level_pct": level + rng.normal(0, 0.8),
            "flow_lpm": (cfg.circulation_lpm + rng.normal(0, 0.08)) if out["circulation_pump"] else 0.0,
            "filtered_ntu": grey_ntu + rng.normal(0, 0.3),
            "greywater_pct": 100 * grey_l / cfg.greywater_tank_l,
        }
        fault = ""
        for name, a, b in fault_windows:
            if a <= t < b:
                fault = name
                if name == "level_spike" and rng.random() < 0.25:
                    reading["level_pct"] = rng.uniform(0, 8)
                elif name == "level_spike":
                    fault = ""                             # only the glitched samples are faults
                elif name == "tds_stuck":
                    stuck_tds = reading["tds_ppm"] if stuck_tds is None else stuck_tds
                    reading["tds_ppm"] = stuck_tds
                elif name == "dht_dropout":
                    reading["air_temp_c"] = reading["humidity_pct"] = float("nan")
                elif name == "ph_offset":
                    reading["ph"] += 0.6

        # ---- controller ----------------------------------------------------------------
        out = ctl.step(reading, t, hour)
        seen = {k: seen[k] or v for k, v in out.items()}

        if t % log_every_min == 0:
            rows.append({
                "timestamp": pd.Timestamp("2025-02-01") + pd.Timedelta(minutes=t),
                **{k: round(v, 3) for k, v in reading.items()},
                "true_ph": round(ph, 3), "true_tds_ppm": round(tds, 1), "volume_l": round(vol, 2),
                "greywater_l": round(grey_l, 2), "growth": round(growth, 3),
                **{k: int(v) for k, v in seen.items()},
                "alarms": ";".join(ctl.alarms), "fault": fault,
                **{k: round(v, 2) for k, v in totals.items()},
            })
            seen = dict.fromkeys(ACTUATORS, False)

    df = pd.DataFrame(rows)
    df.attrs.update(crop=crop, days=days, seed=seed, plants=cfg.plants,
                    harvest_kg=round(cfg.plants * sp.harvest_kg_per_plant * float(df["growth"].iloc[-1]), 2))
    return df


def control_summary(df: pd.DataFrame, crop: str) -> dict:
    """How well the controller held the *true* pH and TDS inside the crop band."""
    sp = CROPS[crop]
    minutes = lambda col: int(df[col].sum() * 5)                     # 5-minute log
    alarms = df["alarms"].fillna("").str.split(";").explode()
    return {
        "crop": crop, "rows": len(df),
        "ph_band": [sp.ph_low, sp.ph_high],
        "ph_in_band_pct": round(100 * df["true_ph"].between(sp.ph_low, sp.ph_high).mean(), 1),
        "ph_mean": round(float(df["true_ph"].mean()), 2),
        "tds_band_ppm": [sp.tds_low, sp.tds_high],
        "tds_in_band_pct": round(100 * df["true_tds_ppm"].between(sp.tds_low, sp.tds_high).mean(), 1),
        "tds_mean_ppm": round(float(df["true_tds_ppm"].mean()), 1),
        "reservoir_overflow_l": round(float(df["reservoir_overflow_l"].iloc[-1]), 2),
        "max_filtered_ntu": round(float(df["filtered_ntu"].max()), 1),
        "uv_on_while_refilling_pct": round(
            100 * df.loc[df["refill_pump"] == 1, "uv_lamp"].mean(), 1) if df["refill_pump"].any() else None,
        "circulation_pump_hours": round(minutes("circulation_pump") / 60, 1),
        "grow_light_hours": round(minutes("grow_light") / 60, 1),
        # pulses last one minute, so count them from the running totals, not the 5-min log
        "refill_minutes": round(float(df["greywater_used_l"].iloc[-1]) / SYSTEM.refill_lpm),
        "fresh_valve_minutes": round(float(df["fresh_used_l"].iloc[-1]) / SYSTEM.refill_lpm),
        "nutrient_doses": round(float(df["nutrient_ml"].iloc[-1]) / SYSTEM.dose_ml),
        "ph_down_doses": round(float(df["ph_down_ml"].iloc[-1]) / SYSTEM.ph_dose_ml),
        "ph_up_doses": round(float(df["ph_up_ml"].iloc[-1]) / SYSTEM.ph_dose_ml),
        "alarm_samples": {k: int(v) for k, v in alarms[alarms != ""].value_counts().items()},
    }


def main() -> None:
    import json
    from hydro.config import RESULTS_DIR
    from hydro.water_balance import water_balance

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--crop", default=DEFAULT_CROP, choices=list(CROPS))
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()
    df = simulate(a.crop, a.days, a.seed)
    DATA_DIR.mkdir(exist_ok=True)
    RESULTS_DIR.mkdir(exist_ok=True)
    path = DATA_DIR / f"simulated_{a.days}d_{a.crop}.csv"
    df.to_csv(path, index=False)
    summary = {"control": control_summary(df, a.crop),
               "water": water_balance(df, df.attrs["harvest_kg"], a.crop)}
    (RESULTS_DIR / f"simulation_summary_{a.crop}.json").write_text(json.dumps(summary, indent=2))
    print(f"wrote {path} ({len(df):,} rows)")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
