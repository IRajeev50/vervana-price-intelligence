"""Vervana serving layer (M3): a browsable, provenance-first web app + JSON API.

Every displayed price links to its evidence (source_url + raw_quote) and shows its
source class and a confidence factor. The DMI accuracy disclaimer and GODL-India
attribution appear on every page (Part 7).
"""

from __future__ import annotations

import base64
import calendar as _calendar
import csv
import hmac
import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace as _NS

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from vervana.analytics.coverage import compute_coverage, r5_verdict
from vervana.confidence import price_confidence
from vervana.config import get_settings
from vervana.db.base import SourceClass
from vervana.db.engine import session_scope
from vervana.digest import build_digest, build_lines
from vervana.models.entities import Alias, Commodity, Market
from vervana.models.ingest import IngestRun
from vervana.models.observations import PriceObservation
from vervana.models.review import AliasReview
from vervana.repository.review import approve, pending
from vervana.setup_status import collect_setup_steps
from vervana.time import format_ist, now_utc, to_ist

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
STATIC_DIR = Path(__file__).parent / "static"
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _asset_version() -> str:
    """Cache-busting token for /static/app.css.

    The stylesheet URL is unversioned, so browsers (Safari especially) hold a
    stale copy after a deploy and render new markup with old CSS. Stamping the
    css file's mtime onto the link means any change ships a fresh URL and reaches
    every browser without a manual hard-refresh.
    """
    try:
        return str(int((STATIC_DIR / "app.css").stat().st_mtime))
    except OSError:
        return "0"


# Exposed to every template (base.html appends it to the stylesheet href).
TEMPLATES.env.globals["asset_ver"] = _asset_version()

app = FastAPI(title="Vervana — Price Intelligence")

from vervana.web.api import router as api_v1_router  # noqa: E402

app.include_router(api_v1_router)

app.mount(
    "/static",
    StaticFiles(directory=str(Path(__file__).parent / "static")),
    name="static",
)


@app.middleware("http")
async def site_basic_auth(request: Request, call_next):
    """Optional HTTP basic auth gate for the HTML pages (deploy-only).

    Active only when VERVANA_SITE_USER and VERVANA_SITE_PASSWORD are both set
    (see .env.example); otherwise every page stays open, as in local dev. The
    JSON API (/api/*) stays API-key gated and is not covered by this gate.
    """
    settings = get_settings()
    if not (settings.site_user and settings.site_password) or request.url.path.startswith("/api/"):
        return await call_next(request)
    expected = (
        "Basic "
        + base64.b64encode(f"{settings.site_user}:{settings.site_password}".encode()).decode()
    )
    if not hmac.compare_digest(request.headers.get("authorization", ""), expected):
        return PlainTextResponse(
            "Authentication required",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="vervana"'},
        )
    return await call_next(request)


def require_panel_auth(request: Request) -> None:
    """Gate the manual price panel (/panel) behind HTTP basic auth on a shared deploy.

    Uses the panel_* credentials, falling back to the site_* credentials. When
    neither is configured the panel stays open, so local dev is frictionless; a
    public read-only deployment can protect just the write surface by setting the
    panel credentials without gating the whole site.
    """
    settings = get_settings()
    user = settings.panel_user or settings.site_user
    password = settings.panel_password or settings.site_password
    if not (user and password):
        return
    expected = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    if not hmac.compare_digest(request.headers.get("authorization", ""), expected):
        raise HTTPException(
            status_code=401,
            detail="Authentication required to add panel prices",
            headers={"WWW-Authenticate": 'Basic realm="vervana-panel"'},
        )


def _paise_to_rupee(paise: int | None) -> str:
    return "—" if paise is None else f"₹{paise / 100:,.2f}"


def _confidence(obs: PriceObservation) -> float:
    return price_confidence(obs)


def _ctx(request: Request, **kw) -> dict:
    kw["request"] = request
    return kw


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    with session_scope() as s:
        stats = {
            "observations": s.scalar(select(func.count()).select_from(PriceObservation)) or 0,
            "commodities": s.scalar(select(func.count()).select_from(Commodity)) or 0,
            "markets": s.scalar(select(func.count()).select_from(Market)) or 0,
            "aliases": s.scalar(select(func.count()).select_from(Alias)) or 0,
            "pending_reviews": s.scalar(
                select(func.count()).select_from(AliasReview).where(AliasReview.status == "pending")
            )
            or 0,
        }
        last_run = s.scalar(select(IngestRun).order_by(IngestRun.started_at.desc()))
        last = None
        if last_run:
            last = {
                "when": format_ist(last_run.started_at),
                "status": last_run.status,
                "accepted": last_run.accepted,
                "rows_in": last_run.rows_in,
            }
        setup_steps = collect_setup_steps(s, get_settings())
    probe = _read_probe()
    delhi_today = probe[-1]["delhi_rows"] if probe else "—"
    return TEMPLATES.TemplateResponse(
        request,
        "dashboard.html",
        _ctx(
            request,
            stats=stats,
            last=last,
            delhi_today=delhi_today,
            probe_rows=len(probe),
            setup_steps=setup_steps,
            setup_all_ok=all(step.ok for step in setup_steps),
        ),
    )


