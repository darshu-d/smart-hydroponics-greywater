"""Water balance: how much water the tower used, and how much of it was recycled greywater.

Two comparisons, both stated explicitly:

1. **Same tower on mains water.** Every litre topped up from the greywater tank is a
   litre of fresh water saved.
2. **Soil-grown lettuce.** Barbosa et al. (2015) measured about 250 L of water per kg of
   lettuce grown in soil, against about 20 L/kg in hydroponics. This is a literature
   baseline, not something measured in this project.
"""
from __future__ import annotations

import pandas as pd

SOIL_L_PER_KG = 250.0   # Barbosa et al., 2015, Int. J. Environ. Res. Public Health 12(6), 6879-6891


def water_balance(df: pd.DataFrame, harvest_kg: float | None = None, crop: str = "lettuce") -> dict:
    last = df.iloc[-1]
    grey = float(last["greywater_used_l"])
    fresh = float(last["fresh_used_l"])
    topup = grey + fresh
    harvest_kg = harvest_kg if harvest_kg is not None else df.attrs.get("harvest_kg")
    out = {
        "days": round((df["timestamp"].iloc[-1] - df["timestamp"].iloc[0]).total_seconds() / 86400, 1),
        "greywater_produced_l": round(float(last["greywater_in_l"]), 1),
        "greywater_reused_l": round(grey, 1),
        "fresh_water_l": round(fresh, 1),
        "total_topup_l": round(topup, 1),
        "greywater_share_pct": round(100 * grey / topup, 1) if topup else 0.0,
        "fresh_saved_vs_mains_l": round(grey, 1),
        "plant_uptake_l": round(float(last["uptake_l"]), 1),
        "evaporation_l": round(float(last["evap_l"]), 1),
        "nutrient_concentrate_ml": round(float(last["nutrient_ml"]), 1),
        "ph_down_ml": round(float(last["ph_down_ml"]), 1),
        "ph_up_ml": round(float(last["ph_up_ml"]), 1),
    }
    # The soil baseline is for lettuce only, and only meaningful near harvest.
    if harvest_kg and crop == "lettuce":
        soil_l = SOIL_L_PER_KG * harvest_kg
        out.update({
            "harvest_kg": round(harvest_kg, 2),
            "water_l_per_kg": round(topup / harvest_kg, 1),
            "soil_baseline_l": round(soil_l, 1),
            "water_saved_vs_soil_pct": round(100 * (1 - topup / soil_l), 1),
            "fresh_water_saved_vs_soil_pct": round(100 * (1 - fresh / soil_l), 1),
        })
    return out


if __name__ == "__main__":
    import json
    import sys
    from hydro.config import CROPS, DATA_DIR, DEFAULT_CROP

    crop = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_CROP
    df = pd.read_csv(DATA_DIR / f"simulated_30d_{crop}.csv", parse_dates=["timestamp"])
    kg = df.attrs.get("harvest_kg") or 24 * CROPS[crop].harvest_kg_per_plant * float(df["growth"].iloc[-1])
    print(json.dumps(water_balance(df, kg, crop), indent=2))
