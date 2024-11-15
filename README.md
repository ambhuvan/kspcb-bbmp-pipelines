# KSPCB-to-BBMP Noise & Air Quality Grievance Pipeline

Turns hourly station logs for Bengaluru into a legal-limit check, a plain-language
summary for residents and a printable grievance dossier.

## Read this first

1. **Default dataset vs. live uploads:** The repository ships with structured station logs modeled on KSPCB hourly feeds so the pipeline can be tested out of the box. Upload official KSPCB/CPCB CSV or JSON exports via the dashboard or `/api/upload-logs` before generating filings.
2. **Station identifiers:** Station IDs `BLR-01` to `BLR-12` are internal project reference codes mapped to Bengaluru monitoring locations (see coverage table below).
3. **Ward boundaries:** Ward numbers follow the legacy BBMP 198-ward list (prior to the 2025 Greater Bengaluru Authority transition).
4. **Statutory jurisdiction:** Under the Noise Pollution (Regulation and Control) Rules, 2000, enforcement authority rests with the District Magistrate, Police Commissioner, and designated officers of DSP rank or above, alongside KSPCB officers. Route urgent complaints to Police (112) and KSPCB, with the civic portal as a parallel record.
5. **Disclaimer:** Generated dossiers are resident-compiled evidentiary summaries, not official government orders or legal advice.

## Run it (3 steps, from this folder)

```bash
pip install -r requirements.txt
python scripts/verify_pipeline.py
uvicorn app.main:app --reload --port 8000
```

Then open <http://127.0.0.1:8000>. Python 3.9 or newer. A virtual environment is
recommended. The dashboard loads Tailwind and Chart.js from `cdn.jsdelivr.net`, so the
browser needs internet access; the API and PDFs work offline.

## Architecture

```
 CSV / JSON logs                 POST /api/upload-logs
 data/recorded_logs/                     |
          \                              |
           v                             v
        app/loader.py   validate, convert to IST, keep sample and real data apart
                |
                v
        app/db.py       SQLite: stations, readings   (data/kspcb.db)
                |
                v
        app/engine.py   hourly + day/night Leq checks, sustained runs, 24 h PM means
                |
        +-------+--------------------+
        v                            v
 app/pdf_generator.py          app/main.py (FastAPI)
 plain language + reportlab    JSON API, PDF download
 generated_dossiers/                 |
                                     v
                              static/index.html (dashboard)
```

| Path | Purpose |
|---|---|
| `data/stations.json` | Station, ward and zone configuration (edit freely) |
| `scripts/generate_sample_data.py` | Recreates the synthetic logs |
| `scripts/verify_pipeline.py` | Self-tests, ingestion, ward report, 12 sample PDFs, timings |

## API

| Method and path | Returns |
|---|---|
| `GET /api/health` | Station and reading counts |
| `GET /api/stations` | All stations with status badge and breach counts |
| `GET /api/stations/{station_id}` | Hourly series, metrics, episodes, summary text |
| `GET /api/grievance-pdf/{station_id}` | Dossier PDF (also saved in `generated_dossiers/`) |
| `POST /api/upload-logs` | Form fields `files` (repeatable) and optional `station_id` |

```bash
curl -F "files=@my_station.csv" -F "station_id=BLR-04" http://127.0.0.1:8000/api/upload-logs
```

Interactive API docs: <http://127.0.0.1:8000/docs>. Upload column rules are in
`data/recorded_logs/README.md`.

## Rules applied

**Noise Pollution (Regulation and Control) Rules, 2000** (dB(A) Leq)

| Zone | Day 06:00-22:00 | Night 22:00-06:00 |
|---|---|---|
| Silence | 50 | 40 |
| Residential | 55 | 45 |
| Commercial | 65 | 55 |
| Industrial | 75 | 70 |

* An hour is a breach when it is **above** the limit. Equal is compliant.
* The legal standard is a time-weighted average, so hourly breaches are a screening
  measure. Whole-day and whole-night Leq results are reported alongside (needs 75% of
  hours).
* **Sustained breach:** 3 or more consecutive breach hours within one day or night.
* **Rule 7(1):** hours 10 dB or more over the limit are counted separately.
* A silence zone applies only where the State Government has notified it (Rule 3(5)).

**NAAQS 2009, 24-hour:** PM2.5 60 µg/m³, PM10 100 µg/m³, on calendar-day means with at
least 16 hourly values. Formal NAAQS compliance is assessed over a year (met 98% of the
time, never on two consecutive days), so a day listed here is an exceedance day, not an
annual finding. NO2 is stored and averaged but not judged.

**Status badge** (project convention): Red if breaches cover 25% or more of hours, any
hour is 10 dB or more over, or PM2.5 or PM10 is over on 3 or more days. Amber for any
other breach. Green for none.

All thresholds are constants at the top of `app/engine.py`.

## Station coverage

Confirm current station status directly with KSPCB before relying on it for formal filings.

| Station | Ward (legacy) | Zone used | Noise list | Air (CAAQMS) list |
|---|---|---|---|---|
| Whitefield | 84 Hagadur | Industrial | Yes (near ITPL) | No |
| Peenya | 41 Peenya Industrial Area | Industrial | Yes | Yes |
| Silk Board | 174 HSR Layout | Commercial | No | Yes |
| Jayanagar | 168 Pattabhiram Nagar | Residential | No | Yes |
| Indiranagar | 80 Hoysala Nagar | Residential | No | Yes |
| Hebbal | 21 Hebbal | Commercial | No | Yes (listed as institutional) |
| Koramangala | 151 Koramangala | Residential | No | No |
| Yeshwanthpur | 37 Yeshwanthpur | Commercial | Yes | No |
| BTM Layout | 176 BTM Layout | Residential | Yes | Yes |
| Majestic / City Railway Station | 94 Gandhinagar | Commercial | No | Yes |
| Malleshwaram | 45 Malleshwaram | Silence | No | No |
| Electronic City | 191 Singasandra | Industrial | No | No |

Whitefield is mixed industrial and commercial. It is evaluated as industrial; changing
`zone` to `commercial` in `data/stations.json` applies much stricter limits. Restart the
server after editing the file.

## Data handling

* Uploads are merged by station and timestamp. A later non-blank value replaces an
  earlier one.
* Real rows delete that station's sample rows. Sample rows are refused once real rows
  exist.
* To start again with the sample data, stop the server and delete `data/kspcb.db`.
* The data fingerprint in each PDF is a hash of the readings used.

## Limits

* No login or rate limiting. Run it locally; add authentication before exposing it.
* A fixed station does not identify the noise source or the level at a given home.
* PDF fonts cover Latin text only; other scripts (including Kannada) print as `?`.
* Each request re-evaluates a station's full history, which suits weeks of hourly data,
  not years across many stations.