@app.get("/prices", response_class=HTMLResponse)
def prices(
    request: Request,
    commodity: str = "",
    market: str = "",
    source_class: str = "",
    q: str = "",
    limit: int = 100,
):
    with session_scope() as s:
        stmt = (
            select(PriceObservation, Commodity.canonical_name, Market.canonical_name)
            .join(Commodity, Commodity.id == PriceObservation.commodity_id)
            .join(Market, Market.id == PriceObservation.market_id)
            .order_by(PriceObservation.observed_at.desc(), PriceObservation.id.desc())
        )
        if commodity:
            stmt = stmt.where(Commodity.canonical_name == commodity)
        if market:
            stmt = stmt.where(Market.canonical_name == market)
        if source_class:
            stmt = stmt.where(PriceObservation.source_class == source_class)
        if q:
            like = f"%{q}%"
            stmt = stmt.where(Commodity.canonical_name.ilike(like))
        rows = []
        for obs, cname, mname in s.execute(stmt.limit(limit)):
            rows.append(
                {
                    "id": obs.id,
                    "commodity": cname,
                    "market": mname,
                    "source_class": obs.source_class.value,
                    "source_label": (
                        "Ground proof · YouTube quote"
                        if '"source_type": "youtube_ground_proof"' in obs.raw_quote
                        else obs.source_class.value
                    ),
                    "low": _paise_to_rupee(obs.price_low_paise),
                    "high": _paise_to_rupee(obs.price_high_paise),
                    "canonical": _paise_to_rupee(obs.canonical_price_paise_per_kg),
                    "unit": obs.unit_raw,
                    "confidence": _confidence(obs),
                    "when": to_ist(obs.observed_at).strftime("%Y-%m-%d"),
                }
            )
        commodities = [
            c
            for (c,) in s.execute(
                select(Commodity.canonical_name).order_by(Commodity.canonical_name)
            )
        ]
        classes = [sc.value for sc in SourceClass]
        total_observations = s.scalar(select(func.count()).select_from(PriceObservation)) or 0
    return TEMPLATES.TemplateResponse(
        request,
        "prices.html",
        _ctx(
            request,
            rows=rows,
            commodities=commodities,
            classes=classes,
            f_commodity=commodity,
            f_market=market,
            f_source_class=source_class,
            q=q,
            total_observations=total_observations,
        ),
    )


@app.get("/evidence/{obs_id}", response_class=HTMLResponse)
def evidence(request: Request, obs_id: int):
    with session_scope() as s:
        obs = s.get(PriceObservation, obs_id)
        if obs is None:
            return HTMLResponse("<h1>404 — no such observation</h1>", status_code=404)
        commodity = s.get(Commodity, obs.commodity_id)
        market = s.get(Market, obs.market_id)
        from vervana.confidence import price_confidence_full

        full_conf, agree_basis = price_confidence_full(s, obs)
        data = {
            "id": obs.id,
            "commodity": commodity.canonical_name if commodity else "?",
            "market": market.canonical_name if market else "?",
            "source_class": obs.source_class.value,
            "time_basis": obs.time_basis.value,
            "low": _paise_to_rupee(obs.price_low_paise),
            "high": _paise_to_rupee(obs.price_high_paise),
            "point": _paise_to_rupee(obs.price_point_paise),
            "canonical": _paise_to_rupee(obs.canonical_price_paise_per_kg),
            "unit_raw": obs.unit_raw,
            "kg_equivalent": obs.unit_kg_equivalent,
            "conversion_confidence": obs.unit_conversion_confidence,
            "confidence": full_conf,
            "confidence_basis": f"reliability × conversion × agreement ({agree_basis})",
            "source_url": obs.source_url,
            "raw_quote": obs.raw_quote,
            "observed_at": format_ist(obs.observed_at),
            "created_at": format_ist(obs.created_at),
            "supersedes_id": obs.supersedes_id,
        }
    return TEMPLATES.TemplateResponse(request, "evidence.html", _ctx(request, o=data))


@app.get("/coverage", response_class=HTMLResponse)
def coverage(request: Request):
    reports = []
    with session_scope() as s:
        end = to_ist(now_utc()).date()
        start = end - timedelta(days=30)
        for name in ("Azadpur", "Keshopur"):
            m = s.scalar(select(Market).where(Market.canonical_name == name))
            if not m:
                continue
            rep = compute_coverage(s, market_id=m.id, start=start, end=end)
            reports.append(
                {
                    "market": rep.market,
                    "coverage": f"{rep.coverage_pct:.1%}",
                    "same_day": f"{rep.same_day_coverage_pct:.1%}",
                    "tracked": rep.tracked_commodities,
                    "verdict": r5_verdict(rep, is_live=True),
                }
            )
    return TEMPLATES.TemplateResponse(
        request, "coverage.html", _ctx(request, reports=reports, probe=_read_probe()[-14:])
    )


@app.get("/benchmark", response_class=HTMLResponse)
def benchmark_page(request: Request, commodity: str = "Onion"):
    from vervana.db.base import SourceClass

    with session_scope() as s:
        commodities = [
            c
            for (c,) in s.execute(
                select(Commodity.canonical_name)
                .join(PriceObservation, PriceObservation.commodity_id == Commodity.id)
                .where(PriceObservation.source_class == SourceClass.executed_summary)
                .distinct()
                .order_by(Commodity.canonical_name)
            )
        ]
        rows = []
        c = s.scalar(select(Commodity).where(Commodity.canonical_name == commodity))
        if c is not None:
            seen = set()
            for o, mname in s.execute(
                select(PriceObservation, Market.canonical_name)
                .join(Market, Market.id == PriceObservation.market_id)
                .where(
                    PriceObservation.commodity_id == c.id,
                    PriceObservation.source_class == SourceClass.executed_summary,
                    PriceObservation.canonical_price_paise_per_kg.is_not(None),
                )
                .order_by(PriceObservation.observed_at.desc())
            ):
                if mname in seen:
                    continue
                seen.add(mname)
                rows.append(
                    {
                        "market": mname,
                        "rupees": f"{o.canonical_price_paise_per_kg / 100:,.2f}",
                        "value": o.canonical_price_paise_per_kg,
                        "id": o.id,
                    }
                )
            rows.sort(key=lambda r: r["value"])
    return TEMPLATES.TemplateResponse(
        request,
        "benchmark.html",
        _ctx(request, rows=rows, commodities=commodities, commodity=commodity),
    )


