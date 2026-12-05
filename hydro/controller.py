"""Rule-based controller: the same logic as firmware/esp8266_controller, in testable Python.

Every call to ``step`` takes one set of sensor readings and returns what each relay
should do. Rules:

* **Level** (ultrasonic, with glitch rejection and a 5-sample median filter): top up the reservoir when it falls below ``refill_on_pct`` and stop at
  ``refill_off_pct`` (hysteresis). Top-up water comes from the filtered greywater tank
  and always passes the UV lamp. If the greywater is too turbid or the tank is empty,
  the controller falls back to mains water.
* **Dry-run protection**: the circulation pump stops if the reservoir is almost empty.
* **pH**: pulse pH-down / pH-up when pH leaves the crop band. Keep dosing until it
  is back inside the band by a margin, then wait ``mix_wait_min`` after each pulse.
* **Nutrients**: pulse A+B concentrate when TDS is low. If TDS is too high, dilute by
  topping up with water.
* **Grow light**: LEDs on during the photoperiod when daylight is weak.
* **Bad readings** (missing or physically impossible) are ignored for control and
  raised as alarms, so one broken probe cannot overdose the tank. A sudden pH jump
  (more than 0.4 in 10 minutes) pauses pH dosing for an hour.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field

from hydro.config import CROPS, DEFAULT_CROP, SYSTEM, CropSetpoints, SystemConfig

ACTUATORS = ["circulation_pump", "refill_pump", "uv_lamp", "fresh_valve", "nutrient_dose",
             "ph_down_dose", "ph_up_dose", "grow_light"]


def is_valid(name: str, value, cfg: SystemConfig = SYSTEM) -> bool:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return False
    lo, hi = cfg.valid.get(name, (-math.inf, math.inf))
    return lo <= value <= hi


@dataclass
class Controller:
    crop: CropSetpoints = field(default_factory=lambda: CROPS[DEFAULT_CROP])
    cfg: SystemConfig = SYSTEM
    refilling: bool = False
    diluting: bool = False
    ph_mode: str | None = None        # "down" / "up" while correcting
    tds_mode: bool = False            # True while dosing nutrients
    last_dose_min: float = -1e9
    last_ph: float | None = None
    last_ph_min: float = -1e9
    ph_hold_until: float = -1e9
    level_hist: list = field(default_factory=list)
    level_outliers: list = field(default_factory=list)
    alarms: list = field(default_factory=list)

    @staticmethod
    def _median(values: list):
        return sorted(values)[len(values) // 2] if values else None

    def set_crop(self, name: str) -> None:
        self.crop = CROPS[name]

    def step(self, r: dict, t_min: float, hour: float) -> dict:
        """r: readings (ph, tds_ppm, level_pct, lux, filtered_ntu, greywater_pct ...)."""
        c, s = self.crop, self.cfg
        self.alarms = [k for k in ("ph", "tds_ppm", "air_temp_c", "humidity_pct", "lux")
                       if k in r and not is_valid(k, r[k], s)]
        if "level_pct" in r and (r["level_pct"] is None or math.isnan(r["level_pct"])):
            self.alarms.append("level_pct")
        out = dict.fromkeys(ACTUATORS, False)

        # ---- level, refill and dilution -------------------------------------------
        # Ultrasonic echoes glitch now and then. A reading more than 15 points away from
        # the current level is held back unless 5 in a row agree (the tank cannot change
        # that fast), and the accepted readings are median-filtered over 5 samples.
        raw_level = r.get("level_pct")
        if raw_level is not None and not math.isnan(raw_level):
            raw_level = min(max(raw_level, 0.0), 100.0)
            current = self._median(self.level_hist)
            if current is None or abs(raw_level - current) <= 15:
                self.level_hist = (self.level_hist + [raw_level])[-5:]
                self.level_outliers = []
            else:
                self.level_outliers = (self.level_outliers + [raw_level])[-5:]
                if len(self.level_outliers) == 5 and \
                        max(self.level_outliers) - min(self.level_outliers) <= 15:
                    self.level_hist = list(self.level_outliers)      # real change: accept
                    self.level_outliers = []
                else:
                    self.alarms.append("level_glitch")
        level = self._median(self.level_hist)
        level_ok = is_valid("level_pct", level, s)
        tds_ok = is_valid("tds_ppm", r.get("tds_ppm"), s)
        if level_ok:
            if level < s.refill_on_pct:
                self.refilling = True
            elif level >= s.refill_off_pct:
                self.refilling = False
            # TDS above the band: add plain water (if there is room) to dilute.
            if tds_ok and r["tds_ppm"] > c.tds_high and level < s.refill_off_pct + 5:
                self.diluting = True
            if (tds_ok and r["tds_ppm"] <= c.tds_high - s.deadband_frac * (c.tds_high - c.tds_low)) \
                    or level >= s.refill_off_pct + 5:
                self.diluting = False
        else:
            self.refilling = self.diluting = False            # fail safe: never fill blind

        # High-level cut-off: a reading near full always stops filling. (Ultrasonic glitches
        # read 'far away' = empty, never full, so this side can be trusted directly.)
        high = raw_level is not None and not math.isnan(raw_level) and raw_level >= 95
        if high:
            self.refilling = self.diluting = False

        if self.refilling or self.diluting:
            ntu = r.get("filtered_ntu")
            grey_ok = (r.get("greywater_pct", 100) > 5
                       and ntu is not None and not math.isnan(ntu) and ntu <= s.max_filtered_ntu)
            if grey_ok:
                out["refill_pump"] = out["uv_lamp"] = True    # interlock: never without UV
            else:
                out["fresh_valve"] = True

        out["circulation_pump"] = not (level_ok and level < s.dry_run_pct)

        # ---- dosing (one pulse at a time, then wait to mix) -----------------------
        topping_up = out["refill_pump"] or out["fresh_valve"]
        can_dose = (t_min - self.last_dose_min >= s.mix_wait_min and level_ok
                    and level > s.dry_run_pct + 10 and not topping_up)
        ph = r.get("ph")
        # A real reservoir cannot jump 0.4 pH units in a few minutes (one dose moves it
        # ~0.1), so a jump means a fouled or disturbed probe: hold pH dosing for an hour.
        if is_valid("ph", ph, s) and self.last_ph is not None and \
                abs(ph - self.last_ph) > 0.4 and t_min - self.last_ph_min <= 10:
            self.ph_hold_until = t_min + 60
        if is_valid("ph", ph, s):
            self.last_ph, self.last_ph_min = ph, t_min
        if t_min < self.ph_hold_until:
            self.alarms.append("ph_jump")
            ph = None
        if is_valid("ph", ph, s):
            margin = s.deadband_frac * (c.ph_high - c.ph_low)
            if ph > c.ph_high:
                self.ph_mode = "down"
            elif ph < c.ph_low:
                self.ph_mode = "up"
            elif (self.ph_mode == "down" and ph <= c.ph_high - margin) or \
                    (self.ph_mode == "up" and ph >= c.ph_low + margin):
                self.ph_mode = None
        else:
            self.ph_mode = None
        if tds_ok:
            margin = s.deadband_frac * (c.tds_high - c.tds_low)
            if r["tds_ppm"] < c.tds_low:
                self.tds_mode = True
            elif r["tds_ppm"] >= c.tds_low + margin:
                self.tds_mode = False
        else:
            self.tds_mode = False

        if can_dose:
            # Nutrients first: the concentrate is acidic and moves pH too.
            if self.tds_mode:
                out["nutrient_dose"] = True
            elif self.ph_mode == "down":
                out["ph_down_dose"] = True
            elif self.ph_mode == "up":
                out["ph_up_dose"] = True
            if out["nutrient_dose"] or out["ph_down_dose"] or out["ph_up_dose"]:
                self.last_dose_min = t_min
        if topping_up:
            self.last_dose_min = t_min                      # let the new water mix first

        # ---- grow light -----------------------------------------------------------
        on_h, off_h = s.photoperiod
        lux = r.get("lux")
        out["grow_light"] = on_h <= hour < off_h and (not is_valid("lux", lux, s)
                                                      or lux < s.lux_on_below)
        return out


def run_mqtt(broker: str = "localhost", port: int = 1883, tower: str = "tower1",
             crop: str = DEFAULT_CROP) -> None:
    """Run the controller against live data: hydro/<tower>/sensors in, actuators out."""
    import time
    import paho.mqtt.client as mqtt

    ctl = Controller(CROPS[crop])
    start = time.time()

    def on_message(client, _userdata, msg):
        if msg.topic.endswith("/setpoints"):
            name = json.loads(msg.payload).get("crop")
            if name in CROPS:
                ctl.set_crop(name)
                print("crop ->", name)
            return
        reading = json.loads(msg.payload)
        lt = time.localtime()
        out = ctl.step(reading, (time.time() - start) / 60, lt.tm_hour + lt.tm_min / 60)
        client.publish(f"hydro/{tower}/actuators", json.dumps({**out, "alarms": ctl.alarms}))
        print(reading, "->", {k: v for k, v in out.items() if v}, ctl.alarms or "")

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_message = on_message
    client.connect(broker, port)
    client.subscribe([(f"hydro/{tower}/sensors", 0), (f"hydro/{tower}/setpoints", 0)])
    print(f"Controller running for {tower} ({crop}) on {broker}:{port}")
    client.loop_forever()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Run the hydroponic controller over MQTT")
    ap.add_argument("--broker", default="localhost")
    ap.add_argument("--port", type=int, default=1883)
    ap.add_argument("--tower", default="tower1")
    ap.add_argument("--crop", default=DEFAULT_CROP, choices=list(CROPS))
    a = ap.parse_args()
    run_mqtt(a.broker, a.port, a.tower, a.crop)
