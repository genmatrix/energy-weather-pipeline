# Energy and weather pipeline

How much does the weather move US electricity demand, and how good are the
grid's own forecasts? This project will answer that with a daily pipeline:
GitHub Actions → Snowflake → Power BI.

**Status:** the download step works. Snowflake, scheduling and the dashboard come next.

## Run it

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python extract.py
```

This saves the last 10 days to `data\`. For another range, add
`--start 2026-01-01 --end 2026-01-31`.

It works without an API key by using EIA's shared demo key, which allows only a
few requests. For regular use, get a [free EIA key](https://www.eia.gov/opendata/register.php)
and set it as the `EIA_API_KEY` environment variable. Never put it in the code.

Run the tests, which don't use the internet, with `.venv\Scripts\python -m pytest`.

## The data

All times are UTC.

| File | One row per | Contents |
|---|---|---|
| `electricity_*.csv` | hour, region, series | Actual demand (`D`), day-ahead forecast (`DF`), net generation (`NG`), in MWh |
| `weather_*.csv` | hour, region | Temperature (°C) and humidity (%) |

- Regions: Texas (ERCO), California (CISO), New York (NYIS), Mid-Atlantic (PJM), Midwest (MISO).
- Each region's weather comes from one large city, which is a simplification.
- Both sources revise recent hours, so every run downloads 10 days again. Loads
  must update existing rows, not append.

Sources: [EIA Hourly Electric Grid Monitor](https://www.eia.gov/electricity/gridmonitor/)
and [Open-Meteo](https://open-meteo.com/) (CC BY 4.0, non-commercial use).
