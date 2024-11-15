"""Write the synthetic 7-day sample logs (CSV and JSON) for the 12 stations.

THE NUMBERS ARE SYNTHETIC. They come from a seeded random model written for
demonstration. They are not measurements from KSPCB, CPCB or any other source,
and every row is marked DEMO. Standard library only.

Usage: python scripts/generate_sample_data.py
"""
from __future__ import annotations

import csv
import json
import math
import random
import re
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIONS_FILE = ROOT / "data" / "stations.json"
LOGS_DIR = ROOT / "data" / "recorded_logs"

START = datetime(2026, 11, 16, 0, 0)
DAYS = 7
MARKER = "DEMO"
NOTICE = "Synthetic demonstration data. Not real measurements."
COLUMNS = (
    "station_id", "station_name", "ward_no", "timestamp",
    "noise_leq_db", "pm25", "pm10", "no2", "data_source",
)


def profile(day, night, jitter, pm25, pm10, no2, factors, events=(), cap=None):
    """day/night: typical dB(A). factors: per-day air quality multipliers.

    events: (day index, start hour, duration in hours, extra dB).
    cap: optional (day maximum, night maximum) in dB(A).
    """
    return {
        "day": day, "night": night, "jitter": jitter, "pm25": pm25, "pm10": pm10,
        "no2": no2, "factors": factors, "events": events, "cap": cap,
    }


CALM = (0.94, 1.00, 1.06, 0.97, 1.03, 0.92, 0.90)
ONE_PEAK = (0.92, 0.97, 1.17, 1.00, 0.95, 0.88, 0.90)
BUSY = (0.96, 1.08, 1.15, 1.02, 1.10, 0.90, 0.86)

PROFILES = {
    "BLR-01": profile(71.2, 66.0, 1.2, 40, 78, 34, ONE_PEAK, ((2, 23, 4, 6.0), (4, 1, 3, 5.5))),
    "BLR-02": profile(72.8, 66.8, 1.1, 46, 89, 38, ONE_PEAK, ((1, 0, 3, 5.0),)),
    "BLR-03": profile(66.0, 56.2, 1.8, 64, 108, 52, BUSY, ((3, 22, 5, 7.0),)),
    "BLR-04": profile(51.8, 42.2, 1.0, 36, 68, 26, CALM,
                      ((1, 22, 3, 6.0), (3, 23, 3, 6.5), (5, 22, 4, 5.0))),
    "BLR-05": profile(49.8, 39.6, 0.8, 32, 62, 22, CALM, cap=(54.2, 44.1)),
    "BLR-06": profile(62.2, 51.6, 1.1, 50, 84, 36, ONE_PEAK, ((4, 0, 3, 6.0),)),
    "BLR-07": profile(50.4, 40.1, 0.8, 34, 66, 24, CALM, cap=(54.3, 44.2)),
    "BLR-08": profile(62.0, 52.2, 1.1, 42, 80, 40, CALM, ((2, 22, 3, 6.5),)),
    "BLR-09": profile(54.8, 45.6, 1.5, 48, 86, 33, ONE_PEAK, ((5, 22, 6, 8.0),)),
    "BLR-10": profile(66.8, 57.0, 1.9, 62, 112, 56, BUSY, ((0, 1, 3, 8.0), (4, 22, 4, 7.0))),
    "BLR-11": profile(50.6, 40.9, 1.6, 38, 70, 25, CALM, ((6, 22, 2, 6.0),)),
    "BLR-12": profile(66.0, 58.0, 1.2, 35, 70, 28, CALM, cap=(74.0, 69.0)),
}


def _bump(hour: int, centre: float, width: float) -> float:
    return math.exp(-(((hour - centre) / width) ** 2))


def _noise_shape(hour: int) -> float:
    """Daily rhythm around the typical level: rush hours up, small hours down."""
    if 6 <= hour < 22:
        return -1.2 + 2.6 * _bump(hour, 9, 1.6) + 3.0 * _bump(hour, 18.5, 1.8)
    after_ten = (hour - 22) % 24
    return 1.4 * _bump(after_ten, 0, 1.2) - 1.3 * _bump(after_ten, 5, 2.0) + 1.0 * _bump(after_ten, 8, 1.0)


def _traffic_shape(hour: int) -> float:
    return 1.0 + 0.25 * _bump(hour, 8, 2) + 0.20 * _bump(hour, 20, 2.5) - 0.15 * _bump(hour, 14, 3)


def station_readings(station_id: str) -> list:
    settings = PROFILES[station_id]
    rng = random.Random(f"kspcb-sample-{station_id}")
    boosts = {}
    for day_index, start_hour, duration, extra in settings["events"]:
        for offset in range(duration):
            boosts[START + timedelta(days=day_index, hours=start_hour + offset)] = extra
    rows = []
    for index in range(DAYS * 24):
        stamp = START + timedelta(hours=index)
        is_day = 6 <= stamp.hour < 22
        level = settings["day"] if is_day else settings["night"]
        level += _noise_shape(stamp.hour) + rng.gauss(0, settings["jitter"]) + boosts.get(stamp, 0.0)
        if settings["cap"]:
            level = min(level, settings["cap"][0 if is_day else 1])
        air = settings["factors"][index // 24] * _traffic_shape(stamp.hour)
        rows.append(
            {
                "timestamp": stamp.isoformat(),
                "noise_leq_db": round(level, 1),
                "pm25": round(max(2.0, settings["pm25"] * air * (1 + rng.gauss(0, 0.07))), 1),
                "pm10": round(max(5.0, settings["pm10"] * air * (1 + rng.gauss(0, 0.07))), 1),
                "no2": round(max(2.0, settings["no2"] * air * (1 + rng.gauss(0, 0.10))), 1),
            }
        )
    return rows


def main() -> int:
    with open(STATIONS_FILE, "r", encoding="utf-8") as handle:
        stations = json.load(handle)["stations"]
    csv_dir = LOGS_DIR / "csv"
    json_dir = LOGS_DIR / "json"
    csv_dir.mkdir(parents=True, exist_ok=True)
    json_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    for station in stations:
        station_id = station["station_id"]
        if station_id not in PROFILES:
            print(f"No sample profile for {station_id}; skipped")
            continue
        rows = station_readings(station_id)
        slug = re.sub(r"[^a-z0-9]+", "_", station["name"].lower()).strip("_")
        stem = f"{station_id}_{slug}"
        meta = {
            "station_id": station_id,
            "station_name": station["name"],
            "ward_no": station["ward_no"],
        }
        with open(csv_dir / f"{stem}.csv", "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=COLUMNS, lineterminator="\n")
            writer.writeheader()
            for row in rows:
                writer.writerow({**meta, **row, "data_source": MARKER})
        document = {**meta, "data_source": MARKER, "notice": NOTICE, "readings": rows}
        with open(json_dir / f"{stem}.json", "w", encoding="utf-8", newline="\n") as handle:
            json.dump(document, handle, indent=1)
            handle.write("\n")
        written += 1
    print(f"Wrote synthetic logs for {written} stations ({DAYS * 24} hourly rows each) "
          f"in CSV and JSON.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
