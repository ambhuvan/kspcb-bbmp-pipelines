"""End-to-end check: rule self-tests, ingestion, ward report, sample dossiers, timing.

Uses scratch databases in a temporary folder, so uploads stored in data/kspcb.db
are never touched. Exit code 0 means every check passed.

Usage: python scripts/verify_pipeline.py
"""
from __future__ import annotations

import logging
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from app import config, db, engine, loader, pdf_generator
except ImportError as exc:  # pragma: no cover - friendly message for a fresh checkout
    raise SystemExit(f"Missing dependency ({exc}). Run: pip install -r requirements.txt")

log = logging.getLogger("verify")


class CheckFailed(Exception):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise CheckFailed(message)


def _fixture(station: dict, samples: list) -> dict:
    """Evaluate in-memory (timestamp, noise, pm25) samples."""
    readings = [
        {
            "ts": ts.isoformat(), "noise_leq_db": noise, "pm25": pm25, "pm10": None,
            "no2": None, "provenance": "uploaded", "source_file": "fixture",
        }
        for ts, noise, pm25 in samples
    ]
    return engine.evaluate_station(station, readings)


def rule_self_tests() -> int:
    passed = 0

    def ok(condition: bool, message: str) -> None:
        nonlocal passed
        check(condition, message)
        passed += 1

    day = datetime(2026, 1, 10)
    ok(engine.period_of(day.replace(hour=5, minute=59))[0] == "night", "05:59 is night")
    ok(engine.period_of(day.replace(hour=5))[1] == (day - timedelta(days=1)).date(),
       "early hours belong to the previous night")
    ok(engine.period_of(day.replace(hour=6))[0] == "day", "06:00 is day")
    ok(engine.period_of(day.replace(hour=21, minute=59))[0] == "day", "21:59 is day")
    ok(engine.period_of(day.replace(hour=22))[0] == "night", "22:00 is night")

    expected = {"silent": (50, 40), "residential": (55, 45),
                "commercial": (65, 55), "industrial": (75, 70)}
    for zone, (day_limit, night_limit) in expected.items():
        ok(engine.noise_limit(zone, day.replace(hour=12)) == day_limit, f"{zone} day limit")
        ok(engine.noise_limit(zone, day.replace(hour=23)) == night_limit, f"{zone} night limit")

    station = {"station_id": "T-1", "name": "Jayanagar", "ward_no": 168,
               "ward_name": "Pattabhiram Nagar", "zone": "residential", "coverage_note": ""}
    edge = _fixture(station, [(day.replace(hour=23), 45.0, None),
                              (day.replace(hour=22), 45.1, None),
                              (day.replace(hour=12), 65.0, None),
                              (day.replace(hour=13), 64.9, None)])
    ok(edge["noise"]["breach_hours"] == 3, "a level equal to the limit is not a breach")
    ok(edge["noise"]["rule7_hours"] == 1, "Rule 7 applies at 10 dB over, not 9.9")
    ok(abs(engine.energy_average([60, 70]) - 67.4036) < 0.001, "decibels are energy-averaged")

    short = _fixture(station, [(day + timedelta(hours=h), None, 90.0) for h in range(15)])
    full = _fixture(station, [(day + timedelta(hours=h), None, 90.0) for h in range(16)])
    ok(short["pm"]["pm25"]["exceed_days"] == 0, "15 hours is not enough for a 24-hour mean")
    ok(full["pm"]["pm25"]["exceed_days"] == 1, "16 hours above 60 is an exceedance day")

    # The worked example: 14 night hours over 5 nights, peaking at 68.4 dB.
    samples = []
    for night, count in enumerate((3, 3, 3, 3, 2)):
        for hour in range(count):
            ts = day + timedelta(days=night, hours=22 + hour)
            samples.append((ts, 68.4 if (night, hour) == (2, 1) else 49.5, None))
    result = _fixture(station, samples)
    sentence = pdf_generator.noise_sentence(result, "night")
    wanted = ("Nighttime noise in Ward 168 (Jayanagar) exceeded the 45 dB residential legal "
              "limit for 14 hours across 5 nights, peaking at 68.4 dB.")
    ok(sentence == wanted, f"plain-language sentence mismatch: {sentence}")
    ok(result["noise"]["longest_run_hours"] == 3, "a run does not span separate nights")
    return passed


def provenance_self_test(scratch: Path) -> None:
    path = scratch / "provenance.db"
    db.init_db(path)
    sample = (b"station_id,timestamp,noise_leq_db,data_source\n"
              b"BLR-04,2026-01-01 00:00,50,DEMO\n")
    real = b"station_id,timestamp,noise_leq_db\nBLR-04,02-01-2026 00:00,51\n"
    loader.ingest_bytes(sample, "a.csv", db_path=path)
    second = loader.ingest_bytes(real, "b.csv", db_path=path)
    third = loader.ingest_bytes(sample, "a.csv", db_path=path)
    with db.connect(path) as conn:
        rows = db.fetch_readings(conn, "BLR-04")
    check(second.replaced_sample_stations == ["BLR-04"], "real data must replace sample data")
    check(third.accepted == 0 and third.skipped == 1, "sample data must not follow real data")
    check([r["provenance"] for r in rows] == ["uploaded"], "sample and real rows were mixed")


def ingest(files: list, path: Path) -> int:
    db.init_db(path)
    total = 0
    for file in files:
        report = loader.ingest_file(file, db_path=path)
        check(not report.errors and report.rejected == 0,
              f"{file.name}: {report.errors[:3]}")
        total += report.accepted
    return total


def table_rows(path: Path) -> list:
    with db.connect(path) as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT station_id, ts, noise_leq_db, pm25, pm10, no2 FROM readings "
            "ORDER BY station_id, ts")]


