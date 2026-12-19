"""Bhoonidhi (ISRO/NRSC) crop-greenness feed: ResourceSat-2/2A AWiFS scenes.

API: https://bhoonidhi.nrsc.gov.in/bhoonidhi-api/ - needs a registered Bhoonidhi
login. There is no statistics endpoint, so whole scenes (~330 MB) are downloaded
and averaged here.

- no credentials, no request; nothing is simulated
- scenes live in a temporary folder, one at a time, and are deleted: the licence
  permits derived products and excludes internet hosting of the originals
- rows are a cross-check on Sentinel-2 and are not scored by the chain
"""

from __future__ import annotations

import statistics
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from vervana.config import Settings, get_settings
from vervana.connectors.base import Connector, IngestResult
from vervana.models.context import ContextSignal
from vervana.supply.awifs import (
    AWIFS_SIGNAL_KIND,
    AWIFS_SOURCE,
    AWIFS_SOURCE_URL,
    Box,
    pair_ndvi,
    read_boxes,
)
from vervana.supply.ndvi import anomaly_value
from vervana.supply.zones import SupplyZone

COLLECTIONS = ("ResourceSat-2_AWIFS_BOA", "ResourceSat-2A_AWIFS_BOA")

#: How far from the same date last year the baseline scene may be.
BASELINE_TOLERANCE_DAYS = 16

#: The reading is the median of this many year-on-year pairs, and is missing below the
#: minimum. Checked over Nashik on 2026-12-19: single pairs ranged from -0.12 to -0.01
#: where MODIS showed about -0.045, so one pair is not evidence of anything.
TARGET_PAIRS = 5
MIN_PAIRS = 3

#: Pairs tried per zone before giving up on cloud (up to two ~330 MB scenes each).
MAX_PAIRS_TRIED = 8

#: NRSC allows 5 downloads a minute and answers 429 beyond that.
MAX_RATE_LIMIT_WAITS = 5
_sleep = time.sleep

#: Refresh the (20-minute) access token this long before it expires.
TOKEN_MARGIN_SECONDS = 60


def _item_date(item: dict) -> date:
    props = item.get("properties") or {}
    stamp = props.get("datetime") or props.get("start_datetime")
    if not stamp:
        raise RuntimeError(f"Bhoonidhi item {item.get('id')} carries no date")
    return date.fromisoformat(str(stamp)[:10])


def _track(item: dict) -> tuple[str, str]:
    """Satellite and path: scenes sharing both see the ground from the same angle."""
    return item["collection"], str((item.get("properties") or {}).get("Path"))


def _off_centre(item: dict, zone: SupplyZone) -> float:
    box = item.get("bbox")
    if not box:
        return 0.0
    return abs((box[0] + box[2]) / 2 - zone.lon) + abs((box[1] + box[3]) / 2 - zone.lat)


class SceneUnavailable(Exception):
    """Listed as downloadable, but the server does not hand it over."""


class BhoonidhiClient:
    """One login session. Use as a context manager: NRSC caps active sessions."""

    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        self._settings = settings
        self._http = httpx.Client(
            base_url=settings.bhoonidhi_api_url, timeout=120.0, transport=transport
        )
        self._access = ""
        self._refresh = ""
        self._expires_at = 0.0

    def __enter__(self) -> BhoonidhiClient:
        try:
            self._token(grant_type="password", password=self._settings.bhoonidhi_password)
        except BaseException:
            self._http.close()
            raise
        return self

    def __exit__(self, *exc) -> None:
        try:
            self._http.post("/auth/logout", headers={"Authorization": f"Bearer {self._refresh}"})
        except httpx.HTTPError:
            pass  # the session expires by itself; never mask the real result
        finally:
            self._http.close()

    def _token(self, **grant) -> None:
        resp = self._http.post(
            "/auth/token", json={"userId": self._settings.bhoonidhi_user_id, **grant}
        )
        resp.raise_for_status()
        body = resp.json()
        self._access = body["access_token"]
        self._refresh = body["refresh_token"]
        self._expires_at = time.monotonic() + float(body["expires_in"])

    def _auth(self) -> dict[str, str]:
        if time.monotonic() > self._expires_at - TOKEN_MARGIN_SECONDS:
            self._token(grant_type="refresh_token", refresh_token=self._refresh)
        return {"Authorization": f"Bearer {self._access}"}

    def search(self, zone: SupplyZone, date_from: date, date_to: date) -> list[dict]:
        """Directly downloadable scenes covering a zone's centre in a date range."""
        resp = self._http.post(
            "/data/search",
            headers=self._auth(),
            json={
                "collections": list(COLLECTIONS),
                "intersects": {"type": "Point", "coordinates": [zone.lon, zone.lat]},
                "datetime": f"{date_from.isoformat()}T00:00:00Z/{date_to.isoformat()}T23:59:59Z",
                "filter": {"op": "eq", "args": [{"property": "Online"}, "Y"]},
                "filter-lang": "cql2-json",
                "limit": 500,
            },
        )
        if resp.status_code == 404 and "NO RESULTS" in resp.text:
            return []  # the API answers an empty search with a 404
        resp.raise_for_status()
        return resp.json().get("features", [])

    def download(self, item: dict, path: Path) -> None:
        for _ in range(MAX_RATE_LIMIT_WAITS + 1):
            with self._http.stream(
                "GET",
                "/download",
                headers=self._auth(),
                params={"id": item["id"], "collection": item["collection"]},
            ) as resp:
                if resp.status_code == 429:
                    wait = float(resp.headers.get("x-ratelimit-reset", 60)) + 1
                elif resp.status_code == 404:
                    raise SceneUnavailable(item["id"])
                else:
                    resp.raise_for_status()
                    with path.open("wb") as fh:
                        for chunk in resp.iter_bytes():
                            fh.write(chunk)
                    return
            _sleep(wait)
        raise RuntimeError("Bhoonidhi kept refusing downloads (rate limit); try again later")


class _SceneReader:
    """Scene cut-outs; each scene is downloaded once and read for every zone."""

    def __init__(self, client: BhoonidhiClient, zones: list[SupplyZone]):
        self._client = client
        self._zones = zones
        self._boxes: dict[str, dict[str, Box] | None] = {}

    def box(self, zone: SupplyZone, item: dict) -> Box | None:
        """The zone's cut-out, or None if the scene cannot be downloaded."""
        key = item["id"]
        if key not in self._boxes:
            with tempfile.TemporaryDirectory(prefix="vervana-bhoonidhi-") as tmp:
                path = Path(tmp) / "product.zip"
                try:
                    self._client.download(item, path)
                    self._boxes[key] = read_boxes(path, self._zones)
                except (SceneUnavailable, httpx.TransportError):
                    self._boxes[key] = None
        boxes = self._boxes[key]
        return boxes[zone.zone] if boxes else None


