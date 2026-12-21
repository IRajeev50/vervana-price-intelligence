# MODIS Crop Greenness Backup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A display-only MODIS greenness reading per watch district, shown on the Intelligence page wherever AWiFS has no recent reading.

**Architecture:** A pure maths module (`supply/modis.py`) turns MODIS 8-day reflectance and state-flag grids into a year-on-year NDVI change. A connector (`connectors/modis.py`) fetches those grids from the keyless ORNL subset API and stores `ndvi_anomaly_modis` rows, mirroring the AWiFS connector's record shape and ingest. The CLI, an admin endpoint and the daily workflow run it; the page picks AWiFS or MODIS per district.

**Tech Stack:** Python 3.12, httpx (with `MockTransport` in tests), numpy, SQLAlchemy, Typer, FastAPI/Jinja, pytest (offline only).

**Spec:** `docs/superpowers/specs/2026-12-21-modis-ndvi-backup-design.md`

## Global Constraints

- Signal kind `ndvi_anomaly_modis`; it must appear in **no** `STEP_SIGNALS` list (display only, never scored).
- Products `MOD09A1` and `MYD09A1`; bands `sur_refl_b01`, `sur_refl_b02`, `sur_refl_state_500m`.
- API base `https://modis.ornl.gov/rst/api/v1/`; no login; header `Accept: application/json`.
- Box: `kmAboveBelow=5`, `kmLeftRight=5` (same ~10 km box as the other feeds).
- Under 50% of pixels clear in both years = no pair. Fewer than 3 pairs = missing (`too_few_clear_pairs`).
- Reading = median change over all pairs from both satellites; dated at the newest current composite used.
- Default window `--days 32`. Under 0.03 = "no clear change" (reuse `MIN_CLEAR_CHANGE` from `supply/awifs.py`).
- Page: AWiFS wins unless it is more than 30 days older than the MODIS reading for that district.
- Tests never touch the network; ruff clean on every touched file.

## Review Focus

1. **Window across New Year** (e.g. run on 2027-01-10 with 32 days): composites from late 2026 and early 2027 must each pair with the composite of the same day-of-year one year earlier. Test in Task 2.
2. **Latest composite not yet published, or a whole year missing from the answer:** unmatched dates are skipped, not errors. Test in Task 2.
3. **One zone's request fails (timeout, 5xx, bad JSON):** that zone gets `error` and `anomaly=None`, the other zones still run, and the run is recorded. Test in Task 2.
4. **Two zones at the same point (kolar-tomato, kolar-capsicum):** fetched once, stored once per district and date; re-running adds nothing. Test in Task 2.
5. **Endpoint runtime on the live host:** 15 distinct points x 12 requests must finish inside the workflow's 600 s `curl --max-time`. Measured in Task 5; if over 300 s locally, run zones on a 4-worker thread pool.

---

### Task 1: MODIS maths (no network)

**Files:**
- Create: `src/vervana/supply/modis.py`
- Test: `tests/test_modis.py`

**Interfaces:**
- Produces:
  - Constants `MODIS_SIGNAL_KIND = "ndvi_anomaly_modis"`, `MODIS_PRODUCTS = ("MOD09A1", "MYD09A1")`, `MODIS_SOURCE` (text: "NASA MODIS Terra/Aqua 8-day surface reflectance (MOD09A1/MYD09A1) via ORNL DAAC; NDVI computed by Vervana"), `MODIS_SOURCE_URL = "https://modis.ornl.gov/"`, `MIN_CLEAR_SHARE = 0.5`, `MIN_PAIRS = 3`.
  - `@dataclass(frozen=True) class Composite: red: np.ndarray; nir: np.ndarray; state: np.ndarray` (1-D int arrays, same length).
  - `clear(c: Composite) -> np.ndarray` (bool mask).
  - `pair_ndvi(now: Composite, then: Composite) -> tuple[float, float] | None` (mean NDVI now, then, over pixels clear in both).

