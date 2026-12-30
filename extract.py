"""Download hourly US electricity demand (EIA) and weather (Open-Meteo) to CSV.

    python extract.py                                     # the last 10 days
    python extract.py --start 2026-01-01 --end 2026-01-31 # a chosen range

Both sources revise recent hours after first publishing them, so each run
downloads several days again. When loading, match on the key columns below and
update rows that already exist; appending would create duplicates.

All timestamps are UTC.
"""

import argparse
import csv
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger("extract")

EIA_URL = "https://api.eia.gov/v2/electricity/rto/region-data/data/"
WEATHER_URL = "https://archive-api.open-meteo.com/v1/archive"
EIA_PAGE_SIZE = 5000  # the most rows EIA returns per request
LOOKBACK_DAYS = 10
STALE_AFTER_HOURS = 48

# One large city stands in for each grid region's weather. That is a
# simplification: these regions cover several climates.
REGIONS = {
    "ERCO": {"city": "Dallas", "latitude": 32.78, "longitude": -96.80},
    "CISO": {"city": "Los Angeles", "latitude": 34.05, "longitude": -118.24},
    "NYIS": {"city": "New York", "latitude": 40.71, "longitude": -74.01},
    "PJM": {"city": "Philadelphia", "latitude": 39.95, "longitude": -75.17},
    "MISO": {"city": "Minneapolis", "latitude": 44.98, "longitude": -93.27},
}
# D = actual demand, DF = day-ahead demand forecast, NG = net generation
SERIES = ["D", "DF", "NG"]

ELECTRICITY_KEY = ["period_utc", "region", "series"]
ELECTRICITY_COLUMNS = ELECTRICITY_KEY + ["region_name", "series_name", "value_mwh", "extracted_at"]
WEATHER_KEY = ["period_utc", "region"]
WEATHER_COLUMNS = WEATHER_KEY + ["city", "temperature_c", "humidity_pct", "extracted_at"]


class ExtractError(Exception):
    """The download failed, or its data is not safe to load."""