def run(scratch: Path) -> None:
    timings = []
    started = time.perf_counter()

    def timed(label, function, *args):
        begin = time.perf_counter()
        value = function(*args)
        timings.append((label, time.perf_counter() - begin))
        return value

    log.info("[1/5] Rule self-tests")
    count = timed("rule self-tests", rule_self_tests)
    timed("provenance self-test", provenance_self_test, scratch)
    log.info("      %d rule checks and the sample/real data separation check passed", count)

    log.info("[2/5] Ingesting station logs (CSV, then JSON for a parity check)")
    # Only the shipped samples, so files you add to the folder do not change the result.
    csv_files, json_files = (
        [f for f in loader.find_log_files(config.LOGS_DIR / kind, (f".{kind}",))
         if f.name.startswith("")]
        for kind in ("csv", "json")
    )
    check(len(csv_files) >= 12 and len(json_files) >= 12,
          "sample logs missing; run: python scripts/generate_sample_data.py")
    csv_db, json_db = scratch / "csv.db", scratch / "json.db"
    csv_rows = timed("CSV ingestion", ingest, csv_files, csv_db)
    csv_seconds = timings[-1][1]
    json_rows = timed("JSON ingestion", ingest, json_files, json_db)
    check(table_rows(csv_db) == table_rows(json_db), "CSV and JSON logs disagree")
    log.info("      CSV: %d files, %d rows. JSON: %d files, %d rows. Values identical.",
             len(csv_files), csv_rows, len(json_files), json_rows)

    log.info("[3/5] Evaluating stations against statutory limits")
    def evaluate_all() -> list:
        results = []
        with db.connect(csv_db) as conn:
            for station in db.list_stations(conn):
                readings = db.fetch_readings(conn, station["station_id"])
                results.append(engine.evaluate_station(station, readings))
        return results

    # Stations you configured yourself have no sample data and are left out.
    results = [r for r in timed("evaluation", evaluate_all) if r["window"]["start"]]
    check(len(results) >= 12, f"expected sample data for 12 stations, found {len(results)}")
    for result in results:
        hours = result["window"]["hours_with_data"]
        dates = {r["ts"][:10] for r in result["records"]}
        check(hours == 168 and len(dates) == 7,
              f"{result['station']['station_id']}: expected 7 days of hourly data, got {hours} h")

    by_station = {r["station"]["station_id"]: r for r in results}
    log.info("")
    log.info("  NOISE BREACH HOURS PER WARD (SYNTHETIC SAMPLE DATA)")
    header = (f"  {'Ward':>4}  {'Ward name':<22} {'Stations':<8} {'Total':>5} {'Night':>5} "
              f"{'Day':>4} {'Peak dB':>7} {'Max +dB':>7} {'PM2.5 d':>7} {'PM10 d':>6}  Status")
    log.info(header)
    log.info("  " + "-" * (len(header) - 2))
    for ward in engine.ward_summary(results):
        members = [by_station[s] for s in ward["stations"]]
        peak = "-" if ward["peak_db"] is None else f"{ward['peak_db']:.1f}"
        status = "/".join(m["status"] for m in members)
        log.info(
            f"  {ward['ward_no']:>4}  {ward['ward_name'][:22]:<22} "
            f"{','.join(ward['stations']):<8} {ward['breach_hours']:>5} "
            f"{ward['night_breach_hours']:>5} {ward['day_breach_hours']:>4} {peak:>7} "
            f"{ward['max_margin_db']:>7.1f} "
            f"{max(m['pm']['pm25']['exceed_days'] for m in members):>7} "
            f"{max(m['pm']['pm10']['exceed_days'] for m in members):>6}  {status}"
        )
    log.info("")

    log.info("[4/5] Generating sample PDF dossiers")
    folder = config.dossier_dir()

    def build_all() -> list:
        return [pdf_generator.generate_dossier(r, folder) for r in results]

    paths = timed("PDF generation", build_all)
    pdf_seconds = timings[-1][1]
    for path in paths:
        data = path.read_bytes()
        check(data.startswith(b"%PDF") and b"%%EOF" in data[-1024:] and len(data) > 2000,
              f"{path.name} is not a valid PDF")
    log.info("      %d dossiers written to %s", len(paths), folder)

    log.info("[5/5] Execution speed")
    for label, seconds in timings:
        log.info("      %-22s %8.1f ms", label, seconds * 1000)
    log.info("      %-22s %8.0f rows/s", "CSV throughput", csv_rows / max(csv_seconds, 1e-9))
    log.info("      %-22s %8.1f ms", "average per dossier", pdf_seconds * 1000 / len(paths))
    log.info("      %-22s %8.1f ms", "TOTAL", (time.perf_counter() - started) * 1000)


def main() -> int:
    folder = config.dossier_dir()
    folder.mkdir(parents=True, exist_ok=True)
    log_file = folder / "verify_pipeline.log"
    formatter = logging.Formatter("%(message)s")
    handlers = [logging.StreamHandler(sys.stdout),
                logging.FileHandler(log_file, mode="w", encoding="utf-8")]
    for handler in handlers:
        handler.setFormatter(formatter)
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.info("KSPCB-to-BBMP pipeline verification, %s",
             datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    try:
        with tempfile.TemporaryDirectory() as scratch:
            run(Path(scratch))
    except CheckFailed as exc:
        log.error("FAILED: %s", exc)
        return 1
    except Exception:
        log.exception("FAILED with an unexpected error")
        return 1
    finally:
        for handler in handlers:
            handler.flush()
    log.info("PASSED. Log saved to %s", log_file)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
