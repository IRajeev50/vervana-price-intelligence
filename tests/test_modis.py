"""MODIS crop greenness backup (offline: no network)."""

from __future__ import annotations

from datetime import date, timedelta

import httpx
import numpy as np
import pytest
from sqlalchemy import select

from vervana.connectors.modis import ModisNdviConnector
from vervana.models.context import ContextSignal
from vervana.supply.modis import MODIS_SIGNAL_KIND, Composite, clear, pair_ndvi
from vervana.supply.zones import SupplyZone


def _c(red, nir, state):
    return Composite(np.array(red), np.array(nir), np.array(state))


def test_clear_uses_state_flags_and_valid_range():
    # 0 clear; 1 cloudy; 4 shadow; 1<<10 internal cloud; 1<<8 cirrus; 80 clear (land/aerosol bits)
    c = _c([500] * 7, [3000] * 7, [0, 1, 4, 1 << 10, 1 << 8, 80, 0])
    c.red[6] = -28672  # fill value
    assert clear(c).tolist() == [True, False, False, False, False, True, False]


def test_pair_uses_pixels_clear_in_both_years():
    now = _c([500] * 4, [3000] * 4, [0, 0, 0, 1])
    then = _c([500] * 4, [2000] * 4, [0, 0, 1, 0])
    n, t = pair_ndvi(now, then)
    assert n == pytest.approx(2500 / 3500)
    assert t == pytest.approx(1500 / 2500)


def test_pair_missing_under_half_clear():
    now = _c([500] * 4, [3000] * 4, [0, 1, 1, 0])
    then = _c([500] * 4, [3000] * 4, [0, 0, 0, 1])
    assert pair_ndvi(now, then) is None  # 1 of 4 clear in both


# --- connector ------------------------------------------------------------------------

KOLAR = SupplyZone("kolar-tomato", "Kolar", "Karnataka", 13.14, 78.13)
KOLAR_2 = SupplyZone("kolar-capsicum", "Kolar", "Karnataka", 13.14, 78.13)
NASHIK = SupplyZone("nashik-onion", "Nashik", "Maharashtra", 20.00, 73.79)


def _bands(ndvi: float, pixels: int = 4, state: int = 0) -> dict[str, list[int]]:
    red = 1000
    nir = round(red * (1 + ndvi) / (1 - ndvi))
    return {
        "sur_refl_b01": [red] * pixels,
        "sur_refl_b02": [nir] * pixels,
        "sur_refl_state_500m": [state] * pixels,
    }


def _mdate(year: int, doy: int) -> str:
    return f"A{year}{doy:03d}"


class FakeOrnl:
    """Answers /{product}/subset from {(product, lat, modis_date): bands}."""

    def __init__(self, data: dict, fail_lat: float | None = None):
        self.data = data
        self.fail_lat = fail_lat
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        q = request.url.params
        lat = float(q["latitude"])
        if lat == self.fail_lat:
            return httpx.Response(503, text="busy")
        product = request.url.path.rstrip("/").split("/")[-2]
        start, end, band = q["startDate"], q["endDate"], q["band"]
        subset = []
        for (p, la, md), bands in sorted(self.data.items(), key=lambda kv: kv[0][2]):
            if p == product and la == lat and start <= md <= end:
                day = date(int(md[1:5]), 1, 1) + timedelta(days=int(md[5:]) - 1)
                subset.append(
                    {
                        "modis_date": md,
                        "calendar_date": day.isoformat(),
                        "band": band,
                        "data": bands[band],
                    }
                )
        return httpx.Response(200, json={"subset": subset})


def _conn() -> ModisNdviConnector:
    conn = ModisNdviConnector()
    conn.retry_pause_s = 0
    return conn


def _year_pairs(lat: float, doys: list[tuple[int, int]], changes: list[float], base=0.6) -> dict:
    """doys: [(current_year, doy)]; each product gets the next change in order."""
    data, it = {}, iter(changes)
    for product in ("MOD09A1", "MYD09A1"):
        for year, doy in doys:
            data[(product, lat, _mdate(year - 1, doy))] = _bands(base)
            data[(product, lat, _mdate(year, doy))] = _bands(base + next(it))
    return data


DEC = [(2026, 313), (2026, 321), (2026, 329), (2026, 337)]
EIGHT = [-0.05, -0.03, -0.02, -0.02, -0.02, -0.02, 0.0, 0.01]


def test_fetch_pairs_same_day_of_year_and_takes_median():
    fake = FakeOrnl(_year_pairs(13.14, DEC, EIGHT))
    [rec] = _conn().fetch_raw(
        zones=[KOLAR], as_of=date(2026, 12, 10), transport=httpx.MockTransport(fake)
    )
    assert rec["error"] is None
    assert len(rec["pairs"]) == 8
    assert rec["anomaly"] == pytest.approx(-0.02, abs=1e-3)
    assert rec["on_date"] == "2026-12-03"  # newest current composite, A2026337
    assert rec["pairs"][0]["on_date"] == "2026-12-03"
    assert rec["pairs"][0]["baseline_date"] == "2025-12-03"