@app.get("/digest", response_class=HTMLResponse)
def digest_page(request: Request):
    from vervana.digest import DEFAULT_BASKET, commodity_options

    # The buyer picks the basket via the dropdown; empty selection falls back to
    # the default basket rather than an empty board.
    picked = [c.strip() for c in request.query_params.getlist("item") if c.strip()]
    with session_scope() as s:
        options = commodity_options(s)
        valid = set(options["qcomm"]) | set(options["wholesale_only"])
        selected = [c for c in picked if c in valid]
        # Build the lines once and reuse them for the text payload (build_digest used
        # to recompute them - doubling the per-request work).
        lines = build_lines(s, selected or None)
        text = build_digest(s, lines=lines)
    priced = sum(1 for line in lines if line.ref_kg is not None or line.retail_kg is not None)
    complete = sum(1 for line in lines if line.ref_kg is not None and line.retail_kg is not None)
    return TEMPLATES.TemplateResponse(
        request,
        "digest.html",
        _ctx(
            request,
            digest=text,
            lines=lines,
            digest_date=to_ist(now_utc()).strftime("%d %b %Y"),
            priced=priced,
            complete=complete,
            options=options,
            selected=selected or list(DEFAULT_BASKET),
        ),
    )


# Quick-commerce manual panel: a human checks the apps and types today's prices.
# This is the sanctioned path (no scraping, see connectors/quickcommerce.py); each
# entry flows through the same importer and inherits full provenance.
QCOMM_PLATFORMS = ["Blinkit", "Zepto", "Swiggy Instamart", "BigBasket", "JioMart", "Amazon Fresh"]
QCOMM_PACKS = [
    ("0.25", "250 g"),
    ("0.5", "500 g"),
    ("1", "1 kg"),
    ("2", "2 kg"),
    ("5", "5 kg"),
]


def _recent_panel_entries(session, limit: int = 25) -> list[dict]:
    from vervana.models.retail import RetailOfferDetail

    rows = session.execute(
        select(PriceObservation, RetailOfferDetail, Commodity.canonical_name)
        .join(RetailOfferDetail, RetailOfferDetail.observation_id == PriceObservation.id)
        .join(Commodity, Commodity.id == PriceObservation.commodity_id)
        .where(PriceObservation.source_class == SourceClass.retail_offer)
        .order_by(PriceObservation.observed_at.desc(), PriceObservation.id.desc())
        .limit(limit)
    ).all()
    out = []
    for obs, detail, cname in rows:
        out.append(
            {
                "id": obs.id,
                "date": to_ist(obs.observed_at).strftime("%d %b"),
                "commodity": cname,
                "platform": detail.platform,
                "pack": detail.pack_size_raw,
                "price": f"₹{detail.selling_price_paise / 100:,.0f}",
                "per_kg": f"₹{obs.canonical_price_paise_per_kg / 100:,.0f}/kg",
            }
        )
    return out


@app.get("/panel", response_class=HTMLResponse, dependencies=[Depends(require_panel_auth)])
def qcomm_panel(request: Request, ok: str = "", err: str = ""):
    from vervana.digest import commodity_options

    with session_scope() as s:
        options = commodity_options(s)
        all_commodities = [
            c
            for (c,) in s.execute(
                select(Commodity.canonical_name).order_by(Commodity.canonical_name)
            )
        ]
        recent = _recent_panel_entries(s)
    return TEMPLATES.TemplateResponse(
        request,
        "panel.html",
        _ctx(
            request,
            platforms=QCOMM_PLATFORMS,
            packs=QCOMM_PACKS,
            panelled=options["qcomm"],
            all_commodities=all_commodities,
            recent=recent,
            today=to_ist(now_utc()).strftime("%Y-%m-%d"),
            ok=ok,
            err=err,
        ),
    )


@app.post("/panel", dependencies=[Depends(require_panel_auth)])
def qcomm_panel_submit(
    request: Request,
    commodity: str = Form(...),
    platform: str = Form(...),
    pack_kg: str = Form(...),
    pack_label: str = Form(""),
    selling_price_rupees: str = Form(...),
    mrp_rupees: str = Form(""),
    product_url: str = Form(""),
    observed_date: str = Form(""),
):
    from urllib.parse import quote

    from vervana.connectors.quickcommerce import QuickCommerceConnector

    date = observed_date.strip() or to_ist(now_utc()).strftime("%Y-%m-%d")
    label = pack_label.strip() or dict(QCOMM_PACKS).get(pack_kg, f"{pack_kg} kg")
    # Provenance: the actual product link is best; else a stable manual-panel URI so
    # the row is still traceable to who/where it was recorded (never left blank).
    src = product_url.strip() or (
        f"manual-panel://{platform.lower().replace(' ', '-')}/"
        f"{commodity.lower().replace(' ', '-')}/{label.replace(' ', '')}/{date}"
    )
    record = {
        "platform": platform,
        "sku_title": f"{commodity} {label}".strip(),
        "commodity": commodity,
        "pack_size_raw": label,
        "pack_kg": pack_kg,
        "mrp_rupees": mrp_rupees,
        "selling_price_rupees": selling_price_rupees,
        "fees_rupees": "",
        "observed_date": date,
        "source_url": src,
    }
    with session_scope() as s:
        res = QuickCommerceConnector().ingest(s, [record], mode="panel")
    if res.accepted:
        return RedirectResponse(f"/panel?ok={quote(f'{commodity} · {platform}')}", status_code=303)
    reason = res.rejections[0][0] if res.rejections else "could not record entry"
    return RedirectResponse(f"/panel?err={quote(reason)}", status_code=303)


