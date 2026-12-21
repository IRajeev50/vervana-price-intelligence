"""MODIS crop greenness backup feed: display only, never scored.

Fills the Intelligence page where the AWiFS feed has no recent reading. Reads NASA
MOD09A1 (Terra) and MYD09A1 (Aqua) 8-day composites over the same ~10 km box as
the other feeds from the ORNL DAAC MODIS Web Service, which needs no login:
https://modis.ornl.gov/data/modis_webservice.html

Each composite in the window is paired with the composite of the same day of year
one year earlier (composites start on fixed days of the year), averaged over the
pixels clear in both. The reading is the median change over all pairs from both
satellites; fewer than MIN_PAIRS pairs and the district is reported missing.
"""

from __future__ import annotations

import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from vervana.connectors.base import Connector, IngestResult
from vervana.models.context import ContextSignal
from vervana.supply.modis import (
    MIN_PAIRS,
    MODIS_PRODUCTS,
    MODIS_SIGNAL_KIND,
    MODIS_SOURCE,
    MODIS_SOURCE_URL,
    Composite,
    pair_ndvi,
)
from vervana.supply.zones import SupplyZone

API_BASE = "https://modis.ornl.gov/rst/api/v1"
BANDS = ("sur_refl_b01", "sur_refl_b02", "sur_refl_state_500m")
#: Half-side of the box in km: 5 km each way, the same ~10 km box as the other feeds.
BOX_HALF_KM = 5
TIMEOUT_SECONDS = 120
RETRIES = 2
#: Requests for one point run this many at a time. ORNL takes 7-32 s per request
#: (measured 2026-12-21), so twelve in a row would take minutes per district.
REQUEST_WORKERS = 6


def _modis_date(day: date) -> str:
    return f"A{day.year}{day.timetuple().tm_yday:03d}"


