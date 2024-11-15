"""Statutory threshold and exceedance engine.

Noise: Noise Pollution (Regulation and Control) Rules, 2000, Schedule.
       Day is 06:00-22:00 and night is 22:00-06:00. The Schedule limits are
       time-weighted Leq values, so this engine reports both hour-by-hour
       exceedances (screening) and whole day/night period Leq results.
Air:   NAAQS (2009) 24-hour limits for PM2.5 and PM10, on calendar-day means.
"""
from __future__ import annotations

import hashlib
import math
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Tuple

NOISE_LIMITS: Dict[str, Dict[str, float]] = {
    "silent": {"day": 50.0, "night": 40.0},
    "residential": {"day": 55.0, "night": 45.0},
    "commercial": {"day": 65.0, "night": 55.0},
    "industrial": {"day": 75.0, "night": 70.0},
}
ZONE_LABELS = {
    "silent": "silence zone",
    "residential": "residential",
    "commercial": "commercial",
    "industrial": "industrial",
}
PM_LIMITS = {"pm25": 60.0, "pm10": 100.0}

DAY_START_HOUR = 6
NIGHT_START_HOUR = 22
PERIOD_HOURS = {"day": 16, "night": 8}
MIN_PERIOD_COVERAGE = 0.75      # share of hours needed to judge a whole day or night
MIN_HOURS_24H = 16              # valid hours needed for a 24-hour air quality mean
SUSTAINED_MIN_HOURS = 3         # consecutive breach hours that count as sustained
RULE7_MARGIN_DB = 10.0          # Rule 7(1): 10 dB(A) or more above the standard

# Dashboard badge heuristic (a project convention, not a statutory category).
RED_BREACH_SHARE = 0.25
RED_MARGIN_DB = 10.0
RED_PM_DAYS = 3

TOP_BREACH_COUNT = 15


def period_of(ts: datetime) -> Tuple[str, date]:
    """Return ('day'|'night', period date). A night belongs to the date it began."""
    if DAY_START_HOUR <= ts.hour < NIGHT_START_HOUR:
        return "day", ts.date()
    if ts.hour >= NIGHT_START_HOUR:
        return "night", ts.date()
    return "night", ts.date() - timedelta(days=1)


def noise_limit(zone: str, ts: datetime) -> float:
    return NOISE_LIMITS[zone][period_of(ts)[0]]


def energy_average(values: Iterable[float]) -> Optional[float]:
    """Logarithmic (energy) mean of decibel values, i.e. the combined Leq."""
    items = list(values)
    if not items:
        return None
    return 10.0 * math.log10(sum(10.0 ** (v / 10.0) for v in items) / len(items))


