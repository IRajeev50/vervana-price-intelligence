"""Supply-feed registry (M11): one honest status list for CLI and web.

Every supply-side feed reports what it is (fallback that works today vs partner
scaffold), whether it is configured, what it emits, and the exact next step. A
scaffold feed is always labelled scaffold - never implied to be live.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from vervana.config import Settings, get_settings
from vervana.models.context import ContextSignal
from vervana.supply.scaffold import FeedStatus


def collect_feed_status(settings: Settings | None = None) -> list[FeedStatus]:
    """Status of every supply-side feed, fallback first, scaffolds clearly marked."""
    from vervana.supply.alu import AluClient
    from vervana.supply.amed import AmedClient
    from vervana.supply.floodhub import FloodHubClient
    from vervana.supply.weathernext import WeatherNextClient

    settings = settings or get_settings()

    cds_ok = bool(settings.cds_client_id and settings.cds_client_secret)
    sentinel = FeedStatus(
        name="sentinel2-ndvi",
        title="Sentinel-2 NDVI (Copernicus Data Space)",
        layer="fallback",
        configured=cds_ok,
        state=("configured" if cds_ok else "not configured - free CDSE OAuth client needed"),
        emits="ndvi_anomaly (production step)",
        hint=(
            "run: uv run vervana supply ndvi"
            if cds_ok
            else "register a free OAuth client at dataspace.copernicus.eu, set "
            "VERVANA_CDS_CLIENT_ID / VERVANA_CDS_CLIENT_SECRET"
        ),
        docs_url="https://documentation.dataspace.copernicus.eu/APIs/SentinelHub.html",
    )
    bhoonidhi_ok = bool(settings.bhoonidhi_user_id and settings.bhoonidhi_password)
    bhoonidhi = FeedStatus(
        name="bhoonidhi-ndvi",
        title="AWiFS crop greenness (ISRO Bhoonidhi)",
        layer="fallback",
        configured=bhoonidhi_ok,
        state=("configured" if bhoonidhi_ok else "not configured - Bhoonidhi login needed"),
        emits="ndvi_anomaly_awifs (cross-check only, not scored)",
        hint=(
            "run: uv run vervana supply bhoonidhi-ndvi --zone <id>"
            if bhoonidhi_ok
            else "register at bhoonidhi.nrsc.gov.in and set "
            "VERVANA_BHOONIDHI_USER_ID / VERVANA_BHOONIDHI_PASSWORD"
        ),
        docs_url="https://bhoonidhi.nrsc.gov.in/bhoonidhi-api/",
    )
    modis = FeedStatus(
        name="modis-ndvi",
        title="MODIS crop greenness (NASA, backup)",
        layer="fallback",
        configured=True,  # the ORNL subset service needs no login
        state="configured",
        emits="ndvi_anomaly_modis (display only, not scored)",
        hint="run: uv run vervana supply modis-ndvi",
        docs_url="https://modis.ornl.gov/data/modis_webservice.html",
    )
    imd_ok = bool(settings.imd_district_rainfall_url)
    imd = FeedStatus(
        name="imd-rainfall",
        title="IMD district rainfall",
        layer="fallback",
        configured=True,  # the CSV import path always works
        state=("fetch URL configured" if imd_ok else "CSV import ready (no fetch URL set)"),
        emits="rainfall_deficit_pct (production step)",
        hint=(
            "run: uv run vervana supply rainfall-import <csv>"
            if not imd_ok
            else "fetch from VERVANA_IMD_DISTRICT_RAINFALL_URL or import CSV"
        ),
        docs_url="https://mausam.imd.gov.in/responsive/rainfallinformation.php",
    )

    return [
        sentinel,
        bhoonidhi,
        modis,
        imd,
        WeatherNextClient(settings).status(),
        FloodHubClient(settings).status(),
        AluClient(settings).status(),
        AmedClient(settings).status(),
    ]


def observed_supply_counts(session: Session) -> dict[str, int]:
    """Observed row counts for the supply-side signal kinds (display only)."""
    rows = session.execute(
        select(ContextSignal.signal_type, func.count())
        .where(
            ContextSignal.signal_type.in_(
                [
                    "ndvi_anomaly",
                    "ndvi_anomaly_awifs",
                    "ndvi_anomaly_modis",
                    "rainfall_deficit_pct",
                    "acreage_change_pct",
                    "sowing_progress_pct",
                    "harvest_progress_pct",
                ]
            )
        )
        .group_by(ContextSignal.signal_type)
    ).all()
    return {kind: n for kind, n in rows}


#: A newer MODIS reading replaces an AWiFS one only when AWiFS is older than this.
AWIFS_STALE_DAYS = 30


def _latest_by_district(session: Session, kind: str) -> dict[str, ContextSignal]:
    latest: dict[str, ContextSignal] = {}
    for row in session.scalars(
        select(ContextSignal)
        .where(ContextSignal.signal_type == kind)
        .order_by(ContextSignal.on_date.desc(), ContextSignal.id.desc())
    ):
        if row.value_numeric is not None:
            latest.setdefault(row.region, row)
    return latest


def latest_greenness_readings(session: Session) -> list[dict]:
    """One crop-greenness reading per district (display only, never scored).

    AWiFS (56 m) when the district has one; otherwise, or when the AWiFS reading
    is more than AWIFS_STALE_DAYS older than the MODIS one, MODIS (500 m) as backup.
    """
    from vervana.supply.awifs import AWIFS_SIGNAL_KIND, MIN_CLEAR_CHANGE
    from vervana.supply.modis import MODIS_SIGNAL_KIND

    awifs = _latest_by_district(session, AWIFS_SIGNAL_KIND)
    modis = _latest_by_district(session, MODIS_SIGNAL_KIND)
    out = []
    for district in sorted(set(awifs) | set(modis)):
        a, m = awifs.get(district), modis.get(district)
        use_modis = a is None or (m is not None and (m.on_date - a.on_date).days > AWIFS_STALE_DAYS)
        row = m if use_modis else a
        change = float(row.value_numeric)
        if abs(change) < MIN_CLEAR_CHANGE:
            verdict = "no clear change"
        else:
            verdict = "greener" if change > 0 else "less green"
        out.append(
            {
                "district": district,
                "change": f"{change:+.3f}",
                "verdict": verdict,
                "on_date": row.on_date.isoformat(),
                "basis": row.value_text or "",
                "source": row.source,
                "sensor": "MODIS (backup)" if use_modis else "AWiFS",
            }
        )
    return out