# --- Sourcing: landed-cost optimiser + mandi-based supplier / buyer directory ---


@app.get("/sourcing", response_class=HTMLResponse)
def sourcing_page(request: Request, commodity: str = "Onion", buyer_state: str = ""):
    """Rank sourcing mandis by estimated landed cost (wholesale + freight)."""
    from vervana.geo import states as geo_states
    from vervana.repository.sourcing import (
        landed_cost_ranking,
        list_suppliers,
        sourced_commodities,
    )

    settings = get_settings()
    with session_scope() as s:
        commodities = sourced_commodities(s)
        result = landed_cost_ranking(
            s, commodity, buyer_state or None, settings.freight_rate_per_tonne_km
        )
        suppliers = list_suppliers(s, commodity)
    return TEMPLATES.TemplateResponse(
        request,
        "sourcing.html",
        _ctx(
            request,
            commodities=commodities,
            commodity=commodity,
            states=geo_states(),
            buyer_state=buyer_state,
            result=result,
            suppliers=suppliers,
        ),
    )


@app.get("/sourcing/buyers", response_class=HTMLResponse)
def sourcing_buyers_page(request: Request, ok: str = "", err: str = ""):
    from vervana.repository.sourcing import list_buyers, sourced_commodities

    with session_scope() as s:
        buyers = list_buyers(s)
        commodities = sourced_commodities(s)
    return TEMPLATES.TemplateResponse(
        request,
        "buyers.html",
        _ctx(request, buyers=buyers, commodities=commodities, states=None, ok=ok, err=err),
    )


@app.post("/sourcing/buyers", dependencies=[Depends(require_panel_auth)])
def sourcing_buyers_add(
    request: Request,
    name: str = Form(...),
    kind: str = Form(""),
    city: str = Form(""),
    state: str = Form(""),
    commodities: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    note: str = Form(""),
):
    from urllib.parse import quote

    from vervana.repository.sourcing import add_buyer

    if not name.strip():
        return RedirectResponse("/sourcing/buyers?err=name+required", status_code=303)
    with session_scope() as s:
        add_buyer(
            s,
            name=name.strip(),
            kind=kind.strip(),
            city=city.strip(),
            state=state.strip(),
            commodities=commodities.strip(),
            phone=phone.strip(),
            email=email.strip(),
            note=note.strip(),
            source="added via sourcing directory",
        )
    return RedirectResponse(f"/sourcing/buyers?ok={quote(name.strip())}", status_code=303)


@app.get(
    "/sourcing/contact", response_class=HTMLResponse, dependencies=[Depends(require_panel_auth)]
)
def sourcing_contact_form(request: Request, market_id: int, market: str = "", ok: str = ""):
    from vervana.repository.sourcing import supplier_contacts

    with session_scope() as s:
        existing = [
            {"contact_name": c.contact_name, "role": c.role, "phone": c.phone, "source": c.source}
            for c in supplier_contacts(s, market_id)
        ]
    return TEMPLATES.TemplateResponse(
        request,
        "supplier_contact.html",
        _ctx(request, market_id=market_id, market=market, existing=existing, ok=ok),
    )


@app.post("/sourcing/contact", dependencies=[Depends(require_panel_auth)])
def sourcing_contact_add(
    request: Request,
    market_id: int = Form(...),
    market: str = Form(""),
    contact_name: str = Form(...),
    role: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    note: str = Form(""),
    source: str = Form(""),
):
    from urllib.parse import quote

    from vervana.repository.sourcing import add_supplier_contact

    if not contact_name.strip():
        url = f"/sourcing/contact?market_id={market_id}&market={quote(market)}"
        return RedirectResponse(url, status_code=303)
    with session_scope() as s:
        add_supplier_contact(
            s,
            market_id=market_id,
            contact_name=contact_name.strip(),
            role=role.strip(),
            phone=phone.strip(),
            email=email.strip(),
            note=note.strip(),
            source=source.strip() or "manual entry",
        )
    cn = quote(contact_name.strip())
    url = f"/sourcing/contact?market_id={market_id}&market={quote(market)}&ok={cn}"
    return RedirectResponse(url, status_code=303)


# Supplier self-registration: OPEN (a supplier lists themselves - that is the point).
# Entries are marked self-registered/unverified so a buyer can tell them from the
# official-directory suppliers; a real deployment would add moderation/captcha.
SELF_SOURCE = "Self-registered (unverified)"


@app.get("/sourcing/register", response_class=HTMLResponse)
def sourcing_register_form(request: Request, ok: str = "", err: str = ""):
    from vervana.geo import states as geo_states
    from vervana.repository.sourcing import sourced_commodities

    with session_scope() as s:
        commodities = sourced_commodities(s)
    return TEMPLATES.TemplateResponse(
        request,
        "register.html",
        _ctx(request, commodities=commodities, states=geo_states(), ok=ok, err=err),
    )