def make_session():
    # urllib3 logs full URLs when it retries, and EIA's URL contains the key.
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    retry = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[500, 502, 503, 504],
        raise_on_status=False,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def get_json(session, source, url, params):
    """GET a URL as JSON. Error messages never include the URL or the API key."""
    try:
        response = session.get(url, params=params, timeout=60)
    except requests.RequestException as error:
        raise ExtractError(f"{source}: could not connect ({type(error).__name__})") from None
    if response.status_code == 429:
        raise ExtractError(f"{source}: request limit reached; wait and try again")
    if response.status_code in (401, 403):
        raise ExtractError(f"{source}: access refused; check the API key")
    if not response.ok:
        raise ExtractError(f"{source}: HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise ExtractError(f"{source}: the reply was not JSON") from None


def fetch_electricity(session, api_key, start, end, extracted_at):
    rows = []
    while True:
        payload = get_json(session, "EIA", EIA_URL, {
            "api_key": api_key,
            "frequency": "hourly",
            "data[0]": "value",
            "facets[respondent][]": list(REGIONS),
            "facets[type][]": SERIES,
            "start": f"{start}T00",
            "end": f"{end}T23",
            # A fixed order, so rows can't move between pages.
            "sort[0][column]": "period",
            "sort[0][direction]": "asc",
            "sort[1][column]": "respondent",
            "sort[1][direction]": "asc",
            "sort[2][column]": "type",
            "sort[2][direction]": "asc",
            "offset": len(rows),
            "length": EIA_PAGE_SIZE,
        })
        try:
            page = payload["response"]["data"]
            total = int(payload["response"]["total"])
            rows += [
                {
                    "period_utc": f"{row['period']}:00:00Z",
                    "region": row["respondent"],
                    "series": row["type"],
                    "region_name": row["respondent-name"],
                    "series_name": row["type-name"],
                    "value_mwh": row["value"],  # None when EIA has no figure
                    "extracted_at": extracted_at,
                }
                for row in page
            ]
        except (KeyError, TypeError, ValueError):
            raise ExtractError("EIA: the reply was not in the expected format") from None
        if len(rows) >= total:
            return rows
        if not page:
            raise ExtractError(f"EIA: only {len(rows)} of {total} rows arrived")


def fetch_weather(session, start, end, now, extracted_at):
    payload = get_json(session, "Open-Meteo", WEATHER_URL, {
        "latitude": ",".join(str(r["latitude"]) for r in REGIONS.values()),
        "longitude": ",".join(str(r["longitude"]) for r in REGIONS.values()),
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "hourly": "temperature_2m,relative_humidity_2m",
        "timezone": "GMT",
    })
    # Results have no region name; they come back in the order requested.
    if not isinstance(payload, list) or len(payload) != len(REGIONS):
        raise ExtractError(f"Open-Meteo: expected results for {len(REGIONS)} cities")

    current_hour = now.strftime("%Y-%m-%dT%H:%M")
    rows = []
    try:
        for (region, info), result in zip(REGIONS.items(), payload):
            hourly = result["hourly"]
            for time, temperature, humidity in zip(
                hourly["time"], hourly["temperature_2m"], hourly["relative_humidity_2m"], strict=True
            ):
                # This feed fills hours that haven't happened yet with forecasts.
                if time > current_hour or temperature is None:
                    continue
                rows.append({
                    "period_utc": f"{time}:00Z",
                    "region": region,
                    "city": info["city"],
                    "temperature_c": temperature,
                    "humidity_pct": humidity,
                    "extracted_at": extracted_at,
                })
    except (KeyError, TypeError, ValueError):
        raise ExtractError("Open-Meteo: the reply was not in the expected format") from None
    return rows


def check_rows(name, rows, key):
    """Stop on missing regions or duplicate keys."""
    missing = sorted(set(REGIONS) - {row["region"] for row in rows})
    if missing:
        raise ExtractError(f"{name}: no data for {', '.join(missing)}")
    duplicates = len(rows) - len({tuple(row[column] for column in key) for row in rows})
    if duplicates:
        raise ExtractError(f"{name}: {duplicates} duplicate rows")


def check_demand(rows, end, now):
    """Stop if a region has no actual demand; warn if its latest figure is old."""
    expected_until = min(now, datetime(end.year, end.month, end.day, 23, tzinfo=timezone.utc))
    for region in REGIONS:
        periods = [
            row["period_utc"] for row in rows
            if row["region"] == region and row["series"] == "D" and row["value_mwh"] is not None
        ]
        if not periods:
            raise ExtractError(f"electricity: no actual demand for {region}")
        age = expected_until - datetime.fromisoformat(max(periods))
        if age > timedelta(hours=STALE_AFTER_HOURS):
            log.warning("%s demand stops at %s", region, max(periods))


def write_csv(path, rows, columns):
    """Write to a temporary file first, so a crash can't leave half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)
    log.info("Wrote %s rows to %s", f"{len(rows):,}", path)


def run(start, end, out_dir, api_key, now, session=None):
    session = session or make_session()
    extracted_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    log.info("Downloading %s to %s", start, end)

    electricity = fetch_electricity(session, api_key, start, end, extracted_at)
    weather = fetch_weather(session, start, end, now, extracted_at)

    # Check everything before writing anything, so the two files always match.
    check_rows("electricity", electricity, ELECTRICITY_KEY)
    check_demand(electricity, end, now)
    check_rows("weather", weather, WEATHER_KEY)

    blanks = sum(row["value_mwh"] is None for row in electricity)
    if blanks:
        log.warning("%s electricity rows have no value", blanks)

    write_csv(out_dir / f"electricity_{start}_{end}.csv", electricity, ELECTRICITY_COLUMNS)
    write_csv(out_dir / f"weather_{start}_{end}.csv", weather, WEATHER_COLUMNS)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    now = datetime.now(timezone.utc)

    parser = argparse.ArgumentParser(description="Download electricity demand and weather to CSV.")
    parser.add_argument("--start", type=date.fromisoformat, help="first day, YYYY-MM-DD (UTC)")
    parser.add_argument("--end", type=date.fromisoformat, default=now.date(), help="last day (default: today)")
    parser.add_argument("--out", type=Path, default=Path("data"), help="output folder (default: data)")
    args = parser.parse_args(argv)
    start = args.start or args.end - timedelta(days=LOOKBACK_DAYS)
    if start > args.end:
        parser.error("--start must not be after --end")
    if args.end > now.date():
        parser.error("--end must not be in the future")

    api_key = os.environ.get("EIA_API_KEY")
    if not api_key:
        log.warning("EIA_API_KEY is not set; using EIA's shared demo key, which allows few requests")
        api_key = "DEMO_KEY"

    try:
        run(start, args.end, args.out, api_key, now)
    except ExtractError as error:
        log.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