- [ ] **Step 1: Write the failing tests**

```python
def _c(red, nir, state): return Composite(np.array(red), np.array(nir), np.array(state))

def test_clear_uses_state_flags_and_valid_range():
    # 0 = clear; 1 = cloudy; 4 = shadow; 1<<10 = internal cloud; 1<<8 = cirrus; 80 = clear (land/aerosol bits only)
    c = _c([500]*7, [3000]*7, [0, 1, 4, 1 << 10, 1 << 8, 80, 0])
    c.red[6] = -28672  # fill value
    assert clear(c).tolist() == [True, False, False, False, False, True, False]

def test_pair_uses_pixels_clear_in_both_years():
    now = _c([500, 500, 500, 500], [3000, 3000, 3000, 3000], [0, 0, 0, 1])
    then = _c([500, 500, 500, 500], [2000, 2000, 2000, 2000], [0, 0, 1, 0])
    n, t = pair_ndvi(now, then)
    assert n == pytest.approx(2500 / 3500) and t == pytest.approx(1500 / 2500)

def test_pair_missing_under_half_clear():
    now = _c([500]*4, [3000]*4, [0, 1, 1, 0])
    then = _c([500]*4, [3000]*4, [0, 0, 0, 1])
    assert pair_ndvi(now, then) is None  # 1 of 4 clear in both
```

- [ ] **Step 2: Run** `uv run pytest tests/test_modis.py -v` — expect ImportError.

- [ ] **Step 3: Implement** in `src/vervana/supply/modis.py`. Clear means: state bits 0-1 == 0, bit 2 == 0, bits 8-9 == 0, bit 10 == 0, and `0 < red <= 16000` and `0 < nir <= 16000`. Land/water bits (3-5) are not filtered, matching AWiFS (all surfaces in the box). NDVI per pixel = `(nir - red) / (nir + red)`.

- [ ] **Step 4: Run** the tests — expect PASS. `uv run ruff check src/vervana/supply/modis.py tests/test_modis.py` clean.

- [ ] **Step 5: Commit** `feat(supply): MODIS NDVI maths with state-flag cloud screening`.

### Task 2: MODIS connector (fetch + ingest)

**Files:**
- Create: `src/vervana/connectors/modis.py`
- Test: `tests/test_modis.py` (append)

**Interfaces:**
- Consumes: Task 1 names.
- Produces: `class ModisNdviConnector(Connector)` with `name = "modis-ndvi"`, `enabled()` = base check only (no credentials), and
  - `fetch_raw(self, *, zones: list[SupplyZone], as_of: date, days: int = 32, transport: httpx.BaseTransport | None = None) -> list[dict]`, one record per zone: `{"zone", "district", "on_date": str | None, "anomaly": float | None, "pairs": [{"product", "on_date", "baseline_date", "current_mean", "baseline_mean", "change"}], "error": str | None}`, pairs newest first.
  - `ingest(self, session, records, *, mode="api") -> IngestResult`: same rules as `BhoonidhiNdviConnector.ingest` (reject `too_few_clear_pairs` when `anomaly is None`, reject `already_stored` for same kind + district + date) plus reject `fetch_failed: <error>` when `error` is set. Row text: `"zone {zone}: median of {n} matched 8-day pairs ({min:+.3f} to {max:+.3f}) vs a year earlier"`; `source=MODIS_SOURCE`, `source_url=MODIS_SOURCE_URL`.

