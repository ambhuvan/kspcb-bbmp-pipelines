"""Parse multi-day station CSV/JSON logs and load them into SQLite.

Rules that protect the output:
  * Rows whose data_source mentions "synthetic" or "demo" are tagged "synthetic".
  * Synthetic and uploaded rows are never mixed for one station: uploaded data
    replaces the sample data, and sample data never overwrites uploaded data.
  * Station details already registered cannot be changed by an uploaded file.
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import config, db

IST = timezone(timedelta(hours=5, minutes=30))

ALIASES: Dict[str, Tuple[str, ...]] = {
    "station_id": ("station_id", "stationid", "station_code"),
    "station_name": ("station_name", "station", "name", "site", "site_name"),
    "timestamp": ("timestamp", "datetime", "date_time", "date_and_time", "ts", "from_date", "from"),
    "date": ("date",),
    "time": ("time", "hour"),
    "noise_leq_db": (
        "noise_leq_db", "noise_leq", "noise_db", "noise", "noise_level",
        "leq", "leq_db", "leq_dba", "laeq",
    ),
    "pm25": ("pm25", "pm2_5", "pm_25", "pm_2_5"),
    "pm10": ("pm10", "pm_10"),
    "no2": ("no2", "no_2"),
    "ward_no": ("ward_no", "ward_number", "ward"),
    "ward_name": ("ward_name",),
    "zone": ("zone", "zone_type", "area_type"),
    "data_source": ("data_source", "provenance"),
}

VALUE_RANGES = {
    "noise_leq_db": (20.0, 140.0),
    "pm25": (0.0, 2000.0),
    "pm10": (0.0, 2000.0),
    "no2": (0.0, 2000.0),
}

MISSING_TOKENS = {"", "na", "n/a", "nan", "null", "none", "-", "--"}
MARKERS = ("synthetic", "demo")
ZONE_SYNONYMS = {
    "silent": "silent",
    "silence": "silent",
    "silent zone": "silent",
    "silence zone": "silent",
    "institutional": "silent",
    "silent/institutional": "silent",
    "residential": "residential",
    "commercial": "commercial",
    "industrial": "industrial",
}
DAY_FIRST_FORMATS = (
    "%d-%m-%Y %H:%M",
    "%d-%m-%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d/%m/%Y %H:%M:%S",
)
STATION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class LogParseError(ValueError):
    """The file as a whole cannot be read."""


@dataclass
class IngestReport:
    file: str
    accepted: int = 0
    rejected: int = 0
    skipped: int = 0
    stations: Dict[str, int] = field(default_factory=dict)
    new_stations: List[str] = field(default_factory=list)
    replaced_sample_stations: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def add_error(self, message: str) -> None:
        if len(self.errors) < 20:
            self.errors.append(message)

    def to_dict(self) -> Dict:
        return asdict(self)


def normalise_key(key: object) -> str:
    """'PM2.5 (ug/m3)' -> 'pm2_5', 'Leq dB(A)' -> 'leq_db'."""
    text = str(key).replace("﻿", "").strip().lower()
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", text)
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def canonicalise(row: Dict) -> Dict:
    """Map a raw row to canonical column names; the first non-empty alias wins."""
    by_key: Dict[str, object] = {}
    for key, value in row.items():
        if key is None:
            continue
        cleaned = normalise_key(key)
        if cleaned not in by_key or by_key[cleaned] in (None, ""):
            by_key[cleaned] = value
    result: Dict[str, object] = {}
    for canonical, names in ALIASES.items():
        for name in names:
            value = by_key.get(name)
            if value is not None and str(value).strip() != "":
                result[canonical] = value
                break
    return result


def parse_timestamp(value: object) -> datetime:
    """Return a naive IST datetime. Slash/dash dates are read day-first."""
    text = str(value).strip() if value is not None else ""
    if not text:
        raise ValueError("missing timestamp")
    parsed: Optional[datetime] = None
    if re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", text):
        candidate = re.sub(r"[Zz]$", "+00:00", text)
        candidate = re.sub(r"(T| )(.*)([+-]\d{2})(\d{2})$", r"\1\2\3:\4", candidate)
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            parsed = None
    if parsed is None:
        for pattern in DAY_FIRST_FORMATS:
            try:
                parsed = datetime.strptime(text, pattern)
                break
            except ValueError:
                continue
    if parsed is None:
        raise ValueError(f"unrecognised timestamp '{text[:40]}' (a date and a time are required)")
    if not 2000 <= parsed.year <= 2100:
        raise ValueError(f"timestamp year {parsed.year} is out of range")
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(IST).replace(tzinfo=None)
    return parsed.replace(microsecond=0)


def parse_value(raw: object, name: str) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{name} must be a number")
    if isinstance(raw, str) and raw.strip().lower() in MISSING_TOKENS:
        return None
    try:
        number = float(raw)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} is not a number: '{str(raw)[:20]}'") from None
    if math.isnan(number):
        return None
    low, high = VALUE_RANGES[name]
    if not low <= number <= high:
        raise ValueError(f"{name}={number:g} is outside the valid range {low:g}-{high:g}")
    return number


def parse_zone(text: object) -> str:
    key = re.sub(r"\s+", " ", str(text).strip().lower())
    if key not in ZONE_SYNONYMS:
        raise ValueError(
            f"zone '{str(text)[:30]}' must be one of silent, residential, commercial, industrial"
        )
    return ZONE_SYNONYMS[key]


def _decode(content: bytes) -> str:
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("cp1252", errors="replace")


def read_rows(content: bytes, filename: str) -> List[Tuple[int, Dict]]:
    """Return (line_or_item_number, raw_row) pairs from a CSV or JSON file."""
    suffix = Path(filename).suffix.lower()
    if suffix == ".csv":
        text = _decode(content)
        if "\x00" in text:
            raise LogParseError("file looks binary or UTF-16 encoded; save it as UTF-8 CSV")
        first_line = text.split("\n", 1)[0]
        delimiter = max((",", ";", "\t"), key=first_line.count)
        reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
        if not reader.fieldnames:
            raise LogParseError("CSV file is empty")
        rows = []
        try:
            for row in reader:
                rows.append((reader.line_num, row))
                if len(rows) > config.MAX_ROWS_PER_FILE:
                    raise LogParseError(f"more than {config.MAX_ROWS_PER_FILE} rows")
        except csv.Error as exc:
            raise LogParseError(f"malformed CSV: {exc}") from None
        return rows

    if suffix == ".json":
        try:
            document = json.loads(_decode(content))
        except (ValueError, RecursionError) as exc:  # includes JSONDecodeError
            raise LogParseError(f"invalid JSON: {exc}") from None
        shared: Dict = {}
        if isinstance(document, dict):
            readings = document.get("readings", document.get("data"))
            station = document.get("station")
            if isinstance(station, dict):
                shared.update(station)
            elif isinstance(station, str):
                shared["station_name"] = station
            for key in ("station_id", "station_name", "ward_no", "ward_name", "zone", "data_source"):
                if key in document:
                    shared[key] = document[key]
        else:
            readings = document
        if not isinstance(readings, list):
            raise LogParseError("JSON must be a list of rows, or an object with a 'readings' list")
        if len(readings) > config.MAX_ROWS_PER_FILE:
            raise LogParseError(f"more than {config.MAX_ROWS_PER_FILE} rows")
        return [
            (number, {**shared, **item} if isinstance(item, dict) else {"__invalid__": True})
            for number, item in enumerate(readings, start=1)
        ]

    raise LogParseError("only .csv and .json files are supported")


class _StationResolver:
    """Match rows to registered stations, or register new ones from row metadata."""

    def __init__(self, stations: List[Dict], default_station_id: Optional[str]) -> None:
        self.by_id = {s["station_id"].lower(): s for s in stations}
        self.by_name = {s["name"].lower(): s for s in stations}
        self.new: Dict[str, Dict] = {}
        self.default = (default_station_id or "").strip()
        if self.default and self.default.lower() not in self.by_id:
            raise LogParseError(f"unknown station '{self.default[:32]}' selected for this upload")

    def resolve(self, row: Dict) -> str:
        sid = str(row.get("station_id", "")).strip()
        name = str(row.get("station_name", "")).strip()
        if sid and sid.lower() in self.by_id:
            return self.by_id[sid.lower()]["station_id"]
        if not sid and name:
            # A "station" column may hold either the name or the ID.
            known = self.by_name.get(name.lower()) or self.by_id.get(name.lower())
            if known:
                return known["station_id"]
        if not sid and not name:
            if self.default:
                return self.by_id[self.default.lower()]["station_id"]
            raise ValueError("no station_id or station_name; add the column or pick a station")
        return self._register(sid, name, row)

    def _register(self, sid: str, name: str, row: Dict) -> str:
        label = sid or name
        missing = [k for k in ("ward_no", "ward_name", "zone") if k not in row]
        if not name:
            missing.insert(0, "station_name")
        if missing:
            raise ValueError(
                f"unknown station '{label[:40]}'; to register it add columns: {', '.join(missing)}"
            )
        if not sid:
            slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").upper()[:24]
            if not slug:
                raise ValueError("new station needs a station_id (letters, digits, - or _)")
            sid = f"UPL-{slug}"
            if sid.lower() in self.by_id:
                raise ValueError(f"station id '{sid}' already exists; provide a unique station_id")
        if not STATION_ID_PATTERN.match(sid):
            raise ValueError("station_id may only contain letters, digits, '-' and '_' (max 32)")
        try:
            ward_no = int(str(row["ward_no"]).strip())
        except ValueError:
            raise ValueError(f"ward_no '{str(row['ward_no'])[:10]}' is not a whole number") from None
        if not 1 <= ward_no <= 999:
            raise ValueError("ward_no must be between 1 and 999")
        station = {
            "station_id": sid,
            "name": name[:80],
            "ward_no": ward_no,
            "ward_name": str(row["ward_name"]).strip()[:80],
            "zone": parse_zone(row["zone"]),
            "area_description": "Added by upload",
            "coverage_note": "Registered from an uploaded file; details not verified.",
        }
        self.by_id[sid.lower()] = station
        self.by_name[station["name"].lower()] = station
        self.new[sid] = station
        return sid


def _clean_filename(filename: str) -> str:
    base = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if ch.isprintable()).strip()
    return base[-120:] or "upload"


def ingest_bytes(
    content: bytes,
    filename: str,
    default_station_id: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> IngestReport:
    """Parse one file and write its valid rows in a single transaction."""
    name = _clean_filename(filename)
    report = IngestReport(file=name)
    try:
        raw_rows = read_rows(content, name)
        with db.connect(db_path) as conn:
            resolver = _StationResolver(db.list_stations(conn), default_station_id)
    except LogParseError as exc:
        report.add_error(str(exc))
        return report

    batch: Dict[Tuple[str, str], Dict] = {}
    duplicates = 0
    for number, raw in raw_rows:
        if raw.get("__invalid__"):
            report.rejected += 1
            report.add_error(f"row {number}: not a JSON object")
            continue
        row = canonicalise(raw)
        try:
            stamp = row.get("timestamp")
            if stamp is None and "date" in row and "time" in row:
                stamp = f"{str(row['date']).strip()} {str(row['time']).strip()}"
            ts = parse_timestamp(stamp)
            values = {key: parse_value(row.get(key), key) for key in VALUE_RANGES}
            if all(v is None for v in values.values()):
                report.skipped += 1
                continue
            station_id = resolver.resolve(row)
        except ValueError as exc:
            report.rejected += 1
            report.add_error(f"row {number}: {exc}")
            continue
        marker = str(row.get("data_source", "")).lower()
        synthetic = name.lower().startswith("synthetic") or any(
            word in marker for word in MARKERS
        )
        key = (station_id, ts.isoformat())
        if key in batch:
            duplicates += 1
            for field_name, value in values.items():
                if value is None:
                    values[field_name] = batch[key][field_name]
            synthetic = synthetic or batch[key]["provenance"] == "synthetic"
        batch[key] = {
            "station_id": station_id,
            "ts": key[1],
            **values,
            "provenance": "synthetic" if synthetic else "uploaded",
            "source_file": name,
        }
    if duplicates:
        report.warnings.append(f"{duplicates} duplicate timestamp(s); later rows took priority")
    if report.skipped:
        report.warnings.append(f"{report.skipped} row(s) with no readings were skipped")
    if not batch:
        if not report.errors:
            report.add_error("no readings found in the file")
        return report

    _write_batch(list(batch.values()), resolver, report, db_path)
    return report


def _write_batch(
    rows: List[Dict],
    resolver: _StationResolver,
    report: IngestReport,
    db_path: Optional[Path],
) -> None:
    ingested_at = datetime.now(IST).replace(tzinfo=None, microsecond=0).isoformat()
    grouped: Dict[str, List[Dict]] = {}
    for row in rows:
        grouped.setdefault(row["station_id"], []).append(row)

    with db.connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for station_id, station_rows in grouped.items():
            real_rows = [r for r in station_rows if r["provenance"] == "uploaded"]
            has_real_stored = conn.execute(
                "SELECT 1 FROM readings WHERE station_id = ? AND provenance = 'uploaded' LIMIT 1",
                (station_id,),
            ).fetchone()
            if real_rows or has_real_stored:
                dropped = len(station_rows) - len(real_rows)
                if dropped:
                    report.skipped += dropped
                    report.warnings.append(
                        f"{station_id}: {dropped} sample row(s) skipped because real data exists"
                    )
                station_rows = real_rows
            if not station_rows:
                continue
            if station_id in resolver.new and db.get_station(conn, station_id) is None:
                db.upsert_station(conn, resolver.new[station_id])
                report.new_stations.append(station_id)
            if real_rows:
                removed = conn.execute(
                    "DELETE FROM readings WHERE station_id = ? AND provenance = 'synthetic'",
                    (station_id,),
                ).rowcount
                if removed:
                    report.replaced_sample_stations.append(station_id)
            conn.executemany(
                """
                INSERT INTO readings (station_id, ts, noise_leq_db, pm25, pm10, no2,
                                      provenance, source_file, ingested_at)
                VALUES (:station_id, :ts, :noise_leq_db, :pm25, :pm10, :no2,
                        :provenance, :source_file, :ingested_at)
                ON CONFLICT (station_id, ts) DO UPDATE SET
                    noise_leq_db = COALESCE(excluded.noise_leq_db, readings.noise_leq_db),
                    pm25 = COALESCE(excluded.pm25, readings.pm25),
                    pm10 = COALESCE(excluded.pm10, readings.pm10),
                    no2 = COALESCE(excluded.no2, readings.no2),
                    provenance = excluded.provenance,
                    source_file = excluded.source_file,
                    ingested_at = excluded.ingested_at
                """,
                [{**r, "ingested_at": ingested_at} for r in station_rows],
            )
            report.stations[station_id] = len(station_rows)
            report.accepted += len(station_rows)


def ingest_file(path: Path, db_path: Optional[Path] = None) -> IngestReport:
    path = Path(path)
    return ingest_bytes(path.read_bytes(), path.name, db_path=db_path)


def find_log_files(directory: Path, suffixes: Tuple[str, ...] = (".csv", ".json")) -> List[Path]:
    return sorted(
        p for p in Path(directory).rglob("*") if p.is_file() and p.suffix.lower() in suffixes
    )


def seed_sample_logs_if_empty(db_path: Optional[Path] = None) -> List[IngestReport]:
    """Load everything under data/recorded_logs when the database has no readings."""
    with db.connect(db_path) as conn:
        if db.count_readings(conn):
            return []
    return [ingest_file(path, db_path=db_path) for path in find_log_files(config.LOGS_DIR)]
