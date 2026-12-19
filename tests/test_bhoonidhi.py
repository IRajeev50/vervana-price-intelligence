"""Bhoonidhi ResourceSat AWiFS greenness feed: offline tests.

The fake product mirrors a real one inspected on 2026-12-19 (layout, metadata keys,
GeoTIFF tags); the fake API mirrors live replies, including 404 for an empty search.
"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image, TiffImagePlugin
from sqlalchemy import select

from vervana.config import Settings
from vervana.connectors import bhoonidhi
from vervana.connectors.bhoonidhi import COLLECTIONS, BhoonidhiNdviConnector
from vervana.intelligence import build_chain
from vervana.intelligence.signals import STEP_SIGNALS, collect_signals
from vervana.models.context import ContextSignal
from vervana.supply.awifs import Lcc, pair_ndvi, read_boxes
from vervana.supply.feeds import collect_feed_status, observed_supply_counts
from vervana.supply.zones import SupplyZone

ZONE = SupplyZone("nashik-onion", "Nashik", "Maharashtra", 20.0, 73.79, ["Onion"])
FAR = SupplyZone("agra-potato", "Agra", "Uttar Pradesh", 27.18, 78.01, ["Potato"])

META = "SatID= IRS-R2A \nValidRange=0-10000\nScaleFactor=0.0001\n"
N, RES = 120, 560.0  # 120 x 120 pixels centred on the projection origin
ORIGIN = (20.0, 73.79, 21.2, 19.2)  # lat0, lon0, standard parallels
CLEAR = {2: 700, 3: 1000, 4: 3000}  # NDVI 0.5
CLOUD = {2: 5000, 3: 5000, 4: 5500}


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def _creds() -> Settings:
    return _settings(bhoonidhi_user_id="test-user", bhoonidhi_password="test-pass")


def _tiff(pixels: np.ndarray, projection: int = 8) -> bytes:
    lat0, lon0, sp1, sp2 = ORIGIN
    info = TiffImagePlugin.ImageFileDirectory_v2()
    half = N * RES / 2
    doubles = {33550: (RES, RES, 0.0), 33922: (0.0, 0.0, 0.0, -half, half, 0.0)}
    doubles[34736] = (lat0, lon0, sp1, sp2, 0.0, 0.0)
    for tag, value in doubles.items():
        info[tag] = value
        info.tagtype[tag] = 12
    keys = [(1024, 0, 1, 1), (2048, 0, 1, 4326), (3075, 0, 1, projection)]
    keys += [(3078, 34736, 1, 2), (3079, 34736, 1, 3), (3084, 34736, 1, 1)]
    keys += [(3085, 34736, 1, 0), (3086, 34736, 1, 4), (3087, 34736, 1, 5)]
    info[34735] = (1, 1, 0, len(keys), *(v for k in keys for v in k))
    info.tagtype[34735] = 3
    buf = io.BytesIO()
    Image.fromarray(pixels.astype(np.uint16)).save(buf, "TIFF", tiffinfo=info)
    return buf.getvalue()


def _product(bands: dict, *, meta: str = META, projection: int = 8) -> bytes:
    """bands: {band: value or full array}"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("P/BAND_META.txt", meta)
        for band, value in bands.items():
            px = value if isinstance(value, np.ndarray) else np.full((N, N), value)
            zf.writestr(f"P/BAND{band}.tif", _tiff(px, projection))
    return buf.getvalue()


def _box(tmp_path: Path, data: bytes, zone=ZONE):
    path = tmp_path / "p.zip"
    path.write_bytes(data)
    return read_boxes(path, [zone])[zone.zone]


def _self_ndvi(tmp_path: Path, data: bytes, zone=ZONE):
    box = _box(tmp_path, data, zone)
    pair = pair_ndvi(box, box)
    return pair and pair[0]


# --- projection and raster ------------------------------------------------------


def test_projection_matches_a_real_product():
    """Corner coordinates NRSC printed in scene RAW28NOV2026...057PSANSTLCSRHTDC."""
    lcc = Lcc(20.200828, 74.556684, 21.236144, 19.186112)
    for lat, lon, x, y in (
        (22.256044, 72.106439, -252672.0, 229432.0),
        (18.166071, 76.744790, 231616.0, -223720.0),
    ):
        assert lcc.forward(lat, lon) == pytest.approx((x, y), abs=56)