@app.post("/sourcing/register")
async def sourcing_register_submit(request: Request):
    from urllib.parse import quote

    from vervana.repository.sourcing import import_suppliers, sourced_commodities

    # Read the multi-value "commodity" checkboxes from the form directly.
    form = await request.form()
    name = (form.get("name") or "").strip()
    org_type = (form.get("org_type") or "").strip()
    state = (form.get("state") or "").strip()
    district = (form.get("district") or "").strip()
    phone = (form.get("phone") or "").strip()
    email = (form.get("email") or "").strip()
    commodity = [c for c in form.getlist("commodity") if isinstance(c, str)]

    if not name:
        return RedirectResponse("/sourcing/register?err=Your+name+is+required", status_code=303)
    if not (phone.strip() or email.strip()):
        return RedirectResponse(
            "/sourcing/register?err=A+phone+or+email+is+required+so+buyers+can+reach+you",
            status_code=303,
        )
    with session_scope() as s:
        valid = set(sourced_commodities(s))
        comms = [c for c in commodity if c in valid]
        if not comms:
            return RedirectResponse(
                "/sourcing/register?err=Pick+at+least+one+commodity+you+supply", status_code=303
            )
        records = [
            {
                "commodity": c,
                "name": name,
                "org_type": org_type.strip() or "Self-listed supplier",
                "state": state.strip() or None,
                "district": district.strip() or None,
                "address": None,
                "contact_name": None,
                "phone": phone.strip() or None,
                "email": email.strip() or None,
                "source": SELF_SOURCE,
                "source_url": "self-registration",
            }
            for c in comms
        ]
        import_suppliers(s, records)
    msg = f"{name} listed for {', '.join(comms)}"
    return RedirectResponse(f"/sourcing/register?ok={quote(msg)}", status_code=303)


@app.get("/book", response_class=HTMLResponse)
def book_page(
    request: Request,
    horizon: int = 14,
    study: list[str] = Query(default=[]),  # noqa: B008 — FastAPI query-list default idiom
):
    """The Book (M17): inventory lots + advisory decisions, plus a lot-free study."""
    from vervana.book.service import (
        decide_for_lot,
        rank_by_spread,
        study_commodities,
        study_commodity,
    )
    from vervana.repository.inventory import current_positions

    rows = []
    study_rows = []
    with session_scope() as s:
        for pos in current_positions(s):
            commodity = s.get(Commodity, pos.lot.commodity_id)
            ctx = decide_for_lot(s, pos.lot, horizon_days=horizon)
            d = ctx.decision
            rows.append(
                _NS(
                    lot_id=pos.lot.id,
                    commodity=commodity.canonical_name if commodity else "?",
                    market=ctx.market,
                    status=pos.status,
                    remaining_kg=pos.remaining_kg,
                    quantity_kg=float(pos.lot.quantity_kg),
                    purchase_rupees=pos.lot.purchase_price_paise_per_kg / 100,
                    warehouse=pos.lot.warehouse,
                    verdict=d.verdict,
                    why=d.why,
                    evidence=d.evidence,
                    assumptions=d.assumptions,
                    uncertainties=d.uncertainties,
                    invalidated_if=d.invalidated_if,
                    note=ctx.note,
                    flood_line=ctx.flood_line,
                )
            )

        all_commodities = study_commodities(s)
        selected = [c for c in study if c in set(all_commodities)]
        studies = [study_commodity(s, name, horizon_days=horizon) for name in selected]
        ranked = rank_by_spread(studies)  # widest cross-market spread first
        for rank, st in enumerate(ranked, start=1):
            d = st.decision
            study_rows.append(
                _NS(
                    rank=rank,
                    commodity=st.commodity,
                    market=st.market,
                    n_days=st.n_days,
                    n_markets=st.n_markets,
                    price_lo=None if st.price_lo_paise is None else st.price_lo_paise / 100,
                    price_mid=None if st.price_mid_paise is None else st.price_mid_paise / 100,
                    price_hi=None if st.price_hi_paise is None else st.price_hi_paise / 100,
                    spread=None if st.spread_paise is None else st.spread_paise / 100,
                    verdict=d.verdict,
                    why=d.why,
                    evidence=d.evidence,
                    assumptions=d.assumptions,
                    uncertainties=d.uncertainties,
                    invalidated_if=d.invalidated_if,
                    flood_line=st.flood_line,
                    arrivals_note=st.arrivals_note,
                )
            )

    return TEMPLATES.TemplateResponse(
        request,
        "book.html",
        _ctx(
            request,
            rows=rows,
            horizon=horizon,
            all_commodities=all_commodities,
            selected=selected,
            study_rows=study_rows,
        ),
    )


@app.get("/forecast", response_class=HTMLResponse)
def forecast_page(request: Request):
    from vervana.forecast import load_decision
    from vervana.forecast.runner import prospective_summary

    with session_scope() as s:
        summary = prospective_summary(s)
    decision = load_decision()
    return TEMPLATES.TemplateResponse(
        request,
        "forecast.html",
        _ctx(request, decision=decision, summary=summary),
    )


# --- Agricultural intelligence (M9 + M10: portfolio, calendar, saved outlooks) ---
#
# No-lookahead rule (M10): past dates are served ONLY from the append-only
# intelligence_report store. The platform never recomputes what it "would have
# said" on a past date - historical analysis means the actual saved record,
# unedited. Generating an outlook is always a "now" action.


