"""Paths and limits shared by the whole pipeline."""
from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = DATA_DIR / "recorded_logs"
STATIONS_FILE = DATA_DIR / "stations.json"
STATIC_DIR = PROJECT_ROOT / "static"

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_ROWS_PER_FILE = 200_000
MAX_FILES_PER_UPLOAD = 24


def db_path() -> Path:
    """SQLite file location. Override with the KSPCB_DB_PATH environment variable."""
    return Path(os.environ.get("KSPCB_DB_PATH") or DATA_DIR / "kspcb.db")


def dossier_dir() -> Path:
    """Folder for generated PDFs. Override with KSPCB_DOSSIER_DIR."""
    return Path(os.environ.get("KSPCB_DOSSIER_DIR") or PROJECT_ROOT / "generated_dossiers")
