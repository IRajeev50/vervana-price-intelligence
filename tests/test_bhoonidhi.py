"""Bhoonidhi EOS-06 OCM-3 NDVI feed: offline tests against NRSC's published spec."""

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
from vervana.connectors.bhoonidhi import BhoonidhiClient, BhoonidhiNdviConnector
from vervana.intelligence import build_chain
from vervana.intelligence.signals import STEP_SIGNALS, collect_signals
from vervana.models.context import ContextSignal
from vervana.supply.feeds import collect_feed_status, observed_supply_counts
from vervana.supply.ocm3 import load_raster
from vervana.supply.zones import SupplyZone

WEST, NORTH, RES = 73.0, 21.0, 0.01
ZONE = SupplyZone("nashik-onion", "Nashik", "Maharashtra", 20.0, 73.79, ["Onion"])


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def _creds() -> Settings:
    return _settings(bhoonidhi_user_id="test-user", bhoonidhi_password="test-pass")


def _tiff(path: Path, pixels: np.ndarray, *, geo: bool = True) -> Path:
    info = TiffImagePlugin.ImageFileDirectory_v2()
    if geo:
        info[33550] = (RES, RES, 0.0)
        info.tagtype[33550] = 12
        info[33922] = (0.0, 0.0, 0.0, WEST, NORTH, 0.0)
        info.tagtype[33922] = 12
    Image.fromarray(pixels).save(path, tiffinfo=info)
    return path


def _grid(dn: int) -> np.ndarray:
    return np.full((200, 200), dn, dtype=np.uint8)


# --- raster reading ---------------------------------------------------------


def test_scale_factor_applied(tmp_path):
    mean, clear = load_raster(_tiff(tmp_path / "a.tif", _grid(100))).box_mean(ZONE.lat, ZONE.lon)
    assert mean == pytest.approx(0.5)
    assert clear == 1.0


def test_reads_the_box_at_the_zone_not_elsewhere(tmp_path):
    px = _grid(20)
    # lat 20.0 is row 100, lon 73.79 is column 79; the box is +/- 5 pixels.
    px[94:107, 73:86] = 160
    mean, _ = load_raster(_tiff(tmp_path / "a.tif", px)).box_mean(ZONE.lat, ZONE.lon)
    assert mean == pytest.approx(0.8)


def test_cloud_snow_and_background_are_excluded(tmp_path):
    px = _grid(100)
    px[98, 75:83] = 250
    px[99, 75:83] = 240
    px[100, 75:83] = 255
    mean, clear = load_raster(_tiff(tmp_path / "a.tif", px)).box_mean(ZONE.lat, ZONE.lon)
    assert mean == pytest.approx(0.5)
    assert 0.5 < clear < 1.0


def test_mostly_cloudy_box_is_missing(tmp_path):
    px = _grid(250)
    px[100, 79] = 100
    mean, clear = load_raster(_tiff(tmp_path / "a.tif", px)).box_mean(ZONE.lat, ZONE.lon)
    assert mean is None
    assert clear < 0.5


def test_zone_outside_image_is_missing(tmp_path):
    assert load_raster(_tiff(tmp_path / "a.tif", _grid(100))).box_mean(10.0, 60.0) == (None, 0.0)


def test_unexpected_raster_is_refused(tmp_path):
    with pytest.raises(ValueError, match="georeferenc"):
        load_raster(_tiff(tmp_path / "a.tif", _grid(100), geo=False)).box_mean(20.0, 73.79)
    wide = _tiff(tmp_path / "b.tif", np.full((200, 200), 100, dtype=np.uint16))
    with pytest.raises(ValueError, match="8-bit"):
        load_raster(wide)


# --- fake API ----------------------------------------------------------------


class FakeApi:
    """Answers per the published interface; records every request."""

    def __init__(self, tmp_path: Path, items: dict[str, tuple[str, int]], zipped: bool = False):
        self.items, self.zipped, self.tmp = items, zipped, tmp_path
        self.calls: list[str] = []
        self.searches: list[dict] = []
        self.expires_in = 1200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(path)
        if path == "/auth/token":
            self.calls[-1] += ":" + json.loads(request.content)["grant_type"]
            return httpx.Response(
                200,
                json={
                    "access_token": "acc",
                    "refresh_token": "ref",
                    "expires_in": self.expires_in,
                },
            )
        if path == "/auth/logout":
            assert request.headers["Authorization"] == "Bearer ref"
            return httpx.Response(200, json={})
        assert request.headers["Authorization"] == "Bearer acc"
        if path == "/data/search":
            body = json.loads(request.content)
            self.searches.append(body)
            lo, hi = (d[:10] for d in body["datetime"].split("/"))
            feats = [
                {"id": i, "properties": {"datetime": f"{d}T00:00:00Z"}}
                for i, (d, _) in self.items.items()
                if lo <= d <= hi
            ]
            return httpx.Response(200, json={"type": "FeatureCollection", "features": feats})
        if path == "/download":
            dn = self.items[request.url.params["id"]][1]
            data = _tiff(self.tmp / "src.tif", _grid(dn)).read_bytes()
            if self.zipped:
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as zf:
                    zf.writestr("prod/ndvi.tif", data)
                    zf.writestr("prod/meta.txt", "x")
                data = buf.getvalue()
            return httpx.Response(200, content=data)
        return httpx.Response(404)


ITEMS = {
    "old": ("2026-12-01", 10),
    "latest": ("2026-12-09", 80),
    "year-ago": ("2025-12-10", 100),
    "year-ago-far": ("2025-12-02", 10),
}


