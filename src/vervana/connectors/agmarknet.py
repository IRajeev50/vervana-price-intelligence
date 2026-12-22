"""Agmarknet mandi prices via the data.gov.in Open Government Data (OGD) API.

History:
  * Until Sept 2026 this connector read the data.gov.in Agmarknet resource, then moved
    to Agmarknet 2.0's own keyless report endpoint (api.agmarknet.gov.in).
  * From 2026-10-09 that endpoint answers every request with 400
    TOKEN_OR_CAPTCHA_REQUIRED (the portal now sends a solved captcha or a guest-login
    token), so unattended ingest could not use it. The captcha is not worked around.
  * The connector now reads Agmarknet's data back from data.gov.in, which needs a free
    API key (VERVANA_DATA_GOV_IN_API_KEY):

    GET https://api.data.gov.in/resource/9ef84268-d588-465a-a308-a864a43d0070
        ?api-key=...&format=json&limit=..&offset=..&filters[state.keyword]=<State>
        "Current Daily Price of Various Commodities from Various Markets (Mandi)":
        holds only the current day; lowercase fields.
    GET https://api.data.gov.in/resource/35985678-0d79-46b4-9ed6-6f13308a1d24
        ?...&filters[State.keyword]=<State>&filters[Arrival_Date]=DD/MM/YYYY
        "Variety-wise Daily Market Prices Data of Commodity": history, one day per
        query; capitalised fields. Used for every day of the lookback before today.

Both carry min/max/modal prices in Rs/quintal but no arrival quantities, so arrivals
stay missing (NULL), never a guessed zero. Agmarknet's daily report is a daily
*summary* of executed trades, so rows are `executed_summary` / `daily_summary`.

Robustness the spec calls for:
  * The API key travels as a query parameter, so it is never put in an error message,
    log line or stored record: errors name the resource, not the request URL.
  * Bounded retries with exponential backoff for timeouts, 429 and 5xx (data.gov.in
    answers 502 and times out often). 403 "Key not authorised" is raised at once as
    SourceAccessError. An empty answer for a day means nothing reported that day.
  * Each run walks back VERVANA_AGMARKNET_LOOKBACK_DAYS days (newest first) so a fresh
    deploy backfills a week. Exact re-ingestion of an already-stored row is skipped as a
    duplicate, so a recurring daily capture over the lookback window never double-counts.
  * Raw payload stored before parsing.
  * Missing/zero prices rejected with a reason; market/commodity resolved only via
    VERIFIED registry aliases — unresolved rows are rejected (recorded), never guessed.
"""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from vervana.config import Settings, get_settings
from vervana.connectors.base import Connector, IngestResult
from vervana.db.base import CanonicalType, SourceClass, TimeBasis
from vervana.logging import get_logger
from vervana.models.ingest import IngestRun
from vervana.models.observations import PriceObservation
from vervana.money import rupees_to_paise
from vervana.repository.prices import insert_observation
from vervana.repository.registry import resolve_by_name
from vervana.repository.units import lookup_kg_equivalent
from vervana.time import IST, now_utc

log = get_logger("vervana.connectors.agmarknet")

DATA_GOV_API_BASE = "https://api.data.gov.in/resource"
CURRENT_RESOURCE_ID = "9ef84268-d588-465a-a308-a864a43d0070"
HISTORY_RESOURCE_ID = "35985678-0d79-46b4-9ed6-6f13308a1d24"
CURRENT_URL = f"{DATA_GOV_API_BASE}/{CURRENT_RESOURCE_ID}"
HISTORY_URL = f"{DATA_GOV_API_BASE}/{HISTORY_RESOURCE_ID}"
# Recorded on each row as provenance (the dataset page, never a keyed request URL).
SOURCE_URL = "https://www.data.gov.in/resource/variety-wise-daily-market-prices-data-commodity"