def test_fetch_across_new_year():
    doys = [(2026, 353), (2026, 361), (2027, 1), (2027, 9)]
    fake = FakeOrnl(_year_pairs(13.14, doys, EIGHT))
    [rec] = _conn().fetch_raw(
        zones=[KOLAR], as_of=date(2027, 1, 10), transport=httpx.MockTransport(fake)
    )
    got = {(p["on_date"], p["baseline_date"]) for p in rec["pairs"]}
    assert ("2027-01-01", "2026-01-01") in got
    assert ("2026-12-19", "2025-12-19") in got
    assert len(rec["pairs"]) == 8
    assert rec["on_date"] == "2027-01-09"


def test_unpublished_composite_is_skipped():
    data = _year_pairs(13.14, DEC, EIGHT)
    for product in ("MOD09A1", "MYD09A1"):
        del data[(product, 13.14, "A2026337")]
    [rec] = _conn().fetch_raw(
        zones=[KOLAR], as_of=date(2026, 12, 10), transport=httpx.MockTransport(FakeOrnl(data))
    )
    assert rec["error"] is None
    assert len(rec["pairs"]) == 6
    assert rec["on_date"] == "2026-11-25"


def test_cloudy_and_too_few_pairs_is_missing():
    data = _year_pairs(13.14, DEC, EIGHT)
    for key in list(data):
        if key[2] != "A2026313":
            data[key] = _bands(0.6, state=1)  # cloudy
    [rec] = _conn().fetch_raw(
        zones=[KOLAR], as_of=date(2026, 12, 10), transport=httpx.MockTransport(FakeOrnl(data))
    )
    assert rec["error"] is None
    assert rec["anomaly"] is None


def test_one_zone_failing_does_not_stop_others():
    fake = FakeOrnl(_year_pairs(13.14, DEC, EIGHT), fail_lat=20.00)
    recs = _conn().fetch_raw(
        zones=[NASHIK, KOLAR], as_of=date(2026, 12, 10), transport=httpx.MockTransport(fake)
    )
    by_zone = {r["zone"]: r for r in recs}
    assert "503" in by_zone["nashik-onion"]["error"]
    assert by_zone["nashik-onion"]["anomaly"] is None
    assert by_zone["kolar-tomato"]["anomaly"] == pytest.approx(-0.02, abs=1e-3)


def test_same_point_fetched_once():
    fake = FakeOrnl(_year_pairs(13.14, DEC, EIGHT))
    recs = _conn().fetch_raw(
        zones=[KOLAR, KOLAR_2], as_of=date(2026, 12, 10), transport=httpx.MockTransport(fake)
    )
    assert len(fake.requests) == 12  # 2 products x 3 bands x 2 years
    assert [r["zone"] for r in recs] == ["kolar-tomato", "kolar-capsicum"]
    assert recs[0]["anomaly"] == recs[1]["anomaly"]


def _record(zone="kolar-tomato", district="Kolar", anomaly=-0.02, error=None) -> dict:
    pairs = [
        {
            "product": "MOD09A1",
            "on_date": "2026-12-03",
            "baseline_date": "2025-12-03",
            "current_mean": 0.58,
            "baseline_mean": 0.6,
            "change": c,
        }
        for c in (-0.03, -0.02, -0.01)
    ]
    return {
        "zone": zone,
        "district": district,
        "on_date": "2026-12-03" if anomaly is not None else None,
        "anomaly": anomaly,
        "pairs": pairs if anomaly is not None else [],
        "error": error,
    }


def test_ingest_stores_once_and_rejects_reasons(session):
    records = [
        _record(),
        _record(zone="kolar-capsicum"),
        _record(district="Agra", anomaly=None),
        _record(district="Nashik", anomaly=None, error="HTTP 503"),
    ]
    result = _conn().ingest(session, records)
    assert result.accepted == 1
    assert result.reason_counts == {
        "already_stored": 1,
        "too_few_clear_pairs": 1,
        "fetch_failed: HTTP 503": 1,
    }
    [row] = session.scalars(select(ContextSignal)).all()
    assert row.signal_type == MODIS_SIGNAL_KIND
    assert row.region == "Kolar"
    assert row.on_date == date(2026, 12, 3)
    assert "median of 3 matched 8-day pairs (-0.030 to -0.010)" in row.value_text


# --- wiring ---------------------------------------------------------------------------


def test_modis_kind_is_described_but_never_scored():
    from vervana.intelligence.signals import SIGNAL_KINDS, STEP_SIGNALS

    assert MODIS_SIGNAL_KIND in SIGNAL_KINDS
    assert all(MODIS_SIGNAL_KIND not in kinds for kinds in STEP_SIGNALS.values())