- [ ] **Step 1: Write the failing tests.** Build a `httpx.MockTransport` handler that answers `/{product}/subset` from a dict keyed by `(product, band, modis_date)` and returns ORNL-shaped JSON (`{"subset": [{"modis_date": "A2026321", "calendar_date": "2026-11-17", "band": ..., "data": [...]}]}`) for the dates inside the requested `startDate`..`endDate`. Tests:
  - `test_fetch_pairs_same_day_of_year_and_takes_median`: 4 composites x 2 products, both years clear, changes set so the median is `-0.02`; assert `anomaly == pytest.approx(-0.02)`, `len(pairs) == 8`, `on_date` is the newest current composite.
  - `test_fetch_across_new_year` (Review Focus 1): `as_of=date(2027, 1, 10)`, composites A2026353, A2026361, A2027001, A2027009 pair with A2025353, A2025361, A2026001, A2026009.
  - `test_unpublished_composite_is_skipped` (Review Focus 2): current year lacks the newest date; it yields no pair, no error.
  - `test_one_zone_failing_does_not_stop_others` (Review Focus 3): handler returns 503 for one zone's latitude; that record has `error` set and `anomaly None`; the other zone has a reading.
  - `test_same_point_fetched_once` (Review Focus 4): two zones at 13.14, 78.13; count requests == 12; both records carry the same anomaly.
  - `test_ingest_stores_once_and_rejects_reasons(session)`: a good record, a repeat of it, a `None` anomaly and an `error` record give `accepted == 1` and reasons `already_stored`, `too_few_clear_pairs`, `fetch_failed: ...`; stored row has kind `ndvi_anomaly_modis`, region = district.

- [ ] **Step 2: Run** them — expect ImportError.

- [ ] **Step 3: Implement.** Per distinct `(lat, lon)` and product: request each band for the current window (`as_of - days` .. `as_of`) and the same window one year earlier, as `startDate=A{YYYY}{DOY:03d}`. Pair composites by `modis_date[-3:]` (day of year) across years. Timeout 120 s; retry twice on timeout or 5xx with a 5 s pause; any remaining failure becomes that point's `error` string. Median via `statistics.median`.

- [ ] **Step 4: Run** `uv run pytest tests/test_modis.py -v` — expect PASS; ruff clean.

- [ ] **Step 5: Commit** `feat(connectors): MODIS greenness connector (display only)`.

### Task 3: Wiring — signal kind, feed status, CLI, endpoint, workflow

**Files:**
- Modify: `src/vervana/intelligence/signals.py`, `src/vervana/supply/feeds.py`, `src/vervana/cli.py`, `src/vervana/web/api.py`, `.github/workflows/daily-ingest.yml`
- Test: `tests/test_modis.py` (append), `tests/test_supply.py`, `tests/test_admin_supply.py`

**Interfaces:**
- Consumes: `ModisNdviConnector` (Task 2).
- Produces: CLI `vervana supply modis-ndvi [--zone <id>] [--days 32]`; `POST /api/v1/admin/supply/modis-ndvi?zone=&days=` returning the same JSON keys as `/admin/supply/ndvi`; feed status entry `name="modis-ndvi"`.

- [ ] **Step 1: Write the failing tests**
  - `test_modis_kind_is_described_but_never_scored`: `"ndvi_anomaly_modis" in SIGNAL_KINDS` and not in any `STEP_SIGNALS` value.
  - In `test_feed_labels_are_short_and_keep_their_meaning`: add `assert by_name["modis-ndvi"] == "configured"`.
  - `test_cli_modis_ndvi_prints_and_stores(tmp_path, monkeypatch)`: monkeypatch `ModisNdviConnector.fetch_raw` to return one good and one missing record; CliRunner exit 0; output contains `"median of 8 pairs"` and `"missing (only 1 clear matched pairs)"`; unknown `--zone nowhere` exits 1.
  - `test_modis_endpoint_ingests(client, monkeypatch)` in `test_admin_supply.py`: patched `fetch_raw`; POST with the `H` key returns 200 and `accepted == 1`; no key returns 401, as the other admin endpoints do.

- [ ] **Step 2: Run** them — expect failures.