DEFAULT_MAX_RECORDS = 1000  # default flattened-record cap per ingest run
PAGE_SIZE = 1000  # records per data.gov.in request
MAX_PAGES_PER_DAY = 50  # hard stop for a runaway offset loop
_HEADERS = {"Accept": "application/json"}


# Agmarknet 2.0 display names -> the registry's verified alias text. Only mappings
# verified against the live API live here; anything unmapped passes through
# unchanged and, if the registry still cannot resolve it, is rejected (recorded).
MARKET_NAME_MAP = {
    "apmc azadpur": "Azadpur",
    "apmc keshopur": "Keshopur",
    "apmc najafgarh": "Najafgarh",
    "apmc narela": "Narela",
    "apmc shahdara": "Shahdara",
    "fruit&vegetable market,gazipur apmc": "Ghazipur",
    # National expansion (2026-09-14): watch-zone district mandis plus national
    # benchmark metros. Every key below is the Agmarknet 2.0 `marketCenter` display
    # name (stripped, lowercased) verified against live daily state reports for
    # 2026-09-08/11/12; values are canonical names seeded in
    # data/seed/markets_national.csv.
    # Maharashtra
    "apmc nasik": "Nashik",
    "apmc lasalgaon": "Lasalgaon",
    "apmc solapur": "Solapur",
    "apmc mumbai": "Mumbai",
    "mumbai- fruit market": "Mumbai Fruit Market",
    "mumbai-onion & potato market": "Mumbai Onion & Potato Market",
    "apmc pune": "Pune",
    # Uttar Pradesh
    "meerut apmc": "Meerut",
    "agra apmc": "Agra",
    "lucknow apmc": "Lucknow",
    "noida apmc": "Noida",
    "ghaziabad apmc": "Ghaziabad",
    "varanasi apmc": "Varanasi",
    # Punjab (Agmarknet reports the Ludhiana district mandi under Sahnewal)
    "sahnewal apmc": "Sahnewal",
    "khanna apmc": "Khanna",
    "jalandhar city(jalandhar) apmc": "Jalandhar City",
    # Madhya Pradesh
    "indore apmc": "Indore",
    "indore(f&v) apmc": "Indore (F&V)",
    "bhopal apmc": "Bhopal",
    # Karnataka
    "kolar apmc": "Kolar",
    "bengaluru apmc": "Bengaluru",
    "binny mill (ff&v) bengaluru apmc": "Bengaluru Binny Mill (FF&V)",
    "belgaum apmc": "Belgaum",
    # West Bengal (Agmarknet reports Hooghly district under Sheoraphuly)
    "sheoraphuly apmc": "Sheoraphuly",
    "bara bazar (posta bazar) apmc": "Kolkata Bara Bazar (Posta)",
}
COMMODITY_NAME_MAP = {
    # The 2.0 taxonomy splits ginger; the registry's "Ginger" seed (adrak) is the
    # green cooking ginger traded in Delhi vegetable mandis.
    "ginger(green)": "Ginger",
    "ginger(dry)": "Ginger",
    # 2.0 display names whose registry alias is the seed's own verified Hindi note:
    # Okra "Bhindi / lady finger", Cucumber "Kheera / kakdi", Green Peas "Matar".
    "bhindi(ladies finger)": "Okra",
    "cucumbar(kheera)": "Cucumber",
    "peas wet": "Green Peas",
    # Agmarknet's own spelling error; the registry seeds "Radish".
    "raddish": "Radish",
    # Registry seeds Fenugreek Leaves ("Methi") and Pointed Gourd ("Parwal").
    "methi(leaves)": "Fenugreek Leaves",
    "pointed gourd(parval)": "Pointed Gourd",
}