def test_ndvi_from_red_and_infrared(tmp_path):
    assert _self_ndvi(tmp_path, _product(CLEAR)) == pytest.approx(0.5)


def test_reads_the_box_at_the_zone(tmp_path):
    nir = np.full((N, N), 1000)
    mid = N // 2
    nir[mid - 11 : mid + 11, mid - 11 : mid + 11] = 3000
    assert _self_ndvi(tmp_path, _product({**CLEAR, 4: nir})) == pytest.approx(0.5)


def test_both_years_are_averaged_over_the_same_ground(tmp_path):
    """Cloud over the greener half in one year must not look like crop loss."""
    nir = np.full((N, N), 2000)
    nir[: N // 2 + 1, :] = 4000
    now = {b: np.full((N, N), v) for b, v in {**CLEAR, 4: 0}.items()}
    now[4] = nir.copy()
    for b in now:
        now[b][: N // 2 - 2, :] = CLOUD[b]
    pair = pair_ndvi(_box(tmp_path, _product(now)), _box(tmp_path, _product({**CLEAR, 4: nir})))
    assert pair is not None and pair[0] == pytest.approx(pair[1])


@pytest.mark.parametrize(
    "bands",
    [CLOUD, {2: 1420, 3: 1700, 4: 2200}, {2: 400, 3: 300, 4: 200}],
    ids=["cloud", "thin-haze", "water-or-shadow"],
)
def test_unusable_box_is_missing(tmp_path, bands):
    assert _self_ndvi(tmp_path, _product(bands)) is None


def test_zone_outside_scene_is_missing(tmp_path):
    assert _self_ndvi(tmp_path, _product(CLEAR), FAR) is None


def test_unexpected_product_is_refused(tmp_path):
    with pytest.raises(ValueError, match="ScaleFactor"):
        _box(tmp_path, _product(CLEAR, meta=META.replace("0.0001", "0.01")))
    with pytest.raises(ValueError, match="projection"):
        _box(tmp_path, _product(CLEAR, projection=1))
    with pytest.raises(ValueError, match="BAND4"):
        _box(tmp_path, _product({2: 700, 3: 1000}))
    with pytest.raises(ValueError, match="zip"):
        _box(tmp_path, b"<html>maintenance</html>")


# --- fake API ---------------------------------------------------------------------


def _scene(day: str, path: int, nir: int | None, sat: int = 1) -> tuple:
    """nir None = listed as available, but the download answers 404 (seen live)."""
    return day, str(path), COLLECTIONS[sat], None if nir is None else {**CLEAR, 4: nir}


class FakeApi:
    def __init__(self, items: dict[str, tuple]):
        self.items = items
        self.calls: list[str] = []
        self.searches: list[dict] = []
        self.downloads: list[str] = []
        self.expires_in = 1200
        self.throttle = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(path)
        if path == "/auth/token":
            self.calls[-1] += ":" + json.loads(request.content)["grant_type"]
            body = {"access_token": "acc", "refresh_token": "ref", "expires_in": self.expires_in}
            return httpx.Response(200, json=body)
        if path == "/auth/logout":
            assert request.headers["Authorization"] == "Bearer ref"
            return httpx.Response(200, json={})
        assert request.headers["Authorization"] == "Bearer acc"
        if path == "/data/search":
            body = json.loads(request.content)
            self.searches.append(body)
            lo, hi = (d[:10] for d in body["datetime"].split("/"))
            feats = [
                {
                    "id": i,
                    "collection": coll,
                    "properties": {"datetime": f"{d}T00:00:00Z", "Path": track},
                }
                for i, (d, track, coll, _) in self.items.items()
                if lo <= d <= hi
            ]
            if not feats:
                return httpx.Response(
                    404, json={"ErrorCode": "404", "Description": "NO RESULTS FOUND"}
                )
            return httpx.Response(200, json={"type": "FeatureCollection", "features": feats})
        assert path == "/download"
        if self.throttle:
            self.throttle -= 1
            return httpx.Response(429, headers={"x-ratelimit-reset": "7"})
        item = request.url.params["id"]
        assert request.url.params["collection"] == self.items[item][2]
        self.downloads.append(item)
        bands = self.items[item][3]
        return (
            httpx.Response(404) if bands is None else httpx.Response(200, content=_product(bands))
        )


# NDVI: nir 3000 -> 0.5, 2000 -> 1/3, 1500 -> 0.2
ITEMS = {
    "now96": _scene("2026-12-12", 96, 2000),
    "now97": _scene("2026-12-10", 97, 3000),
    "now95": _scene("2026-12-08", 95, 1500),
    "then95": _scene("2025-12-10", 95, 3000),
    "then96": _scene("2025-12-14", 96, 3000),
    "then97": _scene("2025-12-12", 97, 3000),
}


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(bhoonidhi, "_sleep", slept.append)
    return slept


def _fetch(api: FakeApi, zones=(ZONE,)):
    return BhoonidhiNdviConnector().fetch_raw(
        zones=list(zones),
        as_of=date(2026, 12, 19),
        days=45,
        settings=_creds(),
        transport=httpx.MockTransport(api),
    )


def test_reading_is_the_median_of_matched_pairs():
    """One odd scene must not decide the reading (seen live: single pairs vary by 0.1)."""
    api = FakeApi(ITEMS)
    (rec,) = _fetch(api)
    assert rec["anomaly"] == pytest.approx(1 / 3 - 0.5, abs=1e-3)
    assert rec["on_date"] == "2026-12-12"
    assert [p["path"] for p in rec["pairs"]] == ["96", "97", "95"]
    assert rec["pairs"][0]["baseline_date"] == "2025-12-14"
    assert api.calls[-1] == "/auth/logout"
    q = api.searches[0]
    assert q["collections"] == list(COLLECTIONS)
    assert q["intersects"] == {"type": "Point", "coordinates": [73.79, 20.0]}
    assert q["filter"] == {"op": "eq", "args": [{"property": "Online"}, "Y"]}


def test_never_pairs_across_tracks_or_satellites():
    items = {
        **ITEMS,
        "then96": _scene("2025-12-14", 98, 3000),
        "then97": _scene("2025-12-12", 97, 3000, sat=0),
    }
    api = FakeApi(items)
    (rec,) = _fetch(api)
    assert [p["path"] for p in rec["pairs"]] == ["95"]
    assert sorted(api.downloads) == ["now95", "then95"]


def test_fewer_than_three_pairs_is_missing():
    api = FakeApi({k: v for k, v in ITEMS.items() if k != "then97"})
    (rec,) = _fetch(api)
    assert len(rec["pairs"]) == 2 and rec["anomaly"] is None


def test_listed_but_undownloadable_scene_is_skipped_cheaply():
    items = {
        **ITEMS,
        "nowX": _scene("2026-12-14", 94, 2000),
        "thenX": _scene("2025-12-14", 94, None),
    }
    api = FakeApi(items)
    (rec,) = _fetch(api)
    assert rec["anomaly"] is not None and rec["unavailable"] == 1
    assert "nowX" not in api.downloads  # last year is tried first


def test_rate_limit_is_waited_out(waits):
    api = FakeApi(ITEMS)
    api.throttle = 2
    (rec,) = _fetch(api)
    assert rec["anomaly"] is not None and waits == [8.0, 8.0]


def test_refused_login_on_download_is_an_error():
    api = FakeApi(ITEMS)

    def deny(request):
        return httpx.Response(403) if request.url.path == "/download" else api(request)

    with pytest.raises(httpx.HTTPStatusError):
        BhoonidhiNdviConnector().fetch_raw(
            zones=[ZONE],
            as_of=date(2026, 12, 19),
            days=45,
            settings=_creds(),
            transport=httpx.MockTransport(deny),
        )


def test_zones_share_downloads():
    api = FakeApi(ITEMS)
    twin = SupplyZone("nashik-grape", "Nashik", "Maharashtra", 20.0, 73.79)
    assert len(_fetch(api, (ZONE, twin))) == 2
    assert len(api.downloads) == len(set(api.downloads)) == 6


def test_download_effort_is_capped():
    items = {}
    for d in range(1, 12):
        items[f"n{d}"] = _scene(f"2026-12-{d:02d}", d, 2000)
        items[f"t{d}"] = _scene(f"2025-12-{d:02d}", d, 3000)
    (rec,) = _fetch(api := FakeApi(items))
    assert len(rec["pairs"]) == 5 and len(api.downloads) == 10
    cloudy = {k: (*v[:3], CLOUD) for k, v in items.items()}
    (rec,) = _fetch(api := FakeApi(cloudy))
    assert rec["pairs"] == []
    assert len(api.downloads) == 8  # a cloudy year-ago scene saves this year's download


def test_nothing_found_is_missing_not_an_error():
    api = FakeApi({})
    (rec,) = _fetch(api)
    assert rec["anomaly"] is None and api.downloads == []


def test_expiring_token_is_refreshed_not_relogged():
    api = FakeApi(ITEMS)
    api.expires_in = 1
    _fetch(api)
    assert api.calls.count("/auth/token:password") == 1
    assert api.calls.count("/auth/token:refresh_token") >= 1


def test_unconfigured_makes_no_request():
    conn = BhoonidhiNdviConnector()
    assert not conn.enabled(_settings())
    assert conn.enabled(_creds())
    with pytest.raises(RuntimeError, match="No request was made"):
        conn.fetch_raw(zones=[ZONE], as_of=date(2026, 12, 19), days=45, settings=_settings())


# --- ingest ------------------------------------------------------------------------


def _rec(**kw) -> dict:
    pair = {"path": "96", "on_date": "2026-12-09", "baseline_date": "2025-12-10"}
    return {
        "zone": "nashik-onion",
        "district": "Nashik",
        "on_date": "2026-12-09",
        "anomaly": -0.1,
        "pairs": [{**pair, "change": c} for c in (-0.2, -0.1, 0.05)],
        "unavailable": 0,
        **kw,
    }


def test_ingest_stores_separate_kind_with_credit(session):
    assert BhoonidhiNdviConnector().ingest(session, [_rec()], mode="api").accepted == 1
    row = session.scalar(select(ContextSignal))
    assert row.signal_type == "ndvi_anomaly_awifs"
    assert float(row.value_numeric) == pytest.approx(-0.1)
    assert "National Remote Sensing Centre, ISRO" in row.source
    assert "3 matched pairs" in row.value_text
    assert "-0.200 to +0.050" in row.value_text  # the spread is part of the reading


def test_ingest_missing_is_rejected_and_rerun_adds_nothing(session):
    conn = BhoonidhiNdviConnector()
    missing = _rec(anomaly=None, on_date=None, pairs=[])
    res = conn.ingest(session, [_rec(), _rec(), missing], mode="api")
    assert res.accepted == 1
    assert res.reason_counts == {"already_stored": 1, "too_few_clear_pairs": 1}
    assert conn.ingest(session, [_rec()], mode="api").accepted == 0


def test_signal_is_visible_but_never_scored(session):
    BhoonidhiNdviConnector().ingest(session, [_rec()], mode="api")
    assert observed_supply_counts(session) == {"ndvi_anomaly_awifs": 1}
    assert all("ndvi_anomaly_awifs" not in kinds for kinds in STEP_SIGNALS.values())
    assert [s.finding for s in build_chain(collect_signals(session))] == [
        s.finding for s in build_chain([])
    ]


# --- surfaces ------------------------------------------------------------------------


def test_feed_status_follows_credentials():
    off = {f.name: f for f in collect_feed_status(_settings())}["bhoonidhi-ndvi"]
    assert not off.configured and "not configured" in off.state
    assert "VERVANA_BHOONIDHI_USER_ID" in off.hint
    on = {f.name: f for f in collect_feed_status(_creds())}["bhoonidhi-ndvi"]
    assert on.configured and "supply bhoonidhi-ndvi" in on.hint


def test_cli_needs_a_zone_or_all_and_a_login(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from vervana.cli import app

    monkeypatch.setenv("VERVANA_DATABASE_URL", f"sqlite:///{tmp_path / 's.sqlite3'}")
    monkeypatch.setenv("VERVANA_BHOONIDHI_USER_ID", "")
    monkeypatch.setenv("VERVANA_BHOONIDHI_PASSWORD", "")
    bare = CliRunner().invoke(app, ["supply", "bhoonidhi-ndvi"])
    assert bare.exit_code == 1 and "--all" in bare.output
    one = CliRunner().invoke(app, ["supply", "bhoonidhi-ndvi", "--zone", "nashik-onion"])
    assert one.exit_code == 1 and "No request was made" in one.output