def _cli_records() -> list[dict]:
    good = _record()
    good["pairs"] = good["pairs"] * 2 + good["pairs"][:2]  # 8 pairs
    missing = _record(zone="agra-potato", district="Agra", anomaly=None)
    missing["pairs"] = _record()["pairs"][:1]
    return [good, missing]


def test_cli_modis_ndvi_prints_and_stores(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from vervana.db.base import Base
    from vervana.db.engine import make_engine

    url = f"sqlite:///{tmp_path / 'm.sqlite3'}"
    monkeypatch.setenv("VERVANA_DATABASE_URL", url)
    Base.metadata.create_all(make_engine(url))
    monkeypatch.setattr(ModisNdviConnector, "fetch_raw", lambda self, **_: _cli_records())
    from vervana.cli import app

    result = CliRunner().invoke(app, ["supply", "modis-ndvi"])
    assert result.exit_code == 0, result.output
    assert "kolar-tomato: -0.020 vs a year ago (median of 8 pairs)" in result.output
    assert "agra-potato: missing (only 1 clear matched pairs)" in result.output
    assert "MOD09A1 2026-12-03 vs 2025-12-03 = -0.030" in result.output
    assert "accepted=1" in result.output

    bad = CliRunner().invoke(app, ["supply", "modis-ndvi", "--zone", "nowhere"])
    assert bad.exit_code == 1


def test_requests_for_one_point_run_in_parallel():
    """Each ORNL request takes 7-32 s, so one point's 12 must not run one by one."""
    import threading

    barrier = threading.Barrier(4, timeout=5)
    fake = FakeOrnl(_year_pairs(13.14, DEC, EIGHT))

    def handler(request: httpx.Request) -> httpx.Response:
        barrier.wait()  # breaks unless 4 requests are in flight at once
        return fake(request)

    [rec] = _conn().fetch_raw(
        zones=[KOLAR], as_of=date(2026, 12, 10), transport=httpx.MockTransport(handler)
    )
    assert rec["error"] is None
    assert rec["anomaly"] == pytest.approx(-0.02, abs=1e-3)


# --- review fixes: unexpected answers stay per zone, and the run is still recorded ------


def _one_bad_zone(bad) -> list[dict]:
    """Nashik gets `bad(request)`; Kolar gets good data."""
    fake = FakeOrnl(_year_pairs(13.14, DEC, EIGHT))

    def handler(request: httpx.Request) -> httpx.Response:
        if float(request.url.params["latitude"]) == 20.00:
            return bad(request)
        return fake(request)

    return _conn().fetch_raw(
        zones=[NASHIK, KOLAR], as_of=date(2026, 12, 10), transport=httpx.MockTransport(handler)
    )


def _timeout(request):
    raise httpx.ReadTimeout("timed out", request=request)


def _decoding(request):
    raise httpx.DecodingError("bad gzip", request=request)


@pytest.mark.parametrize(
    ("bad", "says"),
    [
        (_timeout, "ReadTimeout"),
        (_decoding, "DecodingError"),
        (lambda r: httpx.Response(200, json=[]), "unreadable"),
        (lambda r: httpx.Response(200, text="<html>busy</html>"), "unreadable"),
        (
            lambda r: httpx.Response(
                200, json={"subset": [{"modis_date": "A2026313", "calendar_date": "2026-11-09"}]}
            ),
            "KeyError",
        ),
    ],
)
def test_unexpected_answers_fail_only_that_zone(bad, says):
    by_zone = {r["zone"]: r for r in _one_bad_zone(bad)}
    assert says in by_zone["nashik-onion"]["error"]
    assert by_zone["nashik-onion"]["anomaly"] is None
    assert by_zone["kolar-tomato"]["anomaly"] == pytest.approx(-0.02, abs=1e-3)


def test_bands_of_different_length_are_not_paired():
    now = _c([500] * 3, [3000] * 4, [0] * 4)
    then = _c([500] * 4, [3000] * 4, [0] * 4)
    assert pair_ndvi(now, then) is None


def test_run_is_recorded_when_one_zone_fails(session):
    from vervana.models.ingest import IngestRun

    conn = _conn()
    records = _one_bad_zone(_timeout)
    run, result = conn.ingest_with_run(session, records, mode="api")
    assert (result.accepted, result.rejected) == (1, 1)
    assert session.get(IngestRun, run.id) is not None


def test_failing_point_stops_queued_requests():
    """Once a request has failed for good, the rest of that point's queue is cancelled."""
    fake = FakeOrnl({}, fail_lat=13.14)
    [rec] = _conn().fetch_raw(
        zones=[KOLAR], as_of=date(2026, 12, 10), transport=httpx.MockTransport(fake)
    )
    assert "503" in rec["error"] and "stopped" not in rec["error"]
    # 12 jobs x 3 attempts = 36 without cancelling; at most the 6 running ones finish.
    assert len(fake.requests) <= 6 * 3