def _year_earlier(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:  # 29 February
        return day - timedelta(days=366)


class FetchFailed(Exception):
    pass


class ModisNdviConnector(Connector):
    name = "modis-ndvi"
    #: Pause between retries; tests set it to 0.
    retry_pause_s: float = 5.0

    # -- network ------------------------------------------------------------
    def fetch_raw(
        self,
        *,
        zones: list[SupplyZone],
        as_of: date,
        days: int = 48,
        transport: httpx.BaseTransport | None = None,
    ) -> list[dict]:
        """One record per zone; zones at the same point share one fetch."""
        start, end = as_of - timedelta(days=days), as_of
        by_point: dict[tuple[float, float], dict] = {}
        with httpx.Client(
            transport=transport,
            timeout=TIMEOUT_SECONDS,
            headers={"Accept": "application/json"},
        ) as client:
            records = []
            for zone in zones:
                point = (zone.lat, zone.lon)
                if point not in by_point:
                    by_point[point] = self._point_reading(client, zone, start, end)
                records.append({"zone": zone.zone, "district": zone.district, **by_point[point]})
        return records

    def _point_reading(
        self, client: httpx.Client, zone: SupplyZone, start: date, end: date
    ) -> dict:
        windows = {"now": (start, end), "then": (_year_earlier(start), _year_earlier(end))}
        jobs = [(p, w, b) for p in MODIS_PRODUCTS for w in windows for b in BANDS]
        # Set by the first request that fails for good; the others stop before their
        # next attempt, so a failing point does not run (and retry) all twelve.
        stop = threading.Event()
        first_error: list[Exception] = []  # the real cause, not a "stopped" follow-on

        def fetch(job: tuple[str, str, str]) -> list[dict]:
            try:
                return self._get(client, job[0], zone, *windows[job[1]], job[2], stop=stop)
            except Exception as exc:
                if not stop.is_set():
                    first_error.append(exc)
                stop.set()
                raise

        try:
            pool = ThreadPoolExecutor(max_workers=REQUEST_WORKERS)
            try:
                futures = {job: pool.submit(fetch, job) for job in jobs}
                try:
                    answers = {job: f.result() for job, f in futures.items()}
                except Exception as exc:
                    raise (first_error[0] if first_error else exc) from None
            finally:
                # On a failure, drop the queued requests instead of waiting for them all:
                # a slow point must not outlive the caller's timeout and be retried twice.
                pool.shutdown(wait=True, cancel_futures=True)
            pairs = []
            for product in MODIS_PRODUCTS:
                now = self._composites({b: answers[(product, "now", b)] for b in BANDS})
                then = self._composites({b: answers[(product, "then", b)] for b in BANDS})
                for doy, (on_date, c_now) in now.items():
                    if doy not in then:
                        continue  # not published yet, or missing a year ago
                    baseline_date, c_then = then[doy]
                    means = pair_ndvi(c_now, c_then)
                    if means is None:
                        continue
                    pairs.append(
                        {
                            "product": product,
                            "on_date": on_date,
                            "baseline_date": baseline_date,
                            "current_mean": means[0],
                            "baseline_mean": means[1],
                            "change": means[0] - means[1],
                        }
                    )
        except FetchFailed as exc:
            return {"on_date": None, "anomaly": None, "pairs": [], "error": str(exc)}
        except Exception as exc:  # an answer shaped unlike ORNL's: this point only
            reason = f"{type(exc).__name__}: {exc}"
            return {"on_date": None, "anomaly": None, "pairs": [], "error": reason}
        pairs.sort(key=lambda p: (p["on_date"], p["product"]), reverse=True)
        enough = len(pairs) >= MIN_PAIRS
        return {
            "on_date": pairs[0]["on_date"] if pairs else None,
            "anomaly": statistics.median(p["change"] for p in pairs) if enough else None,
            "pairs": pairs,
            "error": None,
        }

    @staticmethod
    def _composites(answers: dict[str, list[dict]]) -> dict[str, tuple[str, Composite]]:
        """{day of year: (calendar date, composite)} for composites with all bands."""
        import numpy as np

        bands: dict[str, dict[str, list]] = {}
        dates: dict[str, str] = {}
        for band, items in answers.items():
            for item in items:
                md = item["modis_date"]
                dates[md] = item["calendar_date"]
                bands.setdefault(md, {})[band] = item["data"]
        out = {}
        for md, got in bands.items():
            if len(got) != len(BANDS):
                continue
            out[md[-3:]] = (
                dates[md],
                Composite(
                    red=np.array(got["sur_refl_b01"]),
                    nir=np.array(got["sur_refl_b02"]),
                    state=np.array(got["sur_refl_state_500m"]),
                ),
            )
        return out

    def _get(
        self,
        client: httpx.Client,
        product: str,
        zone: SupplyZone,
        start: date,
        end: date,
        band: str,
        *,
        stop: threading.Event | None = None,
    ) -> list[dict]:
        params = {
            "latitude": zone.lat,
            "longitude": zone.lon,
            "startDate": _modis_date(start),
            "endDate": _modis_date(end),
            "kmAboveBelow": BOX_HALF_KM,
            "kmLeftRight": BOX_HALF_KM,
            "band": band,
        }
        last = "no answer"
        for attempt in range(RETRIES + 1):
            if stop is not None and stop.is_set():
                raise FetchFailed(f"stopped: another request for this point failed ({last})")
            if attempt:
                time.sleep(self.retry_pause_s)
            try:
                resp = client.get(f"{API_BASE}/{product}/subset", params=params)
            except httpx.TransportError as exc:  # timeouts, refused, reset: retry
                last = f"{type(exc).__name__}: {exc}"
                continue
            except httpx.HTTPError as exc:  # decoding, redirects: retrying will not help
                raise FetchFailed(f"{type(exc).__name__}: {exc}") from exc
            if resp.status_code >= 500:
                last = f"HTTP {resp.status_code} from ORNL ({product} {band})"
                continue
            if resp.status_code != 200:
                raise FetchFailed(f"HTTP {resp.status_code} from ORNL ({product} {band})")
            try:
                return list(resp.json().get("subset") or [])
            except (ValueError, AttributeError) as exc:
                raise FetchFailed(f"unreadable answer from ORNL ({product} {band})") from exc
        raise FetchFailed(last)

    # -- ingest (offline-testable) -------------------------------------------
    def ingest(self, session: Session, records: list[dict], *, mode: str = "api") -> IngestResult:
        """Zone records -> one ndvi_anomaly_modis row per district and date."""
        result = IngestResult(rows_in=len(records))
        for rec in records:
            if rec.get("error"):
                result.reject(f"fetch_failed: {rec['error']}", rec)
                continue
            if rec["anomaly"] is None:
                result.reject("too_few_clear_pairs", rec)
                continue
            changes = [p["change"] for p in rec["pairs"]]
            on_date = date.fromisoformat(rec["on_date"])
            already = session.scalar(
                select(ContextSignal.id).where(
                    ContextSignal.signal_type == MODIS_SIGNAL_KIND,
                    ContextSignal.region == rec["district"],
                    ContextSignal.on_date == on_date,
                )
            )
            if already is not None:
                result.reject("already_stored", rec)
                continue
            session.add(
                ContextSignal(
                    signal_type=MODIS_SIGNAL_KIND,
                    region=rec["district"],
                    on_date=on_date,
                    value_numeric=rec["anomaly"],
                    value_text=(
                        f"zone {rec['zone']}: median of {len(changes)} matched 8-day pairs "
                        f"({min(changes):+.3f} to {max(changes):+.3f}) vs a year earlier"
                    ),
                    source=MODIS_SOURCE,
                    source_url=MODIS_SOURCE_URL,
                )
            )
            session.flush()
            result.accept()
        return result