- [ ] **Step 3: Implement.**
  - `SIGNAL_KINDS["ndvi_anomaly_modis"] = "vegetation-index anomaly vs year-ago, MODIS (-1..1, not scored)"`.
  - Feed status: title "MODIS crop greenness (NASA, backup)", layer "fallback", configured True, state "configured", emits "ndvi_anomaly_modis (display only, not scored)", hint "run: uv run vervana supply modis-ndvi", docs_url "https://modis.ornl.gov/data/modis_webservice.html". Place it after the AWiFS entry.
  - CLI mirrors `supply_bhoonidhi_ndvi` output lines (per pair: `{product} {on_date} vs {baseline_date} = {change:+.3f}`), all zones by default, prints `error` lines for failed zones.
  - Endpoint mirrors `/admin/supply/ndvi` (`days` Query 32, ge=16, le=64); 502 only if `fetch_raw` itself raises.
  - Workflow: after the `supply:ndvi` call add `call "supply:modis-ndvi" "$BASE/api/v1/admin/supply/modis-ndvi"`.

- [ ] **Step 4: Run** `uv run pytest -q` — expect all pass; ruff clean on touched files.

- [ ] **Step 5: Commit** `feat(supply): run MODIS greenness from the CLI, admin API and daily job`.

### Task 4: Intelligence page — one row per district, AWiFS or MODIS

**Files:**
- Modify: `src/vervana/supply/feeds.py` (`latest_awifs_readings` -> `latest_greenness_readings`), `src/vervana/web/app.py`, `src/vervana/web/templates/intelligence_index.html`
- Test: `tests/test_awifs_readings.py` (rename to `tests/test_greenness_readings.py`)

**Interfaces:**
- Produces: `latest_greenness_readings(session) -> list[dict]` with the existing keys plus `"sensor": "AWiFS" | "MODIS (backup)"`; one entry per district, sorted by district.

- [ ] **Step 1: Write the failing tests** (keep the existing AWiFS cases, updated to the new name):
  - `test_modis_fills_districts_without_awifs`: Kolar has only MODIS `-0.004` → row sensor `"MODIS (backup)"`, verdict `"no clear change"`.
  - `test_awifs_wins_when_recent`: Nashik AWiFS 2026-11-28 and MODIS 2026-12-10 → AWiFS.
  - `test_stale_awifs_gives_way_to_modis`: AWiFS 2026-10-01, MODIS 2026-12-10 (70 days newer) → MODIS.
  - Page test: GET `/intelligence` shows `"MODIS (backup)"` and a Source column.

- [ ] **Step 2: Run** them — expect failures.

- [ ] **Step 3: Implement.** Template: add a "Source" column showing `r.sensor`; intro text becomes "Latest saved reading per district: ISRO AWiFS where available, NASA MODIS (coarser, 500 m) as a backup. ... Display only - not used in any outlook."; the footer lists each distinct `source` once; the empty-state command becomes `vervana supply modis-ndvi`. Keep the narrow-screen stacking already in `app.css` working for the extra column.

- [ ] **Step 4: Run** `uv run pytest -q`; ruff clean; check the page in the browser pane at desktop and phone width.

- [ ] **Step 5: Commit** `feat(web): show MODIS greenness where AWiFS has no recent reading`.

### Task 5: Live run and record

- [ ] **Step 1:** `time uv run vervana supply modis-ndvi` against the local database. Expect a reading or a stated reason for all 15 distinct points; note the runtime (Review Focus 5).
- [ ] **Step 2:** Compare Nashik, Indore, Solapur, Agra, Ludhiana and Kolar with the manual MODIS medians from December 2026 (Terra / Aqua): Nashik -0.040 / -0.059, Indore -0.035 / -0.023, Solapur -0.095 / -0.114, Agra -0.004 / -0.007, Ludhiana -0.057 / -0.050, Kolar -0.006 / -0.001. Those used a crude brightness screen, so the new flags may shift them; a sign flip needs an explanation before merging.
- [ ] **Step 3:** Open the Intelligence page; every district with a reading has one row with its source.
- [ ] **Step 4:** Add the run date, runtime and per-district results to the spec under "Results", and commit.
