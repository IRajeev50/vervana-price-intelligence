"""Crop greenness readings on the Intelligence page: AWiFS, MODIS backup (offline)."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

import vervana.models  # noqa: F401 - register tables
from vervana.db.base import Base
from vervana.db.engine import make_engine, session_scope
from vervana.models.context import ContextSignal
from vervana.supply.awifs import AWIFS_SIGNAL_KIND, AWIFS_SOURCE
from vervana.supply.feeds import latest_greenness_readings
from vervana.supply.modis import MODIS_SIGNAL_KIND, MODIS_SOURCE


def _row(region: str, day: date, value: float, kind: str = AWIFS_SIGNAL_KIND) -> ContextSignal:
    return ContextSignal(
        signal_type=kind,
        region=region,
        on_date=day,
        value_numeric=value,
        value_text=f"zone {region}: median of 5 matched pairs (-0.119 to -0.007) vs a year earlier",
        source=MODIS_SOURCE if kind == MODIS_SIGNAL_KIND else AWIFS_SOURCE,
    )


def _modis(region: str, day: date, value: float) -> ContextSignal:
    return _row(region, day, value, kind=MODIS_SIGNAL_KIND)


def _by_district(session) -> dict[str, dict]:
    return {r["district"]: r for r in latest_greenness_readings(session)}


def test_modis_fills_districts_without_awifs(session):
    session.add_all(
        [_row("Nashik", date(2026, 11, 28), -0.0416), _modis("Kolar", date(2026, 12, 3), -0.004)]
    )
    session.flush()
    got = _by_district(session)
    assert got["Kolar"]["sensor"] == "MODIS (backup)"
    assert got["Kolar"]["verdict"] == "no clear change"
    assert got["Nashik"]["sensor"] == "AWiFS"


def test_awifs_wins_when_recent(session):
    session.add_all(
        [_row("Nashik", date(2026, 11, 28), -0.0416), _modis("Nashik", date(2026, 12, 10), -0.05)]
    )
    session.flush()
    got = _by_district(session)
    assert len(got) == 1
    assert (got["Nashik"]["sensor"], got["Nashik"]["change"]) == ("AWiFS", "-0.042")


def test_stale_awifs_gives_way_to_modis(session):
    session.add_all(
        [_row("Nashik", date(2026, 10, 1), -0.0416), _modis("Nashik", date(2026, 12, 10), -0.05)]
    )
    session.flush()
    got = _by_district(session)
    assert (got["Nashik"]["sensor"], got["Nashik"]["change"]) == ("MODIS (backup)", "-0.050")


def test_latest_reading_per_district_with_plain_verdict(session):
    new, old = date(2026, 11, 28), date(2026, 11, 4)
    session.add_all(
        [
            _row("Nashik", old, 0.2),
            _row("Nashik", new, -0.0416),
            _row("Indore", new, -0.0067),
            _row("Kolar", new, 0.05),
            _row("Agra", new, -0.5, kind="ndvi_anomaly"),  # another sensor: not listed here
        ]
    )
    session.flush()
    got = {r["district"]: (r["change"], r["verdict"]) for r in latest_greenness_readings(session)}
    assert got == {
        "Indore": ("-0.007", "no clear change"),
        "Kolar": ("+0.050", "greener"),
        "Nashik": ("-0.042", "less green"),
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'web.sqlite3'}"
    monkeypatch.setenv("VERVANA_DATABASE_URL", url)
    Base.metadata.create_all(make_engine(url))
    from vervana.web.app import app

    return TestClient(app)


def test_page_shows_readings_with_spread_and_credit(client):
    with session_scope() as s:
        s.add(_row("Nashik", date(2026, 11, 28), -0.0416))
    html = client.get("/intelligence").text
    assert "Crop greenness vs a year ago" in html
    assert "-0.042" in html and "less green" in html and "2026-11-28" in html
    assert "(-0.119 to -0.007)" in html
    assert "National Remote Sensing Centre, ISRO" in html
    assert "not used in any outlook" in html
    assert "<th>Source</th>" in html and ">AWiFS<" in html


def test_page_shows_modis_backup_rows_and_both_credits(client):
    with session_scope() as s:
        s.add(_row("Nashik", date(2026, 11, 28), -0.0416))
        s.add(_modis("Kolar", date(2026, 12, 3), -0.004))
    html = client.get("/intelligence").text
    assert "MODIS (backup)" in html
    # Stacks into labelled lines on phones, like the feeds table (six columns clip there).
    assert 'class="data data--stack"' in html and 'data-label="Basis"' in html
    assert "National Remote Sensing Centre, ISRO" in html and "NASA MODIS" in html


def test_page_says_so_when_there_are_none(client):
    html = client.get("/intelligence").text
    assert "No readings saved yet" in html
    assert "vervana supply modis-ndvi" in html