class BhoonidhiNdviConnector(Connector):
    name = "bhoonidhi-ndvi"

    def enabled(self, settings: Settings | None = None) -> bool:
        settings = settings or get_settings()
        return (
            super().enabled(settings)
            and bool(settings.bhoonidhi_user_id)
            and bool(settings.bhoonidhi_password)
        )

    # -- network ------------------------------------------------------------
    def fetch_raw(
        self,
        *,
        zones: list[SupplyZone],
        as_of: date,
        days: int,
        settings: Settings | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> list[dict]:
        """Per zone: the median year-on-year change over matched pairs of scenes."""
        settings = settings or get_settings()
        if not self.enabled(settings):
            raise RuntimeError(
                "bhoonidhi-ndvi is not configured: register at bhoonidhi.nrsc.gov.in "
                "and set VERVANA_BHOONIDHI_USER_ID / "
                "VERVANA_BHOONIDHI_PASSWORD. No request was made."
            )
        with BhoonidhiClient(settings, transport) as client:
            reader = _SceneReader(client, zones)
            return [self._zone_record(client, reader, z, as_of, days) for z in zones]

    @staticmethod
    def _zone_record(
        client: BhoonidhiClient, reader: _SceneReader, zone: SupplyZone, as_of: date, days: int
    ) -> dict:
        year = timedelta(days=365)
        slack = timedelta(days=BASELINE_TOLERANCE_DAYS)
        first = as_of - timedelta(days=days)
        recent = client.search(zone, first, as_of)
        past = client.search(zone, first - year - slack, as_of - year + slack) if recent else []

        # One scene per satellite, track and day: the best centred of its overlapping parts.
        scenes: dict[tuple, dict] = {}
        for item in sorted(recent, key=lambda i: _off_centre(i, zone)):
            scenes.setdefault((_item_date(item), *_track(item)), item)

        pairs: list[dict] = []
        tried = unavailable = 0
        for item in sorted(scenes.values(), key=_item_date, reverse=True):
            if len(pairs) == TARGET_PAIRS or tried == MAX_PAIRS_TRIED:
                break
            on_date = _item_date(item)
            target = on_date - year
            matches = [
                p
                for p in past
                if _track(p) == _track(item) and abs(_item_date(p) - target) <= slack
            ]
            if not matches:
                continue
            match = min(matches, key=lambda p: (abs(_item_date(p) - target), _off_centre(p, zone)))
            # Last year first: older scenes are the ones that turn out to be missing,
            # and a cloudy one makes this year's download pointless.
            then = reader.box(zone, match)
            if then is None:
                unavailable += 1
                continue
            tried += 1
            if pair_ndvi(then, then) is None:
                continue
            now = reader.box(zone, item)
            if now is None:
                unavailable += 1
                continue
            means = pair_ndvi(now, then)
            if means is None:
                continue
            pairs.append(
                {
                    "path": _track(item)[1],
                    "on_date": on_date.isoformat(),
                    "baseline_date": _item_date(match).isoformat(),
                    "current_mean": means[0],
                    "baseline_mean": means[1],
                    "change": anomaly_value(*means),
                }
            )
        enough = len(pairs) >= MIN_PAIRS
        return {
            "zone": zone.zone,
            "district": zone.district,
            "on_date": pairs[0]["on_date"] if pairs else None,
            "anomaly": statistics.median(p["change"] for p in pairs) if enough else None,
            "pairs": pairs,
            "unavailable": unavailable,
        }

    # -- ingest (offline-testable) -------------------------------------------
    def ingest(self, session: Session, records: list[dict], *, mode: str = "api") -> IngestResult:
        """Zone records -> one ndvi_anomaly_awifs row per district and date."""
        result = IngestResult(rows_in=len(records))
        for rec in records:
            if rec["anomaly"] is None:
                result.reject("too_few_clear_pairs", rec)
                continue
            changes = [p["change"] for p in rec["pairs"]]
            on_date = date.fromisoformat(rec["on_date"])
            already = session.scalar(
                select(ContextSignal.id).where(
                    ContextSignal.signal_type == AWIFS_SIGNAL_KIND,
                    ContextSignal.region == rec["district"],
                    ContextSignal.on_date == on_date,
                )
            )
            if already is not None:
                result.reject("already_stored", rec)
                continue
            session.add(
                ContextSignal(
                    signal_type=AWIFS_SIGNAL_KIND,
                    region=rec["district"],
                    on_date=on_date,
                    value_numeric=rec["anomaly"],
                    value_text=(
                        f"zone {rec['zone']}: median of {len(changes)} matched pairs "
                        f"({min(changes):+.3f} to {max(changes):+.3f}) vs a year earlier"
                    ),
                    source=AWIFS_SOURCE,
                    source_url=AWIFS_SOURCE_URL,
                )
            )
            session.flush()
            result.accept()
        return result
