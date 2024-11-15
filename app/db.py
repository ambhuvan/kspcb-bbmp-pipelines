"""SQLite storage. Every call site opens a short-lived connection."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
    station_id       TEXT PRIMARY KEY COLLATE NOCASE,
    name             TEXT NOT NULL,
    ward_no          INTEGER NOT NULL,
    ward_name        TEXT NOT NULL,
    zone             TEXT NOT NULL
                     CHECK (zone IN ('silent', 'residential', 'commercial', 'industrial')),
    area_description TEXT NOT NULL DEFAULT '',
    coverage_note    TEXT NOT NULL DEFAULT '',
    sort_order       INTEGER NOT NULL DEFAULT 1000
);

CREATE TABLE IF NOT EXISTS readings (
    station_id   TEXT NOT NULL COLLATE NOCASE REFERENCES stations (station_id),
    ts           TEXT NOT NULL,
    noise_leq_db REAL,
    pm25         REAL,
    pm10         REAL,
    no2          REAL,
    provenance   TEXT NOT NULL CHECK (provenance IN ('synthetic', 'uploaded')),
    source_file  TEXT NOT NULL,
    ingested_at  TEXT NOT NULL,
    PRIMARY KEY (station_id, ts)
);
"""

STATION_FIELDS = (
    "station_id",
    "name",
    "ward_no",
    "ward_name",
    "zone",
    "area_description",
    "coverage_note",
)


@contextmanager
def connect(path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    """Open a connection, commit on success, roll back on error, always close."""
    target = Path(path) if path else config.db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def load_station_config() -> List[Dict]:
    with open(config.STATIONS_FILE, "r", encoding="utf-8") as handle:
        return json.load(handle)["stations"]


def upsert_station(conn: sqlite3.Connection, station: Dict, sort_order: int = 1000) -> None:
    conn.execute(
        """
        INSERT INTO stations (station_id, name, ward_no, ward_name, zone,
                              area_description, coverage_note, sort_order)
        VALUES (:station_id, :name, :ward_no, :ward_name, :zone,
                :area_description, :coverage_note, :sort_order)
        ON CONFLICT (station_id) DO UPDATE SET
            name = excluded.name,
            ward_no = excluded.ward_no,
            ward_name = excluded.ward_name,
            zone = excluded.zone,
            area_description = excluded.area_description,
            coverage_note = excluded.coverage_note,
            sort_order = excluded.sort_order
        """,
        {
            **{field: station.get(field, "") for field in STATION_FIELDS},
            "sort_order": sort_order,
        },
    )


def init_db(path: Optional[Path] = None) -> None:
    """Create tables and sync the configured stations (stations.json wins)."""
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        for order, station in enumerate(load_station_config()):
            upsert_station(conn, station, sort_order=order)


def list_stations(conn: sqlite3.Connection) -> List[Dict]:
    rows = conn.execute("SELECT * FROM stations ORDER BY sort_order, station_id").fetchall()
    return [dict(row) for row in rows]


def get_station(conn: sqlite3.Connection, station_id: str) -> Optional[Dict]:
    row = conn.execute(
        "SELECT * FROM stations WHERE station_id = ?", (station_id,)
    ).fetchone()
    return dict(row) if row else None


def fetch_readings(conn: sqlite3.Connection, station_id: str) -> List[Dict]:
    rows = conn.execute(
        "SELECT * FROM readings WHERE station_id = ? ORDER BY ts", (station_id,)
    ).fetchall()
    return [dict(row) for row in rows]


def count_readings(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