def _record_view(rec) -> _NS:
    """Normalise a stored report_json back into the shape intelligence.html uses."""
    d = json.loads(rec.report_json)

    def step_status(s: dict) -> str:
        if s.get("direction") == "unknown":
            return "insufficient evidence"
        sts = {i.get("status") for i in s.get("inputs", [])}
        if "simulated" in sts:
            return "simulated"
        if sts == {"observed"}:
            return "observed"
        return "derived"

    steps = [
        _NS(
            name=s["name"],
            finding=s["finding"],
            direction=_NS(value=s.get("direction", "unknown")),
            confidence=s.get("confidence", 0.0),
            status=step_status(s),
            missing=s.get("missing", []),
        )
        for s in d.get("steps", [])
    ]
    signals = [
        _NS(
            kind=g["kind"],
            region=g.get("region", ""),
            value_numeric=g.get("value_numeric"),
            value_text=g.get("value_text"),
            status=_NS(value=g.get("status", "missing")),
            source=g.get("source", ""),
            note=g.get("note", ""),
        )
        for g in d.get("signals", [])
    ]
    return _NS(
        commodity=d["commodity"],
        made_at_utc=d["made_at_utc"],
        horizon=_NS(label=d["horizon"]["label"], basis=d["horizon"]["basis"]),
        verdict=d["verdict"],
        verdict_reason=d["verdict_reason"],
        n_observed=d["n_observed"],
        n_simulated=d["n_simulated"],
        n_missing=d["n_missing"],
        confidence=d["confidence"],
        steps=steps,
        signals=signals,
        price_context=d.get("price_context", {}),
    )


def _regions_for(signals) -> list[str]:
    return sorted({g.region for g in signals if g.region and g.status.value != "missing"})


@app.get("/intelligence", response_class=HTMLResponse)
def intelligence_index(request: Request):
    from vervana.intelligence.crops import forecast_horizon, load_profiles
    from vervana.models.intelligence import IntelligenceReportRecord
    from vervana.supply.feeds import collect_feed_status, latest_greenness_readings

    profiles = load_profiles()
    horizons = [forecast_horizon(p) for p in profiles.values()]
    with session_scope() as s:
        latest: dict = {}
        for rec in s.scalars(
            select(IntelligenceReportRecord).order_by(IntelligenceReportRecord.made_at.desc())
        ):
            latest.setdefault(rec.commodity, rec)
        crops = []
        for name, profile in profiles.items():
            h = forecast_horizon(profile)
            rec = latest.get(name)
            info = None
            if rec is not None:
                d = json.loads(rec.report_json)
                direction = next(
                    (
                        st.get("direction", "unknown")
                        for st in d.get("steps", [])
                        if st.get("name") == "price_pressure"
                    ),
                    "unknown",
                )
                alerts = []
                if rec.n_simulated:
                    alerts.append({"tone": "warn", "text": "simulated inputs cap confidence"})
                if rec.n_missing:
                    alerts.append({"tone": "missing", "text": f"{rec.n_missing} missing input(s)"})
                info = {
                    "id": rec.id,
                    "verdict": rec.verdict,
                    "confidence": rec.confidence,
                    "n_observed": rec.n_observed,
                    "n_simulated": rec.n_simulated,
                    "n_missing": rec.n_missing,
                    "direction": direction,
                    "made_at_ist": format_ist(rec.made_at),
                    "alerts": alerts,
                }
            crops.append(
                {
                    "commodity": name,
                    "horizon_label": h.label,
                    "horizon_basis": h.basis,
                    "latest": info,
                }
            )
        readings = latest_greenness_readings(s)

    return TEMPLATES.TemplateResponse(
        request,
        "intelligence_index.html",
        _ctx(
            request,
            crops=crops,
            horizons=horizons,
            feeds=collect_feed_status(get_settings()),
            readings=readings,
        ),
    )


def _month_nav(month: str) -> tuple[int, int, str, str]:
    year, mon = int(month[:4]), int(month[5:7])
    prev_y, prev_m = (year - 1, 12) if mon == 1 else (year, mon - 1)
    next_y, next_m = (year + 1, 1) if mon == 12 else (year, mon + 1)
    return prev_y, prev_m, f"{prev_y:04d}-{prev_m:02d}", f"{next_y:04d}-{next_m:02d}"


def _history_page(request: Request, month: str, commodity: str, day: date | None):
    from vervana.intelligence.crops import load_profiles
    from vervana.models.intelligence import IntelligenceReportRecord

    try:
        date(int(month[:4]), int(month[5:7]), 1)
        if len(month) != 7 or month[4] != "-":
            raise ValueError
    except (ValueError, IndexError):
        month = to_ist(now_utc()).strftime("%Y-%m")
    _, _, prev_month, next_month = _month_nav(month)

    with session_scope() as s:
        stmt = select(IntelligenceReportRecord).order_by(IntelligenceReportRecord.made_at)
        if commodity:
            stmt = stmt.where(IntelligenceReportRecord.commodity == commodity)
        recs = list(s.scalars(stmt))

    by_day: dict[date, list] = {}
    for r in recs:
        by_day.setdefault(to_ist(r.made_at).date(), []).append(r)

    year, mon = int(month[:4]), int(month[5:7])
    today = to_ist(now_utc()).date()
    if day is None and (year, mon) == (today.year, today.month):
        day = today

    cells = []
    for week in _calendar.monthcalendar(year, mon):
        for dnum in week:
            if dnum == 0:
                cells.append({"day": None})
            else:
                d = date(year, mon, dnum)
                cells.append(
                    {
                        "day": dnum,
                        "iso": d.isoformat(),
                        "count": len(by_day.get(d, [])),
                        "is_today": d == today,
                    }
                )

    day_records = []
    if day is not None:
        for r in by_day.get(day, []):
            day_records.append(
                {
                    "id": r.id,
                    "commodity": r.commodity,
                    "made_at_ist": format_ist(r.made_at),
                    "verdict": r.verdict,
                    "confidence": r.confidence,
                    "n_observed": r.n_observed,
                    "n_simulated": r.n_simulated,
                    "n_missing": r.n_missing,
                }
            )

    month_label = date(year, mon, 1).strftime("%B %Y")
    return TEMPLATES.TemplateResponse(
        request,
        "intelligence_history.html",
        _ctx(
            request,
            month=month,
            month_label=month_label,
            prev_month=prev_month,
            next_month=next_month,
            cells=cells,
            day=day.day if day else None,
            day_label=day.strftime("%A, %-d %B %Y") if day else None,
            records=day_records,
            n_records=sum(len(v) for k, v in by_day.items() if k.month == mon and k.year == year),
            commodities=list(load_profiles().keys()),
            commodity=commodity,
        ),
    )