# Candidate field names (case-insensitive) -> canonical key. Source feeds are not
# standardised, so we accept the documented variants and fail loudly otherwise.
FIELD_CANDIDATES: dict[str, tuple[str, ...]] = {
    "state": ("state",),
    "district": ("district",),
    "market": ("market",),
    "commodity": ("commodity", "commodity_name"),
    "variety": ("variety",),
    "grade": ("grade",),
    "arrival_date": ("arrival_date", "arrivaldate"),
    "min_price": ("min_price", "min price (rs./quintal)", "min_x0020_price"),
    "max_price": ("max_price", "max price (rs./quintal)", "max_x0020_price"),
    "modal_price": ("modal_price", "modal price (rs./quintal)", "modal_x0020_price"),
    # Arrivals (metric tonnes) — OPTIONAL: present in the daily report, absent in older
    # flat snapshots. Never required; a missing value maps to NULL, not zero.
    "arrivals": ("arrivals", "arrivals (tonnes)", "arrivals_tonnes", "total_arrivals"),
}
REQUIRED = ("market", "commodity", "arrival_date", "min_price", "max_price", "modal_price")
_DATE_FORMATS = ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%y")


class SchemaError(ValueError):
    """Raised when a required field is absent from a record (loud, not silent)."""


class FetchError(RuntimeError):
    """Raised when a page cannot be fetched within the bounded retry budget.

    The message is user-facing (the CLI prints it), so it names the cause, the
    configured budget, and the env vars that tune it.
    """


class SourceAccessError(FetchError):
    """Raised when the source refuses access: no API key set, or the key is rejected.

    Not retried and not treated as "no data that day": the same request fails the same
    way every time, and the fix is a configuration or access change, not a retry.
    """


def _lower_keys(record: dict) -> dict:
    return {str(k).strip().lower(): v for k, v in record.items()}


def map_fields(record: dict) -> dict[str, Any]:
    """Map a raw record to canonical keys, case-insensitively. Fails loudly if incomplete."""
    low = _lower_keys(record)
    out: dict[str, Any] = {}
    for canon, candidates in FIELD_CANDIDATES.items():
        for cand in candidates:
            if cand in low:
                out[canon] = low[cand]
                break
    missing = [k for k in REQUIRED if k not in out or out[k] in (None, "")]
    if missing:
        raise SchemaError(
            f"record missing required field(s) {missing}; available keys: {sorted(low)}"
        )
    return out


def _parse_date(value: str) -> datetime:
    for fmt in _DATE_FORMATS:
        try:
            d = datetime.strptime(str(value).strip(), fmt)
            return datetime(d.year, d.month, d.day, tzinfo=IST)
        except ValueError:
            continue
    raise SchemaError(f"unparseable arrival_date {value!r}")


def _price_paise(value: Any) -> int | None:
    """Rupees-per-quintal string/number -> integer paise, or None if zero/blank."""
    s = str(value).strip()
    if s in ("", "0", "0.0", "NA", "-"):
        return None
    try:
        paise = rupees_to_paise(s)
    except Exception:
        return None
    return paise or None


def _arrivals_tonnes(value: Any) -> float | None:
    """Arrivals in metric tonnes -> non-negative float, or None if blank/unparseable.

    None means "not reported", never a guessed zero — a genuine 0.0 is a real reading and is
    kept. A negative or garbage value is dropped (None), never stored as precision we lack.
    """
    s = str(value).strip().replace(",", "")
    if s in ("", "NA", "-", "N/A", "null", "None"):
        return None
    try:
        t = float(s)
    except (TypeError, ValueError):
        return None
    return t if t >= 0 else None


def _translate(name: Any, mapping: dict[str, str]) -> str:
    """Map an Agmarknet 2.0 display name to the registry alias text, else pass through."""
    text = str(name or "").strip()
    return mapping.get(text.lower(), text)


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _error_text(resp) -> str:
    """A short, key-free description of an error response body."""
    try:
        body = resp.json()
    except ValueError:
        return "non-JSON body"
    if isinstance(body, dict):
        for k in ("error", "message", "detail"):
            if body.get(k):
                return str(body[k])[:200]
    return "no error message"


def _num_str(value: Any) -> str:
    return "" if value is None else str(value)


