"""Agmarknet connector: field mapping, validation, canonical conversion, ingest_run."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from vervana.connectors.agmarknet import (
    SOURCE_URL,
    AgmarknetConnector,
    SchemaError,
    map_fields,
)
from vervana.models.ingest import IngestRun
from vervana.models.observations import PriceObservation
from vervana.repository.registry import seed_registry

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "agmarknet_sample.json"
SEED_DIR = Path(__file__).resolve().parent.parent / "data" / "seed"


@pytest.fixture
def seeded(session: Session) -> Session:
    seed_registry(session, SEED_DIR)
    return session


def _records() -> list[dict]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["records"]


def test_map_fields_case_insensitive():
    rec = {
        "State": "Delhi",
        "Market": "Azadpur",
        "Commodity": "Onion",
        "Arrival_Date": "09/09/2026",
        "Min_Price": "2100",
        "Max_Price": "2500",
        "Modal_Price": "2300",
    }
    fields = map_fields(rec)
    assert fields["market"] == "Azadpur"
    assert fields["modal_price"] == "2300"


def test_map_fields_missing_required_fails_loudly():
    with pytest.raises(SchemaError, match="missing required"):
        map_fields({"market": "Azadpur", "commodity": "Potato"})  # no prices/date


def test_modal_outside_range_is_accepted_without_point(seeded: Session):
    # Real Agmarknet data sometimes reports a modal outside [min, max]. We must NOT crash
    # (ck_point_within_range) — the row is kept with the range but no asserted point price.
    from sqlalchemy import select

    rec = {
        "state": "Delhi",
        "district": "Delhi",
        "market": "Azadpur",
        "commodity": "Potato",
        "variety": "Local",
        "grade": "FAQ",
        "arrival_date": "10/09/2026",
        "min_price": "1500",
        "max_price": "2000",
        "modal_price": "1000",  # modal < min!
    }
    result = AgmarknetConnector().ingest(seeded, [rec], mode="test")
    assert result.accepted == 1  # accepted, not crashed
    obs = seeded.scalars(select(PriceObservation)).all()
    assert len(obs) == 1
    assert obs[0].price_point_paise is None  # the out-of-range modal is not asserted
    assert obs[0].price_low_paise == 150000 and obs[0].price_high_paise == 200000
    # canonical falls back to the midpoint (1750/quintal -> 17.5/kg -> 1750 paise/kg)
    assert obs[0].canonical_price_paise_per_kg == 1750


def test_ingest_accepts_good_rejects_bad(seeded: Session):
    result = AgmarknetConnector().ingest(seeded, _records(), mode="test")
    assert result.rows_in == 8
    # 3 good: Azadpur Potato, Azadpur Onion, Keshopur Potato, plus mixed-case Onion = 4
    assert result.accepted == 4
    reasons = result.reason_counts
    assert any("missing_or_zero_price" in r for r in reasons)
    assert any("unresolved_commodity" in r for r in reasons)  # Dragon Fruit
    assert any("unresolved_market" in r for r in reasons)  # Some Random Mandi
    assert any("range_disorder" in r for r in reasons)  # min>max


def test_ingest_skips_exact_duplicates(seeded: Session):
    # A recurring capture over the lookback window re-fetches already-stored days;
    # those rows must be skipped, never double-counted.
    first = AgmarknetConnector().ingest(seeded, _records(), mode="test")
    assert first.accepted == 4
    second = AgmarknetConnector().ingest(seeded, _records(), mode="test")
    assert second.accepted == 0
    assert second.reason_counts.get("duplicate_already_ingested") == 4
    # still exactly one stored observation per unique row
    assert seeded.scalar(select(func.count()).select_from(PriceObservation)) == 4


def test_canonical_quintal_to_kg(seeded: Session):
    AgmarknetConnector().ingest(
        seeded, _records()[:1], mode="test"
    )  # Azadpur Potato modal 1350/qtl
    obs = seeded.scalars(select(PriceObservation)).all()
    assert len(obs) == 1
    o = obs[0]
    assert o.unit_raw == "Quintal"
    assert o.price_point_paise == 135000  # 1350 rupees/quintal in paise
    assert o.canonical_price_paise_per_kg == 1350  # /100 kg = 13.50 rupees/kg
    assert o.source_url == SOURCE_URL
    assert SOURCE_URL.startswith("https://www.data.gov.in/resource/")
    assert "Potato" in o.raw_quote


def test_run_records_ingest_run(seeded: Session):
    connector = AgmarknetConnector(raw_dir=Path("/tmp/vervana_test_raw"))
    connector.fetch_raw = lambda **_: _records()  # bypass network
    run, result = connector.run(seeded, mode="daily")
    assert run.status == "ok"
    assert run.rows_in == 8
    assert run.accepted == 4
    assert run.rejection_reasons  # dict of reason->count persisted


def test_fetch_failure_leaves_no_partial_data(seeded: Session):
    connector = AgmarknetConnector()

    def boom(**_):
        raise RuntimeError("network down")

    connector.fetch_raw = boom
    with pytest.raises(RuntimeError, match="network down"):
        connector.run(seeded, mode="daily")
    # No observations written, and the failed run is recorded.
    assert seeded.scalar(select(func.count()).select_from(PriceObservation)) == 0
    failed = seeded.scalars(select(IngestRun).where(IngestRun.status == "failed")).all()
    assert len(failed) == 1
    assert "network down" in failed[0].error


def test_connector_disabled_via_config(monkeypatch):
    from vervana.config import Settings

    monkeypatch.setenv("VERVANA_DISABLED_CONNECTORS", "agmarknet,youtube")
    settings = Settings(_env_file=None)
    assert AgmarknetConnector().enabled(settings) is False


# ---------------------------------------------------------------------------
# Network: data.gov.in OGD API, exercised through httpx.MockTransport (offline).
# Today (IST) comes from the current-day resource; earlier days from the history
# resource, one Arrival_Date filter per request. The API key rides as a query param,
# so no error message may contain it.
# ---------------------------------------------------------------------------

_KEY = "test-key-not-real-0123456789"
_TODAY = date(2026, 12, 22)


def _settings(**overrides):
    from vervana.config import Settings

    overrides.setdefault("agmarknet_lookback_days", 1)
    overrides.setdefault("data_gov_in_api_key", _KEY)
    return Settings(_env_file=None, **overrides)


def _current_row(**over):
    row = {
        "state": "Maharashtra",
        "district": "Nashik",
        "market": "Lasalgaon",
        "commodity": "Onion",
        "variety": "Red",
        "grade": "FAQ",
        "arrival_date": "22/12/2026",
        "min_price": "1200",
        "max_price": "2400",
        "modal_price": "1900",
    }
    row.update(over)
    return row


def _history_row(**over):
    row = {
        "State": "Maharashtra",
        "District": "Nashik",
        "Market": "Lasalgaon",
        "Commodity": "Onion",
        "Commodity_Code": "23",
        "Variety": "Red",
        "Grade": "FAQ",
        "Arrival_Date": "21/12/2026",
        "Min_Price": 1100,
        "Max_Price": 2300,
        "Modal_Price": 1800,
    }
    row.update(over)
    return row


def _page(rows, total=None):
    return {"records": rows, "total": len(rows) if total is None else total}


class _Transport:
    """Scripted MockTransport: each handler call pops the next outcome."""

    def __init__(self, outcomes):
        import httpx

        self.outcomes = list(outcomes)
        self.requests: list = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request):
        import httpx

        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        status, body = outcome
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)


def _install(monkeypatch, outcomes) -> _Transport:
    import httpx

    from vervana.connectors import agmarknet as mod

    scripted = _Transport(outcomes)
    real_client = httpx.Client

    def factory(*args, **kwargs):
        kwargs["transport"] = scripted.transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(mod.httpx, "Client", factory)
    return scripted


def _fetch(**kw):
    kw.setdefault("settings", _settings())
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("today", _TODAY)
    kw.setdefault("filters", {"State": "Maharashtra"})
    return AgmarknetConnector().fetch_raw(**kw)


def test_fetch_today_uses_current_resource_and_keeps_record_shape(monkeypatch):
    from vervana.connectors.agmarknet import CURRENT_RESOURCE_ID

    t = _install(monkeypatch, [(200, _page([_current_row()]))])
    records = _fetch()
    req = t.requests[0]
    assert req.url.path == f"/resource/{CURRENT_RESOURCE_ID}"
    assert req.url.params["filters[state.keyword]"] == "Maharashtra"
    assert req.url.params["api-key"] == _KEY
    assert req.url.params["format"] == "json"
    assert records == [
        {
            "state": "Maharashtra",
            "district": "Nashik",
            "market": "Lasalgaon",
            "commodity": "Onion",
            "variety": "Red",
            "grade": "FAQ",
            "arrival_date": "2026-12-22",
            "min_price": "1200",
            "max_price": "2400",
            "modal_price": "1900",
            "arrivals": "",  # neither resource reports quantities: missing, not zero
        }
    ]


def test_fetch_lookback_uses_history_resource_per_day(monkeypatch):
    from vervana.connectors.agmarknet import CURRENT_RESOURCE_ID, HISTORY_RESOURCE_ID

    t = _install(
        monkeypatch,
        [
            (200, _page([_current_row()])),
            (200, _page([_history_row()])),
            (200, _page([_history_row(Arrival_Date="20/12/2026", Modal_Price=1700)])),
        ],
    )
    records = _fetch(settings=_settings(agmarknet_lookback_days=3))
    paths = [r.url.path for r in t.requests]
    assert paths == [
        f"/resource/{CURRENT_RESOURCE_ID}",
        f"/resource/{HISTORY_RESOURCE_ID}",
        f"/resource/{HISTORY_RESOURCE_ID}",
    ]
    assert [r.url.params.get("filters[Arrival_Date]") for r in t.requests[1:]] == [
        "21/12/2026",
        "20/12/2026",
    ]
    assert t.requests[1].url.params["filters[State.keyword]"] == "Maharashtra"
    assert [r["arrival_date"] for r in records] == ["2026-12-22", "2026-12-21", "2026-12-20"]
    # Capitalised history fields land in the same canonical shape, numbers as strings.
    assert records[1]["market"] == "Lasalgaon"
    assert records[1]["modal_price"] == "1800"
    assert records[2]["modal_price"] == "1700"


def test_fetch_backfill_range_uses_history_only(monkeypatch):
    from vervana.connectors.agmarknet import HISTORY_RESOURCE_ID

    t = _install(monkeypatch, [(200, _page([_history_row()])), (200, _page([]))])
    _fetch(start_date=date(2026, 12, 20), end_date=date(2026, 12, 21))
    assert {r.url.path for r in t.requests} == {f"/resource/{HISTORY_RESOURCE_ID}"}


def test_fetch_paginates_until_short_page(monkeypatch):
    from vervana.connectors import agmarknet as mod

    monkeypatch.setattr(mod, "PAGE_SIZE", 2)
    t = _install(
        monkeypatch,
        [
            (200, _page([_current_row(), _current_row(market="Pimpalgaon")], total=3)),
            (200, _page([_current_row(market="Nashik")], total=3)),
        ],
    )
    records = _fetch()
    assert [r.url.params["offset"] for r in t.requests] == ["0", "2"]
    assert len(records) == 3


def test_fetch_stops_at_max_records(monkeypatch):
    _install(monkeypatch, [(200, _page([_current_row(), _current_row(market="Nashik")]))])
    assert len(_fetch(max_records=1)) == 1


def test_fetch_empty_answer_is_no_data_not_error(monkeypatch):
    _install(monkeypatch, [(200, _page([])), (200, {"records": None, "total": 0})])
    assert _fetch(settings=_settings(agmarknet_lookback_days=2)) == []


def test_fetch_missing_key_fails_loudly_without_network(monkeypatch):
    from vervana.connectors.agmarknet import SourceAccessError

    t = _install(monkeypatch, [])
    with pytest.raises(SourceAccessError, match="VERVANA_DATA_GOV_IN_API_KEY"):
        _fetch(settings=_settings(data_gov_in_api_key=""))
    assert t.requests == []


def test_fetch_403_key_not_authorised_raises_access_error_without_key(monkeypatch):
    from vervana.connectors.agmarknet import FetchError, SourceAccessError

    t = _install(monkeypatch, [(403, {"error": "Key not authorised"})] * 4)
    with pytest.raises(SourceAccessError) as excinfo:
        _fetch()
    assert isinstance(excinfo.value, FetchError)
    msg = str(excinfo.value)
    assert "Key not authorised" in msg
    assert "VERVANA_DATA_GOV_IN_API_KEY" in msg
    assert _KEY not in msg
    assert len(t.requests) == 1  # a refused key is not retried


def test_fetch_other_4xx_fails_immediately_without_key_in_message(monkeypatch):
    from vervana.connectors.agmarknet import FetchError

    t = _install(monkeypatch, [(400, {"message": "bad filter"})] * 4)
    with pytest.raises(FetchError) as excinfo:
        _fetch()
    assert "bad filter" in str(excinfo.value)
    assert _KEY not in str(excinfo.value)
    assert len(t.requests) == 1


def test_fetch_retries_5xx_then_succeeds(monkeypatch):
    t = _install(monkeypatch, [(502, "Bad Gateway"), (200, _page([_current_row()]))])
    sleeps: list[float] = []
    records = _fetch(sleep=sleeps.append)
    assert len(records) == 1
    assert len(t.requests) == 2
    assert sleeps == [2.0]  # backoff_base * 2**0, from settings default


def test_fetch_retries_read_timeout_then_succeeds(monkeypatch):
    import httpx

    t = _install(
        monkeypatch, [httpx.ReadTimeout("slow server"), (200, _page([_current_row()]))]
    )
    assert len(_fetch()) == 1
    assert len(t.requests) == 2


def test_fetch_retries_non_json_200(monkeypatch):
    t = _install(monkeypatch, [(200, "<html>WAF</html>"), (200, _page([_current_row()]))])
    assert len(_fetch()) == 1
    assert len(t.requests) == 2


def test_fetch_exhausts_retries_with_clear_error(monkeypatch):
    import httpx

    from vervana.connectors.agmarknet import FetchError

    t = _install(monkeypatch, [httpx.ReadTimeout("slow server")] * 4)
    sleeps: list[float] = []
    with pytest.raises(FetchError) as excinfo:
        _fetch(sleep=sleeps.append)
    msg = str(excinfo.value)
    assert "VERVANA_AGMARKNET_TIMEOUT_SECONDS" in msg
    assert "ReadTimeout" in msg
    assert _KEY not in msg
    assert len(t.requests) == 4  # default VERVANA_AGMARKNET_MAX_RETRIES
    assert sleeps == [2.0, 4.0, 8.0, 16.0]  # capped exponential backoff


def test_fetch_translates_display_names_to_registry_aliases(monkeypatch):
    _install(monkeypatch, [(200, _page([_current_row(commodity="Ginger(Green)")]))])
    assert _fetch()[0]["commodity"] == "Ginger"


def test_network_budget_comes_from_settings(monkeypatch):
    from vervana.config import Settings

    monkeypatch.setenv("VERVANA_AGMARKNET_TIMEOUT_SECONDS", "300")
    monkeypatch.setenv("VERVANA_AGMARKNET_MAX_RETRIES", "6")
    monkeypatch.setenv("VERVANA_AGMARKNET_LOOKBACK_DAYS", "3")
    s = Settings(_env_file=None)
    assert s.agmarknet_timeout_seconds == 300.0
    assert s.agmarknet_max_retries == 6
    assert s.agmarknet_lookback_days == 3


def test_record_failure_persists_failed_run(session: Session):
    connector = AgmarknetConnector()
    run = connector.record_failure(session, mode="daily", exc=ValueError("boom"))
    assert run.status == "failed"
    assert "boom" in run.error
    failed = session.scalars(select(IngestRun).where(IngestRun.status == "failed")).all()
    assert len(failed) == 1


def test_logging_keeps_httpx_request_urls_out_of_logs():
    """httpx logs request URLs (with the data.gov.in api-key) at INFO."""
    import logging

    from vervana.logging import configure_logging

    configure_logging("INFO")
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING
