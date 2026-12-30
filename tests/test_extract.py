"""Offline tests: a fake session stands in for both websites."""

import csv
import logging
from datetime import date, datetime, timezone

import pytest
import requests

import extract

NOW = datetime(2026, 1, 2, 5, 30, tzinfo=timezone.utc)
START, END = date(2026, 1, 1), date(2026, 1, 2)
KEY = "secret-key-123"


class FakeResponse:
    def __init__(self, body, status=200):
        self.body, self.status_code, self.ok = body, status, status < 400

    def json(self):
        if isinstance(self.body, str):
            raise ValueError("not JSON")
        return self.body


class FakeSession:
    """Serves electricity rows in pages, and one weather reply."""

    def __init__(self, electricity, weather, total=None):
        self.electricity, self.weather = electricity, weather
        self.total = len(electricity) if total is None else total
        self.offsets = []

    def get(self, url, params, timeout):
        if url == extract.WEATHER_URL:
            return FakeResponse(self.weather)
        offset = params["offset"]
        self.offsets.append(offset)
        page = self.electricity[offset:offset + params["length"]]
        return FakeResponse({"response": {"total": str(self.total), "data": page}})


class OneReply:
    def __init__(self, reply):
        self.reply = reply

    def get(self, *args, **kwargs):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def eia_row(region, period="2026-01-02T04", series="D", value="100"):
    return {"period": period, "respondent": region, "respondent-name": region,
            "type": series, "type-name": series, "value": value}


def electricity(**changes):
    return [eia_row(region, **changes) for region in extract.REGIONS]


def weather(times=("2026-01-02T04:00",), temperatures=(10.0,)):
    return [
        {"hourly": {"time": list(times), "temperature_2m": [t + i for t in temperatures],
                    "relative_humidity_2m": [50] * len(times)}}
        for i in range(len(extract.REGIONS))
    ]


def run(session, tmp_path):
    extract.run(START, END, tmp_path, KEY, NOW, session)


def read(tmp_path, name):
    with (tmp_path / f"{name}_{START}_{END}.csv").open(encoding="utf-8") as file:
        return list(csv.DictReader(file))


def test_writes_both_files(tmp_path):
    run(FakeSession(electricity(), weather()), tmp_path)
    row = read(tmp_path, "electricity")[0]
    assert (row["period_utc"], row["region"], row["value_mwh"]) == ("2026-01-02T04:00:00Z", "ERCO", "100")
    assert row["extracted_at"] == "2026-01-02T05:30:00Z"
    # Each city's temperature must stay with its own region.
    assert {r["region"]: r["temperature_c"] for r in read(tmp_path, "weather")} == {
        "ERCO": "10.0", "CISO": "11.0", "NYIS": "12.0", "PJM": "13.0", "MISO": "14.0"}
    assert not list(tmp_path.glob("*.tmp"))


def test_fetches_every_page(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "EIA_PAGE_SIZE", 2)
    session = FakeSession(electricity(), weather())
    run(session, tmp_path)
    assert session.offsets == [0, 2, 4]
    assert len(read(tmp_path, "electricity")) == 5


def test_future_weather_is_dropped(tmp_path):
    times = ["2026-01-02T05:00", "2026-01-02T06:00"]  # it is 05:30
    run(FakeSession(electricity(), weather(times, [10.0, 99.0])), tmp_path)
    assert {row["period_utc"] for row in read(tmp_path, "weather")} == {"2026-01-02T05:00:00Z"}


def test_missing_values_stay_blank(tmp_path):
    rows = electricity() + electricity(period="2026-01-02T03", value=None)
    run(FakeSession(rows, weather()), tmp_path)
    assert [row["value_mwh"] for row in read(tmp_path, "electricity")].count("") == 5


@pytest.mark.parametrize("rows, total, message", [
    (electricity()[1:], None, "no data for ERCO"),
    (electricity() + electricity()[:1], None, "1 duplicate"),
    (electricity(series="DF"), None, "no actual demand"),
    (electricity(value=None), None, "no actual demand"),
    (electricity(), 9, "only 5 of 9"),
])
def test_bad_electricity_writes_nothing(tmp_path, rows, total, message):
    with pytest.raises(extract.ExtractError, match=message):
        run(FakeSession(rows, weather(), total), tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("reply", [weather()[1:], {"error": True}, [{}] * 5])
def test_bad_weather_writes_nothing(tmp_path, reply):
    with pytest.raises(extract.ExtractError, match="Open-Meteo"):
        run(FakeSession(electricity(), reply), tmp_path)
    assert not list(tmp_path.iterdir())


def test_old_demand_warns(tmp_path, caplog):
    run(FakeSession(electricity(period="2025-12-30T00"), weather()), tmp_path)
    assert "ERCO demand stops at 2025-12-30T00:00:00Z" in caplog.text


@pytest.mark.parametrize("reply, message", [
    (FakeResponse({}, 429), "request limit"),
    (FakeResponse({}, 403), "check the API key"),
    (FakeResponse({}, 500), "HTTP 500"),
    (FakeResponse("<html>"), "not JSON"),
    (FakeResponse({"response": {}}), "expected format"),
    (requests.ConnectionError(f"https://api.eia.gov/?api_key={KEY}"), "could not connect"),
])
def test_errors_are_clear_and_hide_the_key(tmp_path, reply, message):
    with pytest.raises(extract.ExtractError, match=message) as error:
        run(OneReply(reply), tmp_path)
    assert KEY not in str(error.value)


def test_real_connection_failure_never_shows_the_key(tmp_path, monkeypatch, capfd):
    """Uses the real retry code against a closed local port."""
    monkeypatch.setattr(extract, "EIA_URL", "https://127.0.0.1:1/")
    monkeypatch.setattr(extract, "Retry", lambda **options: requests.adapters.Retry(total=1, backoff_factor=0))
    monkeypatch.setenv("EIA_API_KEY", KEY)
    logging.getLogger("urllib3").setLevel(logging.NOTSET)
    assert extract.main(["--out", str(tmp_path)]) == 1
    captured = capfd.readouterr()
    assert KEY not in captured.out + captured.err


@pytest.mark.parametrize("arguments", [
    ["--start", "2026-01-05", "--end", "2026-01-01"],
    ["--end", "2999-01-01"],
])
def test_bad_dates_are_rejected(arguments):
    with pytest.raises(SystemExit):
        extract.main(arguments)
