"""FastAPI service: dashboard, station results, PDF dossiers and log uploads."""
from contextlib import asynccontextmanager
from typing import Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, config, db, engine, loader, pdf_generator


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    loader.seed_sample_logs_if_empty()
    yield


app = FastAPI(
    title="KSPCB-to-BBMP Noise & Air Quality Grievance Pipeline",
    version=__version__,
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")


def _evaluate(station_id: str) -> Dict:
    with db.connect() as conn:
        station = db.get_station(conn, station_id)
        if station is None:
            raise HTTPException(404, f"Unknown station '{station_id[:32]}'")
        readings = db.fetch_readings(conn, station["station_id"])
    return engine.evaluate_station(station, readings)


@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    return FileResponse(config.STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> Dict:
    with db.connect() as conn:
        return {
            "status": "ok",
            "stations": len(db.list_stations(conn)),
            "readings": db.count_readings(conn),
        }


@app.get("/api/stations")
def stations() -> Dict:
    items = []
    with db.connect() as conn:
        for station in db.list_stations(conn):
            result = engine.evaluate_station(
                station, db.fetch_readings(conn, station["station_id"])
            )
            noise = result["noise"]
            items.append(
                {
                    **station,
                    "status": result["status"],
                    "status_reasons": result["status_reasons"],
                    "provenance": result["provenance"],
                    "hours": result["window"]["hours_with_data"],
                    "breach_hours": noise["breach_hours"],
                    "night_breach_hours": noise["night_breach_hours"],
                    "peak_db": noise["peak_db"],
                }
            )
    return {"stations": items}


@app.get("/api/stations/{station_id}")
def station_detail(station_id: str) -> Dict:
    result = _evaluate(station_id)
    if result["window"]["start"]:
        result["summary"] = pdf_generator.plain_language_summary(result)
    else:
        text = f"No readings are loaded for {result['station']['name']} yet."
        result["summary"] = {
            "headline": text,
            "points": [text],
            "facts": [],
            "requests": [],
            "has_breach": False,
            "complaint_text": text,
        }
    return result


@app.get("/api/grievance-pdf/{station_id}")
def grievance_pdf(station_id: str) -> FileResponse:
    result = _evaluate(station_id)
    try:
        path = pdf_generator.generate_dossier(result)
    except pdf_generator.NoDataError as exc:
        raise HTTPException(409, str(exc)) from None
    return FileResponse(path, media_type="application/pdf", filename=path.name)


@app.post("/api/upload-logs")
def upload_logs(
    files: List[UploadFile] = File(...),
    station_id: Optional[str] = Form(None),
) -> JSONResponse:
    """Parse one or more CSV/JSON station logs into SQLite.

    `station_id` is only used for rows that name no station.
    """
    if len(files) > config.MAX_FILES_PER_UPLOAD:
        raise HTTPException(413, f"Upload at most {config.MAX_FILES_PER_UPLOAD} files at once")
    payloads = []
    for upload in files:
        content = upload.file.read(config.MAX_UPLOAD_BYTES + 1)
        if len(content) > config.MAX_UPLOAD_BYTES:
            limit_mb = config.MAX_UPLOAD_BYTES // (1024 * 1024)
            raise HTTPException(413, f"{upload.filename}: file is larger than {limit_mb} MB")
        payloads.append((upload.filename or "upload", content))
    reports = [
        loader.ingest_bytes(content, name, default_station_id=station_id or None).to_dict()
        for name, content in payloads
    ]
    accepted = sum(report["accepted"] for report in reports)
    return JSONResponse(
        {"total_accepted": accepted, "results": reports},
        status_code=200 if accepted else 400,
    )
