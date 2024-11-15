# Recorded logs

## The files shipped here are synthetic

`csv/SYNTHETIC_*` and `json/SYNTHETIC_*` were produced by
`scripts/generate_sample_data.py` from a seeded random model. **They are not
measurements.** Every row carries `data_source = SYNTHETIC_DEMO`, the dashboard
labels them, and dossiers built from them are watermarked.

Coverage: 12 stations, 16-22 November 2026, 168 hourly rows per station, in both
CSV and JSON (the two formats hold identical values).

## Loading real data

Upload files from the dashboard, or `POST /api/upload-logs`. As soon as real rows
arrive for a station, that station's synthetic rows are deleted.

### CSV

```
station_id,timestamp,noise_leq_db,pm25,pm10,no2
BLR-04,2026-11-01 00:00,48.2,31,58,19
BLR-04,01-11-2026 01:00,47.9,30,55,18
```

### JSON

```json
{
  "station_id": "BLR-04",
  "readings": [
    {"timestamp": "2026-11-01T00:00:00+05:30", "noise_leq_db": 48.2, "pm25": 31}
  ]
}
```

A plain JSON list of row objects also works.

### Columns

| Column | Required | Also accepted |
|---|---|---|
| `timestamp` | yes | `datetime`, `From Date`, or separate `date` + `time` |
| `station_id` or `station_name` | yes, unless a station is picked at upload | `station` |
| `noise_leq_db` | at least one reading | `Leq dB(A)`, `LAeq`, `noise` |
| `pm25`, `pm10`, `no2` | optional | `PM2.5 (ug/m3)`, `PM10`, `NO2` |

* Times without an offset are read as IST. `DD-MM-YYYY` and `DD/MM/YYYY` are read
  day-first. Offsets such as `Z` or `+00:00` are converted to IST.
* Blank, `NA` and `-` mean "no reading". Values outside plausible ranges are rejected
  row by row.
* Sub-hourly rows are combined per hour (energy average for noise, mean for the rest).
* To add a station that is not configured, also give `station_name`, `ward_no`,
  `ward_name` and `zone` (`silent`, `residential`, `commercial` or `industrial`).