@app.get("/intelligence/history", response_class=HTMLResponse)
def intelligence_history(request: Request, month: str = "", commodity: str = ""):
    month = month or to_ist(now_utc()).strftime("%Y-%m")
    return _history_page(request, month, commodity, None)


@app.get("/intelligence/history/{day}", response_class=HTMLResponse)
def intelligence_history_day(request: Request, day: str, commodity: str = ""):
    try:
        d = date.fromisoformat(day)
    except ValueError:
        return HTMLResponse("<h1>404 — not a date (YYYY-MM-DD)</h1>", status_code=404)
    return _history_page(request, d.strftime("%Y-%m"), commodity, d)


@app.get("/intelligence/record/{rec_id}", response_class=HTMLResponse)
def intelligence_record(request: Request, rec_id: int):
    from vervana.models.intelligence import IntelligenceReportRecord

    with session_scope() as s:
        rec = s.get(IntelligenceReportRecord, rec_id)
        if rec is None:
            return HTMLResponse("<h1>404 — no such saved outlook</h1>", status_code=404)
        report = _record_view(rec)
        record = _NS(id=rec.id, made_at_ist=format_ist(rec.made_at))
    return TEMPLATES.TemplateResponse(
        request,
        "intelligence.html",
        _ctx(
            request,
            report=report,
            signals=report.signals,
            regions=_regions_for(report.signals),
            region="",
            stored=True,
            record=record,
        ),
    )


@app.post("/intelligence/{commodity}/save")
def intelligence_save(commodity: str):
    from vervana.intelligence import build_report, save_record

    with session_scope() as s:
        report = build_report(s, commodity)
        rec_id = save_record(s, report)
    return RedirectResponse(f"/intelligence/record/{rec_id}", status_code=303)


@app.get("/intelligence/{commodity}", response_class=HTMLResponse)
def intelligence_detail(request: Request, commodity: str, region: str = ""):
    from vervana.intelligence import build_report

    with session_scope() as s:
        report = build_report(s, commodity)
    signals = report.signals
    if region:
        signals = [g for g in signals if g.region == region]
    return TEMPLATES.TemplateResponse(
        request,
        "intelligence.html",
        _ctx(
            request,
            report=report,
            signals=signals,
            regions=_regions_for(report.signals),
            region=region,
            stored=False,
            record=None,
        ),
    )


@app.get("/api/intelligence/records/{rec_id}")
def api_intelligence_record(rec_id: int):
    from vervana.models.intelligence import IntelligenceReportRecord

    with session_scope() as s:
        rec = s.get(IntelligenceReportRecord, rec_id)
        if rec is None:
            return {"error": "not found"}
        return {
            "id": rec.id,
            "commodity": rec.commodity,
            "made_at": rec.made_at.isoformat(),
            "horizon_label": rec.horizon_label,
            "verdict": rec.verdict,
            "n_observed": rec.n_observed,
            "n_simulated": rec.n_simulated,
            "n_missing": rec.n_missing,
            "confidence": rec.confidence,
            "report": json.loads(rec.report_json),
        }


