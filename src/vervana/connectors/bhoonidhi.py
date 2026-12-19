"""Bhoonidhi (ISRO/NRSC) crop-greenness feed: EOS-06 OCM-3 8-day NDVI composites.

API: https://bhoonidhi.nrsc.gov.in/bhoonidhi-api/ - needs a registered Bhoonidhi
login with API access. Unlike the Copernicus feed there is no statistics endpoint,
so the national composite is downloaded and averaged here.

- no credentials, no request; nothing is simulated
- images live in a temporary folder and are deleted: the licence permits derived
  products and excludes internet hosting of the originals
- rows are a cross-check on Sentinel-2 and are not scored by the chain
- request shapes follow the published specification and have NOT yet been run
  against a live account
"""

from __future__ import annotations

import shutil
import tempfile
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from vervana.config import Settings, get_settings
from vervana.connectors.base import Connector, IngestResult
from vervana.models.context import ContextSignal
from vervana.supply.ndvi import anomaly_value
from vervana.supply.ocm3 import OCM3_SIGNAL_KIND, OCM3_SOURCE, OCM3_SOURCE_URL, load_raster
from vervana.supply.zones import SupplyZone

COLLECTION = "EOS-06_OCM-LAC_NDVI_8day_360m"

#: How far from the same date last year the baseline composite may be.
BASELINE_TOLERANCE_DAYS = 8

#: Refresh the (20-minute) access token this long before it expires.
TOKEN_MARGIN_SECONDS = 60


def _item_date(item: dict) -> date:
    props = item.get("properties") or {}
    stamp = props.get("datetime") or props.get("start_datetime")
    if not stamp:
        raise RuntimeError(f"Bhoonidhi item {item.get('id')} carries no date")
    return date.fromisoformat(str(stamp)[:10])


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

    def search(self, date_from: date, date_to: date) -> list[dict]:
        """Directly downloadable composites in a date range."""
        resp = self._http.post(
            "/data/search",
            headers=self._auth(),
            json={
                "collections": [COLLECTION],
                "datetime": f"{date_from.isoformat()}T00:00:00Z/{date_to.isoformat()}T23:59:59Z",
                "filter": {"op": "eq", "args": [{"property": "Online"}, "Y"]},
                "filter-lang": "cql2-json",
                "limit": 100,
            },
        )
        resp.raise_for_status()
        return resp.json().get("features", [])

    def download(self, item_id: str, folder: Path) -> Path:
        """Download one product and return the path of its GeoTIFF."""
        raw = folder / "product"
        with self._http.stream(
            "GET",
            "/download",
            headers=self._auth(),
            params={"id": item_id, "collection": COLLECTION},
        ) as resp:
            resp.raise_for_status()
            with raw.open("wb") as fh:
                for chunk in resp.iter_bytes():
                    fh.write(chunk)
        with raw.open("rb") as fh:
            magic = fh.read(4)
        if magic in (b"II*\x00", b"MM\x00*"):
            return raw
        if not zipfile.is_zipfile(raw):
            raise RuntimeError("Bhoonidhi download is neither a GeoTIFF nor a zip archive")
        with zipfile.ZipFile(raw) as zf:
            tifs = [n for n in zf.namelist() if n.lower().endswith((".tif", ".tiff"))]
            if len(tifs) != 1:
                raise RuntimeError(f"expected one GeoTIFF in the Bhoonidhi archive, found {tifs}")
            out = folder / "image.tif"  # fixed name: archive paths are never trusted
            with zf.open(tifs[0]) as src, out.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        return out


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
        """Zone NDVI means for the latest composite and its year-ago counterpart."""
        settings = settings or get_settings()
        if not self.enabled(settings):
            raise RuntimeError(
                "bhoonidhi-ndvi is not configured: register at bhoonidhi.nrsc.gov.in, ask "
                "NRSC for API access, and set VERVANA_BHOONIDHI_USER_ID / "
                "VERVANA_BHOONIDHI_PASSWORD. No request was made."
            )
        with BhoonidhiClient(settings, transport) as client:
            recent = client.search(as_of - timedelta(days=days), as_of)
            if not recent:
                raise RuntimeError(f"no Bhoonidhi NDVI composite in the last {days} days")
            current = max(recent, key=_item_date)
            current_date = _item_date(current)

            target = current_date - timedelta(days=365)
            tolerance = timedelta(days=BASELINE_TOLERANCE_DAYS)
            past = client.search(target - tolerance, target + tolerance)
            if not past:
                raise RuntimeError(f"no year-ago Bhoonidhi composite near {target}")
            baseline = min(past, key=lambda i: abs(_item_date(i) - target))

            current_means = self._zone_means(client, current["id"], zones)
            baseline_means = self._zone_means(client, baseline["id"], zones)
        return [
            {
                "zone": z.zone,
                "district": z.district,
                "state": z.state,
                "on_date": current_date.isoformat(),
                "baseline_date": _item_date(baseline).isoformat(),
                "current_mean": now,
                "baseline_mean": then,
            }
            for z, now, then in zip(zones, current_means, baseline_means, strict=True)
        ]

    @staticmethod
    def _zone_means(
        client: BhoonidhiClient, item_id: str, zones: list[SupplyZone]
    ) -> list[float | None]:
        with tempfile.TemporaryDirectory(prefix="vervana-bhoonidhi-") as tmp:
            raster = load_raster(client.download(item_id, Path(tmp)))
            return [raster.box_mean(z.lat, z.lon)[0] for z in zones]

    # -- ingest (offline-testable) -------------------------------------------
    def ingest(self, session: Session, records: list[dict], *, mode: str = "api") -> IngestResult:
        """Zone records -> one ndvi_anomaly_ocm3 row per district and composite."""
        result = IngestResult(rows_in=len(records))
        for rec in records:
            current, baseline = rec["current_mean"], rec["baseline_mean"]
            if current is None or baseline is None:
                result.reject("too_cloudy_or_outside_image", rec)
                continue
            on_date = date.fromisoformat(rec["on_date"])
            already = session.scalar(
                select(ContextSignal.id).where(
                    ContextSignal.signal_type == OCM3_SIGNAL_KIND,
                    ContextSignal.region == rec["district"],
                    ContextSignal.on_date == on_date,
                )
            )
            if already is not None:
                result.reject("already_stored", rec)
                continue
            session.add(
                ContextSignal(
                    signal_type=OCM3_SIGNAL_KIND,
                    region=rec["district"],
                    on_date=on_date,
                    value_numeric=anomaly_value(current, baseline),
                    value_text=(
                        f"zone {rec['zone']}: {current:.3f} vs "
                        f"{baseline:.3f} on {rec['baseline_date']}"
                    ),
                    source=OCM3_SOURCE,
                    source_url=OCM3_SOURCE_URL,
                )
            )
            session.flush()
            result.accept()
        return result
