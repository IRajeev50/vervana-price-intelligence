"""AWiFS readings on the Intelligence page (offline)."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

import vervana.models  # noqa: F401 - register tables
from vervana.db.base import Base
from vervana.db.engine import make_engine, session_scope
from vervana.models.context import ContextSignal
from vervana.supply.awifs import AWIFS_SIGNAL_KIND, AWIFS_SOURCE
from vervana.supply.feeds import latest_awifs_readings


def _row(region: str, day: date, value: float, kind: str = AWIFS_SIGNAL_KIND) -> ContextSignal:
    return ContextSignal(
        signal_type=kind,
        region=region,
        on_date=day,
        value_numeric=value,
        value_text=f"zone {region}: median of 5 matched pairs (-0.119 to -0.007) vs a year earlier",
        source=AWIFS_SOURCE,
    )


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
    got = {r["district"]: (r["change"], r["verdict"]) for r in latest_awifs_readings(session)}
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


def test_page_says_so_when_there_are_none(client):
    assert "No readings saved yet" in client.get("/intelligence").text