def _fetch(api: FakeApi, zones=(ZONE,)):
    return BhoonidhiNdviConnector().fetch_raw(
        zones=list(zones),
        as_of=date(2026, 12, 19),
        days=45,
        settings=_creds(),
        transport=httpx.MockTransport(api),
    )


@pytest.mark.parametrize("zipped", [False, True])
def test_fetch_compares_latest_with_nearest_year_ago(tmp_path, zipped):
    api = FakeApi(tmp_path, ITEMS, zipped=zipped)
    second = SupplyZone("other", "Other", "X", 20.2, 73.5)
    recs = _fetch(api, (ZONE, second))
    assert [r["district"] for r in recs] == ["Nashik", "Other"]
    assert recs[0]["current_mean"] == pytest.approx(0.4)
    assert recs[0]["baseline_mean"] == pytest.approx(0.5)
    assert recs[0]["on_date"] == "2026-12-09"
    assert recs[0]["baseline_date"] == "2025-12-10"
    # two national files serve every zone; one login; session closed
    assert api.calls.count("/download") == 2
    assert api.calls.count("/auth/token:password") == 1
    assert api.calls[-1] == "/auth/logout"
    assert api.searches[0]["collections"] == ["EOS-06_OCM-LAC_NDVI_8day_360m"]
    assert api.searches[0]["filter"] == {"op": "eq", "args": [{"property": "Online"}, "Y"]}


def test_no_year_ago_image_fails_before_downloading(tmp_path):
    api = FakeApi(tmp_path, {"latest": ("2026-12-09", 80)})
    with pytest.raises(RuntimeError, match="year-ago"):
        _fetch(api)
    assert "/download" not in api.calls
    assert api.calls[-1] == "/auth/logout"


def test_no_recent_image_says_so(tmp_path):
    with pytest.raises(RuntimeError, match="no .*composite"):
        _fetch(FakeApi(tmp_path, {}))


def test_expiring_token_is_refreshed_not_relogged(tmp_path):
    api = FakeApi(tmp_path, ITEMS)
    api.expires_in = 1
    _fetch(api)
    assert api.calls.count("/auth/token:password") == 1
    assert api.calls.count("/auth/token:refresh_token") >= 1


def test_download_that_is_not_an_image_is_refused(tmp_path):
    def handler(request):
        if request.url.path == "/auth/token":
            return httpx.Response(
                200, json={"access_token": "a", "refresh_token": "r", "expires_in": 1200}
            )
        return httpx.Response(200, content=b"<html>maintenance</html>")

    with BhoonidhiClient(_creds(), transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RuntimeError, match="neither"):
            client.download("x", tmp_path)


def test_unconfigured_makes_no_request(tmp_path):
    conn = BhoonidhiNdviConnector()
    assert not conn.enabled(_settings())
    assert conn.enabled(_creds())
    with pytest.raises(RuntimeError, match="No request was made"):
        conn.fetch_raw(zones=[ZONE], as_of=date(2026, 12, 19), days=45, settings=_settings())


# --- ingest --------------------------------------------------------------------


def _rec(**kw) -> dict:
    return {
        "zone": "nashik-onion",
        "district": "Nashik",
        "on_date": "2026-12-09",
        "baseline_date": "2025-12-10",
        "current_mean": 0.4,
        "baseline_mean": 0.5,
        **kw,
    }


def test_ingest_stores_separate_kind_with_credit(session):
    res = BhoonidhiNdviConnector().ingest(session, [_rec()], mode="api")
    assert res.accepted == 1
    row = session.scalar(select(ContextSignal))
    assert row.signal_type == "ndvi_anomaly_ocm3"
    assert float(row.value_numeric) == pytest.approx(-0.1)
    assert "National Remote Sensing Centre, ISRO" in row.source
    assert "0.400" in row.value_text and "2025-12-10" in row.value_text


def test_ingest_missing_is_rejected_and_rerun_adds_nothing(session):
    conn = BhoonidhiNdviConnector()
    res = conn.ingest(session, [_rec(), _rec(), _rec(current_mean=None)], mode="api")
    assert res.accepted == 1
    assert res.reason_counts == {"already_stored": 1, "too_cloudy_or_outside_image": 1}
    assert conn.ingest(session, [_rec()], mode="api").accepted == 0


def test_signal_is_visible_but_never_scored(session):
    BhoonidhiNdviConnector().ingest(session, [_rec()], mode="api")
    assert observed_supply_counts(session) == {"ndvi_anomaly_ocm3": 1}
    assert all("ndvi_anomaly_ocm3" not in kinds for kinds in STEP_SIGNALS.values())
    assert [s.finding for s in build_chain(collect_signals(session))] == [
        s.finding for s in build_chain([])
    ]


# --- surfaces ---------------------------------------------------------------------


def test_feed_status_follows_credentials():
    off = {f.name: f for f in collect_feed_status(_settings())}["bhoonidhi-ndvi"]
    assert not off.configured and "not configured" in off.state
    assert "VERVANA_BHOONIDHI_USER_ID" in off.hint
    on = {f.name: f for f in collect_feed_status(_creds())}["bhoonidhi-ndvi"]
    assert on.configured and "supply bhoonidhi-ndvi" in on.hint


def test_cli_without_login_exits_cleanly(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from vervana.cli import app

    monkeypatch.setenv("VERVANA_DATABASE_URL", f"sqlite:///{tmp_path / 's.sqlite3'}")
    monkeypatch.setenv("VERVANA_BHOONIDHI_USER_ID", "")
    monkeypatch.setenv("VERVANA_BHOONIDHI_PASSWORD", "")
    result = CliRunner().invoke(app, ["supply", "bhoonidhi-ndvi"])
    assert result.exit_code == 1
    assert "No request was made" in result.output