def _mean(values: List[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def _round(value: Optional[float], digits: int = 1) -> Optional[float]:
    return None if value is None else round(value, digits)


def to_hourly(readings: List[Dict]) -> List[Dict]:
    """Collapse raw readings to one record per clock hour, rounded to 0.1."""
    buckets: Dict[datetime, Dict[str, List[float]]] = {}
    for row in readings:
        hour = datetime.fromisoformat(row["ts"]).replace(minute=0, second=0, microsecond=0)
        bucket = buckets.setdefault(hour, {"noise_leq_db": [], "pm25": [], "pm10": [], "no2": []})
        for key, values in bucket.items():
            if row.get(key) is not None:
                values.append(float(row[key]))
    return [
        {
            "ts": hour,
            "noise_leq_db": _round(energy_average(bucket["noise_leq_db"])),
            "pm25": _round(_mean(bucket["pm25"])),
            "pm10": _round(_mean(bucket["pm10"])),
            "no2": _round(_mean(bucket["no2"])),
        }
        for hour, bucket in sorted(buckets.items())
    ]


def noise_records(hourly: List[Dict], zone: str) -> List[Dict]:
    records = []
    for row in hourly:
        value = row["noise_leq_db"]
        if value is None:
            continue
        period, period_date = period_of(row["ts"])
        limit = NOISE_LIMITS[zone][period]
        margin = round(value - limit, 1)
        records.append(
            {
                "ts": row["ts"].isoformat(),
                "noise": value,
                "limit": limit,
                "period": period,
                "period_date": period_date.isoformat(),
                "margin": margin,
                "breach": margin > 0,
                "rule7": margin >= RULE7_MARGIN_DB,
            }
        )
    return records


def breach_runs(records: List[Dict]) -> List[Dict]:
    """Group consecutive breach hours inside the same day or night period."""
    runs: List[List[Dict]] = []
    previous: Optional[Dict] = None
    for record in records:
        if record["breach"]:
            contiguous = (
                previous is not None
                and previous["breach"]
                and previous["period"] == record["period"]
                and previous["period_date"] == record["period_date"]
                and datetime.fromisoformat(record["ts"])
                - datetime.fromisoformat(previous["ts"])
                == timedelta(hours=1)
            )
            if contiguous:
                runs[-1].append(record)
            else:
                runs.append([record])
        previous = record
    return [
        {
            "start": run[0]["ts"],
            "end": (datetime.fromisoformat(run[-1]["ts"]) + timedelta(hours=1)).isoformat(),
            "hours": len(run),
            "period": run[0]["period"],
            "limit": run[0]["limit"],
            "peak_db": max(r["noise"] for r in run),
            "leq_db": _round(energy_average(r["noise"] for r in run)),
            "max_margin_db": max(r["margin"] for r in run),
        }
        for run in runs
    ]


def period_summaries(records: List[Dict]) -> List[Dict]:
    """Whole day/night Leq against the limit, with a data coverage flag."""
    groups: Dict[Tuple[str, str], List[Dict]] = {}
    for record in records:
        groups.setdefault((record["period_date"], record["period"]), []).append(record)
    summaries = []
    for (period_date, period), items in sorted(groups.items()):
        leq = _round(energy_average(r["noise"] for r in items))
        limit = items[0]["limit"]
        complete = len(items) >= math.ceil(PERIOD_HOURS[period] * MIN_PERIOD_COVERAGE)
        summaries.append(
            {
                "period_date": period_date,
                "period": period,
                "hours": len(items),
                "expected_hours": PERIOD_HOURS[period],
                "complete": complete,
                "leq_db": leq,
                "limit": limit,
                "exceeds": complete and leq > limit,
                "breach_hours": sum(r["breach"] for r in items),
            }
        )
    return summaries


def noise_metrics(records: List[Dict], runs: List[Dict], periods: List[Dict]) -> Dict:
    day = [r for r in records if r["period"] == "day"]
    night = [r for r in records if r["period"] == "night"]
    breaches = [r for r in records if r["breach"]]
    day_breaches = [r for r in day if r["breach"]]
    night_breaches = [r for r in night if r["breach"]]
    peak = max(records, key=lambda r: r["noise"], default=None)
    return {
        "hours": len(records),
        "day_hours": len(day),
        "night_hours": len(night),
        "breach_hours": len(breaches),
        "day_breach_hours": len(day_breaches),
        "night_breach_hours": len(night_breaches),
        "breach_days": len({r["period_date"] for r in day_breaches}),
        "breach_nights": len({r["period_date"] for r in night_breaches}),
        "peak_db": peak["noise"] if peak else None,
        "peak_ts": peak["ts"] if peak else None,
        "day_peak_db": max((r["noise"] for r in day), default=None),
        "night_peak_db": max((r["noise"] for r in night), default=None),
        "avg_db": _round(energy_average(r["noise"] for r in records)),
        "day_leq": _round(energy_average(r["noise"] for r in day)),
        "night_leq": _round(energy_average(r["noise"] for r in night)),
        "max_margin_db": max((r["margin"] for r in breaches), default=0.0),
        "avg_margin_db": _round(_mean([r["margin"] for r in breaches])) or 0.0,
        "rule7_hours": sum(r["rule7"] for r in records),
        "longest_run_hours": max((run["hours"] for run in runs), default=0),
        "day_periods_assessed": sum(p["complete"] for p in periods if p["period"] == "day"),
        "day_periods_over": sum(p["exceeds"] for p in periods if p["period"] == "day"),
        "night_periods_assessed": sum(p["complete"] for p in periods if p["period"] == "night"),
        "night_periods_over": sum(p["exceeds"] for p in periods if p["period"] == "night"),
    }


def evaluate_pm(hourly: List[Dict]) -> Dict:
    """Calendar-day means against the NAAQS 24-hour limits."""
    result = {}
    for pollutant, limit in PM_LIMITS.items():
        by_date: Dict[date, List[float]] = {}
        for row in hourly:
            if row[pollutant] is not None:
                by_date.setdefault(row["ts"].date(), []).append(row[pollutant])
        days = []
        for day_date, values in sorted(by_date.items()):
            mean = round(sum(values) / len(values), 1)
            valid = len(values) >= MIN_HOURS_24H
            exceeds = valid and mean > limit
            days.append(
                {
                    "date": day_date.isoformat(),
                    "mean": mean,
                    "hours": len(values),
                    "valid": valid,
                    "exceeds": exceeds,
                    "margin": round(mean - limit, 1) if exceeds else 0.0,
                }
            )
        valid_days = [d for d in days if d["valid"]]
        peak = max(valid_days, key=lambda d: d["mean"], default=None)
        result[pollutant] = {
            "limit": limit,
            "days": days,
            "valid_days": len(valid_days),
            "exceed_days": sum(d["exceeds"] for d in days),
            "peak_mean": peak["mean"] if peak else None,
            "peak_date": peak["date"] if peak else None,
            "max_margin": max((d["margin"] for d in days), default=0.0),
        }
    return result


def classify(noise: Dict, pm: Dict) -> Tuple[str, List[str]]:
    """RED / AMBER / GREEN / NO_DATA badge plus the reasons behind it."""
    pm_valid = sum(pm[p]["valid_days"] for p in pm)
    if not noise["hours"] and not pm_valid:
        return "NO_DATA", ["Not enough readings to evaluate"]
    red: List[str] = []
    amber: List[str] = []
    if noise["breach_hours"]:
        share = noise["breach_hours"] / noise["hours"]
        text = f"{noise['breach_hours']} noise breach hours ({share:.0%} of hours)"
        (red if share >= RED_BREACH_SHARE else amber).append(text)
        if noise["max_margin_db"] >= RED_MARGIN_DB:
            red.append(f"Noise up to {noise['max_margin_db']:.1f} dB over the limit")
    for pollutant, label in (("pm25", "PM2.5"), ("pm10", "PM10")):
        days = pm[pollutant]["exceed_days"]
        if days:
            text = f"{label} over the 24-hour limit on {days} day(s)"
            (red if days >= RED_PM_DAYS else amber).append(text)
    if red:
        return "RED", red + amber
    if amber:
        return "AMBER", amber
    return "GREEN", ["No exceedance in the evaluated data"]


def evaluate_station(station: Dict, readings: List[Dict]) -> Dict:
    """Full evaluation of one station. Everything returned is JSON serialisable."""
    zone = station["zone"]
    hourly = to_hourly(readings)
    records = noise_records(hourly, zone)
    runs = breach_runs(records)
    periods = period_summaries(records)
    noise = noise_metrics(records, runs, periods)
    pm = evaluate_pm(hourly)
    status, reasons = classify(noise, pm)

    provenances = {r["provenance"] for r in readings}
    if not provenances:
        provenance = "none"
    else:
        provenance = "synthetic" if "synthetic" in provenances else "uploaded"

    digest = hashlib.sha256()
    digest.update(f"{station['station_id']}|{zone}".encode("utf-8"))
    for row in readings:
        digest.update(
            "|".join(
                str(row.get(k)) for k in ("ts", "noise_leq_db", "pm25", "pm10", "no2")
            ).encode("utf-8")
        )

    window = {
        "start": hourly[0]["ts"].isoformat() if hourly else None,
        "end": (hourly[-1]["ts"] + timedelta(hours=1)).isoformat() if hourly else None,
        "hours_with_data": len(hourly),
    }
    top = sorted((r for r in records if r["breach"]), key=lambda r: (-r["margin"], r["ts"]))
    return {
        "station": dict(station),
        "provenance": provenance,
        "source_files": sorted({r["source_file"] for r in readings}),
        "window": window,
        "limits": dict(NOISE_LIMITS[zone]),
        "noise": noise,
        "records": records,
        "episodes": [run for run in runs if run["hours"] >= SUSTAINED_MIN_HOURS],
        "periods": periods,
        "top_breaches": top[:TOP_BREACH_COUNT],
        "pm": pm,
        "no2_avg": _round(_mean([h["no2"] for h in hourly if h["no2"] is not None])),
        "status": status,
        "status_reasons": reasons,
        "fingerprint": digest.hexdigest()[:16],
    }


def ward_summary(evaluations: List[Dict]) -> List[Dict]:
    """Total breach hours per ward (stations in the same ward are added together)."""
    wards: Dict[Tuple[int, str], Dict] = {}
    for item in evaluations:
        station = item["station"]
        key = (station["ward_no"], station["ward_name"])
        ward = wards.setdefault(
            key,
            {
                "ward_no": key[0],
                "ward_name": key[1],
                "stations": [],
                "breach_hours": 0,
                "day_breach_hours": 0,
                "night_breach_hours": 0,
                "peak_db": None,
                "max_margin_db": 0.0,
            },
        )
        noise = item["noise"]
        ward["stations"].append(station["station_id"])
        for field in ("breach_hours", "day_breach_hours", "night_breach_hours"):
            ward[field] += noise[field]
        ward["max_margin_db"] = max(ward["max_margin_db"], noise["max_margin_db"])
        if noise["peak_db"] is not None:
            ward["peak_db"] = max(ward["peak_db"] or noise["peak_db"], noise["peak_db"])
    return sorted(wards.values(), key=lambda w: w["ward_no"])
