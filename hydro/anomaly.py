"""Flag sensor faults in the logs, and score the detectors against the injected faults.

Two detectors are compared:

* **Rules** (cheap enough for the ESP8266 or the dashboard):
  - *missing*: NaN readings (e.g. the DHT11 dropping out)
  - *spike*: robust z-score against a rolling median above 6 (ultrasonic glitches)
  - *flatline*: a normally noisy sensor whose rolling standard deviation drops to
    almost zero for an hour (a frozen TDS module)
  - *level shift*: a jump in pH that no dose could cause (more than 0.4 in 5 minutes),
    flagged until the opposite jump brings it back (a fouled probe)
* **Isolation Forest** (scikit-learn), trained on the same residual features with
  no labels, as a general-purpose comparison.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

NOISY = {"tds_ppm": 0.5, "ph": 0.005, "level_pct": 0.1, "water_temp_c": 0.02}


def _robust_z(s: pd.Series, window: int) -> pd.Series:
    med = s.rolling(window, center=True, min_periods=3).median()
    mad = (s - med).abs().rolling(window * 4, center=True, min_periods=3).median()
    return (s - med).abs() / (1.4826 * mad + 1e-6)


def _level_shift(s: pd.Series, jump: float, max_len: int) -> pd.Series:
    flag = np.zeros(len(s), dtype=bool)
    d = s.diff().to_numpy()
    i = 1
    while i < len(s):
        if abs(d[i]) > jump:
            sign = np.sign(d[i])
            end = next((j for j in range(i + 1, min(i + max_len, len(s)))
                        if np.sign(d[j]) == -sign and abs(d[j]) > jump), i + 1)
            flag[i:end] = True
            i = end + 1
        else:
            i += 1
    return pd.Series(flag, index=s.index)


def features(df: pd.DataFrame) -> pd.DataFrame:
    f = pd.DataFrame(index=df.index)
    for col in ["ph", "tds_ppm", "level_pct", "air_temp_c", "humidity_pct"]:
        s = df[col].interpolate(limit_direction="both")
        f[f"{col}_resid"] = s - s.rolling(13, center=True, min_periods=3).median()
        f[f"{col}_std"] = s.rolling(12, min_periods=3).std()
    f["dht_missing"] = df["air_temp_c"].isna().astype(float)
    return f.fillna(0.0)


def detect_rules(df: pd.DataFrame) -> pd.DataFrame:
    """Return a frame of boolean flags per rule, plus 'any' and a text 'reason'."""
    flags = pd.DataFrame(index=df.index)
    flags["missing"] = df[["air_temp_c", "humidity_pct", "ph", "tds_ppm", "level_pct"]].isna().any(axis=1)
    flags["spike"] = (_robust_z(df["level_pct"], 7) > 6) | (_robust_z(df["tds_ppm"], 7) > 8)
    stuck = pd.Series(False, index=df.index)
    for col, floor in NOISY.items():
        sd = df[col].rolling(12, min_periods=12).std()       # 1 hour of 5-min samples
        is_flat = sd < floor
        # mark the whole flat hour, not just its last sample
        stuck |= is_flat[::-1].rolling(12, min_periods=1).max()[::-1].astype(bool)
    flags["flatline"] = stuck
    flags["level_shift"] = _level_shift(df["ph"], jump=0.4, max_len=12 * 12)
    flags["any"] = flags.any(axis=1)
    flags["reason"] = flags.drop(columns="any").apply(
        lambda r: ",".join(k for k, v in r.items() if v), axis=1)
    return flags


def detect_iforest(df: pd.DataFrame, contamination: float = 0.02, seed: int = 0) -> pd.Series:
    model = IsolationForest(n_estimators=300, contamination=contamination, random_state=seed)
    X = features(df)
    return pd.Series(model.fit_predict(X) == -1, index=df.index)


def score(flagged: pd.Series, fault: pd.Series) -> dict:
    truth = fault.fillna("") != ""
    tp = int((flagged & truth).sum())
    fp = int((flagged & ~truth).sum())
    fn = int((~flagged & truth).sum())
    per_fault = {name: round(float(flagged[fault == name].mean()), 3)
                 for name in sorted(fault[truth].unique())}
    return {"precision": round(tp / (tp + fp), 3) if tp + fp else 0.0,
            "recall": round(tp / (tp + fn), 3) if tp + fn else 0.0,
            "false_alarms": fp, "rows": int(len(fault)),
            "share_of_each_fault_flagged": per_fault}


if __name__ == "__main__":
    import json
    import sys
    from hydro.config import DATA_DIR, DEFAULT_CROP, RESULTS_DIR

    crop = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_CROP
    df = pd.read_csv(DATA_DIR / f"simulated_30d_{crop}.csv", parse_dates=["timestamp"])
    res = {"rules": score(detect_rules(df)["any"], df["fault"]),
           "isolation_forest": score(detect_iforest(df), df["fault"])}
    RESULTS_DIR.mkdir(exist_ok=True)
    (RESULTS_DIR / f"anomaly_scores_{crop}.json").write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))