class AgmarknetConnector(Connector):
    name = "agmarknet"

    def __init__(self, raw_dir: Path | None = None):
        self.raw_dir = raw_dir or (Path.cwd() / "data" / "raw" / "agmarknet")

    # --- network ---------------------------------------------------------------
    def fetch_raw(
        self,
        *,
        filters: dict[str, str] | None = None,
        max_records: int = DEFAULT_MAX_RECORDS,
        settings: Settings | None = None,
        max_retries: int | None = None,
        backoff_base: float | None = None,
        timeout_seconds: float | None = None,
        sleep=time.sleep,
        today: date | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        request_delay_seconds: float = 0.5,
    ) -> list[dict]:
        """Fetch a date range of one state's mandi prices from data.gov.in, newest first.

        By default this fetches the configured LOOKBACK window ending today (IST): today
        from the current-day resource, earlier days from the history resource. Operators
        can instead pass both ``start_date`` and ``end_date`` for a bounded historical
        backfill. A short delay between requests keeps backfills gentle on the API.

        `filters["State"]` names the state (default Delhi), as data.gov.in spells it.
        Records come back in the canonical field shape that `ingest()` understands
        (prices stay in Rs/quintal; conversion happens downstream, unchanged).
        """
        settings = settings or get_settings()
        api_key = (settings.data_gov_in_api_key or "").strip()
        if not api_key:
            raise SourceAccessError(
                "VERVANA_DATA_GOV_IN_API_KEY is not set: the Agmarknet connector reads "
                "data.gov.in, which needs a free API key (register at data.gov.in)."
            )
        retries = settings.agmarknet_max_retries if max_retries is None else max_retries
        backoff = settings.agmarknet_backoff_base_seconds if backoff_base is None else backoff_base
        timeout = settings.agmarknet_timeout_seconds if timeout_seconds is None else timeout_seconds
        if (start_date is None) != (end_date is None):
            raise ValueError("start_date and end_date must be provided together")
        if start_date is not None and start_date > end_date:
            raise ValueError("start_date must be on or before end_date")
        if request_delay_seconds < 0:
            raise ValueError("request_delay_seconds cannot be negative")
        lookback = max(1, settings.agmarknet_lookback_days)
        state = str((filters or {}).get("State") or (filters or {}).get("state") or "Delhi")
        state = state.strip()
        current_day = today or now_utc().astimezone(IST).date()
        anchor = end_date or current_day
        days_to_fetch = (
            (end_date - start_date).days + 1
            if start_date is not None and end_date is not None
            else lookback
        )

        records: list[dict] = []
        requests_made = 0
        with httpx.Client(
            timeout=httpx.Timeout(timeout, connect=15.0), headers=_HEADERS
        ) as client:
            for offset_days in range(days_to_fetch):
                day = anchor - timedelta(days=offset_days)
                if day == current_day:
                    url = CURRENT_URL
                    day_filters = {"filters[state.keyword]": state}
                else:
                    url = HISTORY_URL
                    day_filters = {
                        "filters[State.keyword]": state,
                        "filters[Arrival_Date]": day.strftime("%d/%m/%Y"),
                    }
                day_rows = 0
                for page in range(MAX_PAGES_PER_DAY):
                    if requests_made and request_delay_seconds:
                        sleep(request_delay_seconds)
                    requests_made += 1
                    payload = self._get_json(
                        client,
                        url,
                        params={
                            "api-key": api_key,
                            "format": "json",
                            "limit": str(PAGE_SIZE),
                            "offset": str(page * PAGE_SIZE),
                            **day_filters,
                        },
                        retries=retries,
                        backoff_base=backoff,
                        timeout=timeout,
                        sleep=sleep,
                    )
                    rows = (payload or {}).get("records") or []
                    records.extend(self._flatten_records(rows, state, day))
                    day_rows += len(rows)
                    if len(records) >= max_records:
                        return records[:max_records]
                    total = _int_or_none((payload or {}).get("total"))
                    if len(rows) < PAGE_SIZE or (total is not None and day_rows >= total):
                        break
                if day_rows == 0:
                    log.info("agmarknet_no_data_for_day", date=day.isoformat(), state=state)
        return records

    def _flatten_records(self, rows: list[dict], state: str, day: date) -> list[dict]:
        """data.gov.in rows (either resource's field case) -> canonical records.

        The record's own arrival date wins over the requested day: the current-day
        resource can still hold yesterday's rows early in the morning.
        """
        records: list[dict] = []
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            row = _lower_keys(raw)
            arrival = str(row.get("arrival_date") or "").strip()
            try:
                arrival_iso = _parse_date(arrival).date().isoformat() if arrival else ""
            except SchemaError:
                arrival_iso = arrival  # left as-is; ingest() rejects it with a reason
            records.append(
                {
                    "state": str(row.get("state") or state),
                    "district": str(row.get("district") or ""),
                    "market": _translate(row.get("market"), MARKET_NAME_MAP),
                    "commodity": _translate(row.get("commodity"), COMMODITY_NAME_MAP),
                    "variety": str(row.get("variety") or ""),
                    "grade": str(row.get("grade") or ""),
                    "arrival_date": arrival_iso or day.isoformat(),
                    "min_price": _num_str(row.get("min_price")),
                    "max_price": _num_str(row.get("max_price")),
                    "modal_price": _num_str(row.get("modal_price")),
                    # Neither data.gov.in resource reports arrival quantities.
                    "arrivals": "",
                }
            )
        return records

    def _get_json(
        self, client, url, *, params, retries, backoff_base, timeout, sleep
    ) -> dict | None:
        """GET one JSON document, retrying what is retryable within a bounded budget.

        Retryable: read/connect timeouts, other transport errors, 429, 5xx, and a 200
        whose body is not JSON (a WAF/proxy error page). 404 means nothing to return.
        403 is a refused key (SourceAccessError). Other 4xx raise FetchError at once.
        No message here contains the request URL or params: they carry the API key.
        """
        resource = url.rsplit("/", 1)[-1]
        last_error: str | None = None
        for attempt in range(retries):
            wait = min(backoff_base * (2**attempt), 60.0)
            try:
                resp = client.get(url, params=params)
            except httpx.TimeoutException as exc:
                last_error = f"{type(exc).__name__} after {timeout:g}s"
                log.warning("agmarknet_timeout", attempt=attempt + 1, wait_s=wait)
                sleep(wait)
                continue
            except httpx.TransportError as exc:
                last_error = type(exc).__name__
                log.warning("agmarknet_transport_error", attempt=attempt + 1, wait_s=wait)
                sleep(wait)
                continue
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError:
                    last_error = "200 with non-JSON body (likely a WAF/proxy error page)"
                    log.warning("agmarknet_non_json_200", attempt=attempt + 1, wait_s=wait)
                    sleep(wait)
                    continue
            if resp.status_code == 404:
                return None
            if resp.status_code == 403:
                raise SourceAccessError(
                    f"data.gov.in refused resource {resource} with 403 "
                    f"({_error_text(resp)}): check VERVANA_DATA_GOV_IN_API_KEY."
                )
            if resp.status_code == 429:
                # Pause rather than retry hot.
                wait = backoff_base * (2 ** (attempt + 2))
                last_error = "429 rate limited"
                log.warning("agmarknet_rate_limited", attempt=attempt, wait_s=wait)
                sleep(wait)
                continue
            if 500 <= resp.status_code < 600:
                last_error = f"HTTP {resp.status_code}"
                log.warning(
                    "agmarknet_server_error",
                    status=resp.status_code,
                    attempt=attempt + 1,
                    wait_s=wait,
                )
                sleep(wait)
                continue
            # Other 4xx: malformed request — do not retry, fail loudly (without the URL).
            raise FetchError(
                f"data.gov.in rejected resource {resource} with HTTP {resp.status_code} "
                f"({_error_text(resp)})"
            )
        raise FetchError(
            f"data.gov.in did not answer resource {resource} after {retries} attempts "
            f"(last error: {last_error or 'unknown'}). The service can be slow; "
            f"retry in a few minutes, or raise the budget via "
            f"VERVANA_AGMARKNET_TIMEOUT_SECONDS (now {timeout:g}s) and "
            f"VERVANA_AGMARKNET_MAX_RETRIES (now {retries}) in .env."
        )

    # --- parse/emit ------------------------------------------------------------
    def ingest(self, session, records: list[dict], *, mode: str = "daily") -> IngestResult:
        result = IngestResult(rows_in=len(records))
        for record in records:
            try:
                fields = map_fields(record)
            except SchemaError as exc:
                result.reject(f"schema_error: {exc}", record)
                continue

            commodity_id = resolve_by_name(
                session, name=str(fields["commodity"]), canonical_type=CanonicalType.commodity
            )
            if commodity_id is None:
                result.reject(f"unresolved_commodity: {fields['commodity']}", record)
                continue

            market_id = resolve_by_name(
                session, name=str(fields["market"]), canonical_type=CanonicalType.market
            )
            if market_id is None:
                result.reject(f"unresolved_market: {fields['market']}", record)
                continue

            low = _price_paise(fields["min_price"])
            high = _price_paise(fields["max_price"])
            modal = _price_paise(fields["modal_price"])
            if low is None and high is None and modal is None:
                result.reject("missing_or_zero_price", record)
                continue
            # Fill gaps sensibly without inventing precision.
            low = low or modal or high
            high = high or modal or low
            if low > high:
                result.reject("range_disorder", record)
                continue
            # Agmarknet sometimes reports a modal OUTSIDE its own [min, max] (a source data
            # error). We do not assert a point we can't trust: drop it (the range still
            # stands, canonical falls back to the midpoint). Flag, never silently correct.
            modal_out_of_range = modal is not None and not (low <= modal <= high)
            if modal_out_of_range:
                modal = None

            observed_at = _parse_date(fields["arrival_date"])
            arrivals_tonnes = _arrivals_tonnes(fields.get("arrivals"))

            # Never double-count: an identical row already stored (same commodity, market,
            # day, prices, source class) is a duplicate, not a new observation. This makes
            # a recurring capture over the lookback window idempotent.
            dup_stmt = (
                select(func.count())
                .select_from(PriceObservation)
                .where(
                    PriceObservation.commodity_id == commodity_id,
                    PriceObservation.market_id == market_id,
                    PriceObservation.source_class == SourceClass.executed_summary,
                    PriceObservation.time_basis == TimeBasis.daily_summary,
                    PriceObservation.observed_at == observed_at,
                    PriceObservation.price_low_paise == low,
                    PriceObservation.price_high_paise == high,
                    PriceObservation.unit_raw == "Quintal",
                )
            )
            dup_stmt = dup_stmt.where(
                PriceObservation.price_point_paise.is_(None)
                if modal is None
                else PriceObservation.price_point_paise == modal
            )
            if session.scalar(dup_stmt):
                result.reject("duplicate_already_ingested", record)
                continue

            conv = lookup_kg_equivalent(session, unit_raw="Quintal", commodity_id=commodity_id)
            canonical = None
            kg_eq = None
            conf = None
            if conv:
                per_quintal = modal if modal is not None else round((low + high) / 2)
                canonical = round(per_quintal / conv.kg_equivalent)
                kg_eq = conv.kg_equivalent
                conf = conv.confidence

            # RISK[R4-WEAK-GROUND-TRUTH]: We record Agmarknet as `executed_summary` — a
            # trustworthy summary of the day's executed trades. But DMI disclaims its own
            # data's authenticity, and markets have been caught reporting nothing for weeks
            # (Assam, Jun-Jul 2025). So Agmarknet is NOT ground truth; it is one comparator.
            # The ground truth for validation is trader invoices (M5). Nothing downstream may
            # treat this source_class as an authoritative price.
            # Evidence: docs/RISK_REGISTER.md#r4-weak-ground-truth
            # Verdict: PENDING
            # A per-row savepoint isolates any unexpected DB constraint error to this row,
            # so one bad row can never poison the whole batch.
            try:
                with session.begin_nested():
                    insert_observation(
                        session,
                        commodity_id=commodity_id,
                        market_id=market_id,
                        source_class=SourceClass.executed_summary,
                        price_low_paise=low,
                        price_high_paise=high,
                        price_point_paise=modal,
                        unit_raw="Quintal",
                        canonical_price_paise_per_kg=canonical,
                        unit_kg_equivalent=kg_eq,
                        unit_conversion_confidence=conf,
                        arrivals_tonnes=arrivals_tonnes,
                        source_url=SOURCE_URL,
                        raw_quote=json.dumps(record, ensure_ascii=False),
                        observed_at=observed_at,
                        time_basis=TimeBasis.daily_summary,
                    )
            except IntegrityError as exc:
                result.reject(f"db_constraint: {exc.orig.__class__.__name__}", record)
                continue
            result.accept()
        return result

    # --- orchestration ---------------------------------------------------------
    def ingest_with_run(self, session, records: list[dict], *, mode: str, raw_payload_path=None):
        """Ingest already-fetched records AND record an ingest_run.

        Used by the file/capture path (records fetched out-of-process), so every
        capture — even one that returns zero Delhi rows — leaves a dated run row
        that becomes the coverage history.
        """
        run = IngestRun(
            connector=self.name,
            mode=mode,
            status="running",
            started_at=now_utc(),
            raw_payload_path=str(raw_payload_path) if raw_payload_path else None,
        )
        session.add(run)
        session.flush()
        result = self.ingest(session, records, mode=mode)
        run.rows_in = result.rows_in
        run.accepted = result.accepted
        run.rejected = result.rejected
        run.rejection_reasons = result.reason_counts
        run.status = "ok"
        run.finished_at = now_utc()
        session.flush()
        return run, result

    def run(self, session, *, mode: str = "daily", **fetch_params):
        """Fetch -> archive raw -> ingest -> record ingest_run. Failure leaves no partial data."""
        run = IngestRun(connector=self.name, mode=mode, status="running", started_at=now_utc())
        session.add(run)
        session.flush()
        try:
            records = self.fetch_raw(**fetch_params)
            run.raw_payload_path = self._archive(records)
            result = self.ingest(session, records, mode=mode)
            run.rows_in = result.rows_in
            run.accepted = result.accepted
            run.rejected = result.rejected
            run.rejection_reasons = result.reason_counts
            run.status = "ok"
            run.finished_at = now_utc()
            session.flush()
            return run, result
        except Exception as exc:  # fetch failure: record it, emit no partial rows
            run.status = "failed"
            run.error = f"{type(exc).__name__}: {exc}"
            run.finished_at = now_utc()
            session.flush()
            raise

    def record_failure(self, session, *, mode: str, exc: Exception) -> IngestRun:
        """Record a failed run in a FRESH transaction (CLI failure path).

        run() flushes its failed-run row into the caller's session and re-raises, so
        under `session_scope` that row is rolled back with everything else. The CLI
        catches the failure and calls this in a new session, so `vervana ingest
        history` shows the failed capture instead of a silent gap.
        """
        run = IngestRun(
            connector=self.name,
            mode=mode,
            status="failed",
            started_at=now_utc(),
            finished_at=now_utc(),
            error=f"{type(exc).__name__}: {exc}",
        )
        session.add(run)
        session.flush()
        return run

    def _archive(self, records: list[dict]) -> str:
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        path = self.raw_dir / f"{now_utc().strftime('%Y%m%dT%H%M%SZ')}.json"
        path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(path)