@app.get("/intelligence/{commodity}/report.pdf")
def intelligence_pdf(commodity: str):
    from vervana.intelligence.report import build_report
    from vervana.policy import render_intelligence_pdf

    with session_scope() as session:
        report = build_report(session, commodity)
    body = render_intelligence_pdf(report.to_dict())
    filename = f"v-ai-{commodity.lower().replace(' ', '-')}-intelligence.pdf"
    return Response(
        body,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/policy-impact/{commodity}")
def api_policy_impact(commodity: str):
    from vervana.intelligence.report import build_report
    from vervana.policy import build_policy_impact

    with session_scope() as session:
        price_context = build_report(session, commodity).price_context
    return build_policy_impact(commodity, price_context)


@app.get("/policy-impact/{commodity}", response_class=HTMLResponse)
def policy_impact_page(request: Request, commodity: str):
    from vervana.intelligence.report import build_report
    from vervana.policy import build_policy_impact

    with session_scope() as session:
        price_context = build_report(session, commodity).price_context
    impact = build_policy_impact(commodity, price_context)
    return TEMPLATES.TemplateResponse(request, "policy_impact.html", _ctx(request, impact=impact))


@app.get("/policy-impact/{commodity}/report.pdf")
def policy_impact_pdf(commodity: str):
    from vervana.intelligence.report import build_report
    from vervana.policy import build_decision_brief, render_policy_pdf

    with session_scope() as session:
        price_context = build_report(session, commodity).price_context
    body = render_policy_pdf(build_decision_brief(commodity, price_context))
    filename = f"v-ai-{commodity.lower().replace(' ', '-')}-policy-impact.pdf"
    return Response(
        body,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/review", response_class=HTMLResponse)
def review_list(request: Request):
    with session_scope() as s:
        items = []
        for r in pending(s, limit=100):
            alias = s.get(Alias, r.alias_id)
            items.append(
                {
                    "id": r.id,
                    "alias": alias.alias_text,
                    "target": f"{alias.canonical_type.value}#{alias.canonical_id}",
                    "method": r.method or "manual",
                    "score": f"{float(r.score):.0f}" if r.score is not None else "—",
                }
            )
    return TEMPLATES.TemplateResponse(request, "review.html", _ctx(request, items=items))


@app.post("/review/{review_id}/approve")
def review_approve(review_id: int, reviewer: str = Form(...)):
    with session_scope() as s:
        approve(s, review_id, reviewer=reviewer or "web-user")
    return RedirectResponse("/review", status_code=303)


@app.get("/ingest", response_class=HTMLResponse)
def ingest_history(request: Request):
    with session_scope() as s:
        runs = []
        for r in s.scalars(select(IngestRun).order_by(IngestRun.started_at.desc()).limit(30)):
            runs.append(
                {
                    "id": r.id,
                    "when": format_ist(r.started_at),
                    "mode": r.mode,
                    "status": r.status,
                    "rows_in": r.rows_in,
                    "accepted": r.accepted,
                    "rejected": r.rejected,
                }
            )
    return TEMPLATES.TemplateResponse(request, "ingest.html", _ctx(request, runs=runs))


# --- JSON API (so every number traces to an API row) ---------------------------------
@app.get("/api/stats")
def api_stats():
    with session_scope() as s:
        return {
            "observations": s.scalar(select(func.count()).select_from(PriceObservation)) or 0,
            "commodities": s.scalar(select(func.count()).select_from(Commodity)) or 0,
            "markets": s.scalar(select(func.count()).select_from(Market)) or 0,
        }


@app.get("/api/observations/{obs_id}")
def api_observation(obs_id: int):
    with session_scope() as s:
        o = s.get(PriceObservation, obs_id)
        if o is None:
            return {"error": "not found"}
        return {
            "id": o.id,
            "commodity_id": o.commodity_id,
            "market_id": o.market_id,
            "source_class": o.source_class.value,
            "price_low_paise": o.price_low_paise,
            "price_high_paise": o.price_high_paise,
            "price_point_paise": o.price_point_paise,
            "canonical_price_paise_per_kg": o.canonical_price_paise_per_kg,
            "unit_raw": o.unit_raw,
            "source_url": o.source_url,
            "raw_quote": o.raw_quote,
            "observed_at": o.observed_at.isoformat(),
            "time_basis": o.time_basis.value,
        }


def _read_probe() -> list[dict]:
    path = REPO_ROOT / "data" / "coverage_probe.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as fh:
        return [
            {**r, "total_rows": int(r["total_rows"]), "delhi_rows": int(r["delhi_rows"])}
            for r in csv.DictReader(fh)
        ]


@app.get("/districts", response_class=HTMLResponse)
def district_directory_page(
    request: Request, state: str = "", q: str = "", sort: str = "production"
):
    """District-wise insights: national directory, key figures only per district.

    Tap a district to open its full detail card. Read-only; figures come from
    the derived rollup (official DES/APY rows, annualised without double-count).
    """
    from vervana.models.crop_production import CropProductionRecord
    from vervana.repository.crop_production import SORTS, district_directory

    if sort not in SORTS:
        sort = "production"
    with session_scope() as s:
        data = district_directory(s, state=state, q=q, sort=sort)
        raw_rows = s.scalar(select(func.count()).select_from(CropProductionRecord)) or 0
    return TEMPLATES.TemplateResponse(
        request,
        "district_insights.html",
        _ctx(
            request,
            directory=data,
            f_state=state,
            q=q,
            sort=sort,
            raw_rows=raw_rows,
        ),
    )


@app.get("/districts/{state}/{district}", response_class=HTMLResponse)
def district_detail_page(request: Request, state: str, district: str, crop: str = ""):
    """One district's full insight card: the detail behind a directory tap."""
    from vervana.repository.crop_production import district_detail

    with session_scope() as s:
        detail = district_detail(s, state, district, crop=crop)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"no crop data for {district}, {state}")
    return TEMPLATES.TemplateResponse(
        request,
        "district_detail.html",
        _ctx(request, **detail, latest_year_label=detail["insight"]["latest_year"]),
    )


@app.get("/aspirational", response_class=HTMLResponse)
def aspirational_page(request: Request, state: str = ""):
    """NITI Aspirational Districts: membership + framework + supply overlay.

    Programme membership and the thematic framework are fully sourced; the
    live KPI/ranking scores are NOT shown because NITI publishes no open,
    licensed bulk feed for them (RISK[R14]) - we do not invent them.
    """
    from vervana.repository.aspirational import listing, overview

    with session_scope() as s:
        ov = overview(s)
        rows = listing(s, state=state) if ov["total"] else []
        states = [r["state"] for r in ov["by_state"]]
    return TEMPLATES.TemplateResponse(
        request,
        "aspirational.html",
        _ctx(request, ov=ov, rows=rows, states=states, active_state=state),
    )
