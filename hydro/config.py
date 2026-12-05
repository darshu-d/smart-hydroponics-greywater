"""Setpoints, tank sizes and controller settings.

pH and nutrient (TDS) ranges are typical values from hydroponic grower charts
(e.g. Resh, 2013, *Hydroponic Food Production*). TDS is in ppm on the 500 scale
(ppm = EC in mS/cm x 500), which is what the low-cost TDS module reports.
"""
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
RESULTS_DIR = ROOT / "results"


@dataclass(frozen=True)
class CropSetpoints:
    name: str
    ph_low: float
    ph_high: float
    tds_low: float          # ppm (500 scale)
    tds_high: float
    days_to_harvest: int
    harvest_kg_per_plant: float

    @property
    def ph_target(self) -> float:
        return round((self.ph_low + self.ph_high) / 2, 2)

    @property
    def tds_target(self) -> float:
        return (self.tds_low + self.tds_high) / 2


CROPS = {
    "lettuce": CropSetpoints("lettuce", 5.5, 6.5, 400, 600, 35, 0.18),
    "spinach": CropSetpoints("spinach", 6.0, 7.0, 900, 1150, 40, 0.12),
    "basil":   CropSetpoints("basil",   5.5, 6.5, 500, 800, 45, 0.10),
    "tomato":  CropSetpoints("tomato",  5.5, 6.5, 1000, 1750, 90, 2.0),
}
DEFAULT_CROP = "lettuce"


@dataclass(frozen=True)
class SystemConfig:
    # Tanks (the prototype tank is ~30 cm deep)
    reservoir_l: float = 40.0                 # nutrient reservoir feeding the NFT tower
    greywater_tank_l: float = 60.0            # filtered greywater store
    plants: int = 24                          # tower sites

    # Water level control (% of reservoir, from the ultrasonic sensor)
    refill_on_pct: float = 45.0               # start topping up below this
    refill_off_pct: float = 85.0              # stop at this
    dry_run_pct: float = 15.0                 # never run the circulation pump below this
    refill_lpm: float = 1.0                   # refill pump flow (L/min), small 12 V pump
    circulation_lpm: float = 3.2              # NFT channel flow (the app showed 3.2 L/min)

    # Greywater safety: refill only through the UV lamp and only if water is clear
    max_filtered_ntu: float = 10.0            # turbidity limit for reuse

    # Dosing (pulses, then wait so the reservoir can mix before the next reading)
    dose_ml: float = 5.0                      # per pulse: A+B nutrient concentrate
    ph_dose_ml: float = 1.0                   # per pulse: pH up / pH down
    mix_wait_min: int = 15                    # lock-out after any dose or refill
    deadband_frac: float = 0.25               # dose until value is 25% inside the band

    # Grow light: 16 h photoperiod, LEDs on when ambient light is low
    photoperiod: tuple = (6, 22)
    lux_on_below: float = 8000.0

    # Valid physical ranges; readings outside are treated as sensor faults
    valid: dict = field(default_factory=lambda: {
        "ph": (2.0, 12.0), "tds_ppm": (0.0, 3000.0), "air_temp_c": (0.0, 55.0),
        "humidity_pct": (5.0, 100.0), "level_pct": (0.0, 100.0), "lux": (0.0, 120000.0),
    })


SYSTEM = SystemConfig()
SENSORS = ["ph", "tds_ppm", "water_temp_c", "air_temp_c", "humidity_pct", "lux", "level_pct",
           "flow_lpm", "filtered_ntu"]
