"""Application configuration, loaded from the environment.

Secrets never have real defaults and never live in the repo (Part 7). Anything
secret is Optional and defaults to None, so the app imports and runs in
development and tests without credentials — the code that *needs* a secret is
responsible for failing loudly when it is missing, not the config layer.
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict

# The whole system operates in Asia/Kolkata (Part 7). This is a hard constant,
# not a tunable, so it lives here as the single source of truth.
PROJECT_TIMEZONE = "Asia/Kolkata"


class Settings(BaseSettings):
    """Environment-driven settings.

    Loaded from process environment and, in development, from a local `.env`
    (which is git-ignored). See `.env.example` for the full key list.
    """

    model_config = SettingsConfigDict(
        env_prefix="VERVANA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Non-secret operational config (safe defaults) ---
    environment: str = "development"
    log_level: str = "INFO"

    # Timezone is fixed by policy; exposed as a field only so it is visible in
    # config dumps, never to be changed away from Asia/Kolkata.
    timezone: str = PROJECT_TIMEZONE

    # Comma-separated connector names to disable, e.g. "youtube,enam". A disabled
    # connector's run is a logged no-op — nothing else breaks (Part 4).
    disabled_connectors: str = ""

    # Public API (M8): comma-separated valid API keys, and a per-key rate limit.
    # A local default key keeps dev usable; production sets real keys via env.
    public_api_keys: str = "demo-key"
    public_api_rate_per_min: int = 60

    # --- Optional site access gate (deploy-only) ---
    # When BOTH are set, every HTML page requires HTTP basic auth. The JSON API
    # (/api/*) stays API-key gated and is not covered by this gate. Leave unset
    # in local dev so the dashboard stays frictionless.
    site_user: str | None = None
    site_password: str | None = None

    # Write-surface auth for the manual price panel (/panel). When BOTH are set,
    # adding quick-commerce prices requires HTTP basic auth even if the rest of the
    # site is public - so a public read-only deployment can still restrict who
    # writes retail observations. If unset, the panel falls back to the site
    # credentials above; if neither is set, the panel is open (local dev).
    panel_user: str | None = None
    panel_password: str | None = None

    # --- Agmarknet mandi prices, via the data.gov.in OGD API ---
    # Agmarknet 2.0's own report endpoints went behind a captcha on 2026-10-09, so
    # the connector reads Agmarknet's data from data.gov.in, which needs a free API
    # key. Without one the connector fails loudly rather than ingesting nothing.
    # Each ingest run walks back `agmarknet_lookback_days` days (newest first) so a
    # fresh deploy backfills a week, and transient failures are retried with bounded
    # exponential backoff. Raise the timeout locally (in .env) only if captures keep
    # timing out.
    data_gov_in_api_key: str = ""
    agmarknet_timeout_seconds: float = 120.0
    agmarknet_max_retries: int = 4
    agmarknet_backoff_base_seconds: float = 2.0
    agmarknet_lookback_days: int = 7

    # --- Sourcing / logistics (landed-cost optimiser) ---
    # RISK[R15-FREIGHT-ASSUMPTION]: road-freight rate used to estimate delivered
    # cost = wholesale + distance x rate. A single flat rupees-per-tonne-per-km is
    # a coarse ASSUMPTION (real freight varies by lane, load, fuel, season) and the
    # distance itself is a state-centroid approximation - so landed cost is shown
    # as an ESTIMATE with the rate visible, never a quoted freight price. Tune here.
    # Evidence: docs/RISK_REGISTER.md#r15-freight-assumption ; Verdict: PENDING
    freight_rate_per_tonne_km: float = 4.0

    # --- Datastore ---
    # Defaults to a local SQLite file so nothing is required to import/run in dev
    # and tests. Production can set Turso URL + token; local development stays SQLite.
    database_url: str = "sqlite:///vervana.dev.sqlite3"
    turso_database_url: str | None = None
    turso_auth_token: str | None = None

    # --- Supply-side feeds (M11; safe defaults, secrets stay None) ---
    # Copernicus Data Space (Sentinel-2 NDVI fallback path): free OAuth client.
    cds_client_id: str | None = None
    cds_client_secret: str | None = None
    cds_token_url: str = (
        "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
    )
    cds_statistics_url: str = "https://sh.dataspace.copernicus.eu/api/v1/statistics"
    # Bhoonidhi (ISRO/NRSC) AWiFS crop greenness: the user's own registered login.
    bhoonidhi_user_id: str | None = None
    bhoonidhi_password: str | None = None
    bhoonidhi_api_url: str = "https://bhoonidhi-api.nrsc.gov.in"
    # IMD district rainfall: optional machine-readable CSV endpoint. The public
    # bulletin is a PDF; without this, use `vervana supply rainfall-import`.
    imd_district_rainfall_url: str | None = None
    # IMD Hydromet Division all-India districtwise rainfall PDF (daily + seasonal
    # cumulative, every district in one file). `vervana supply rainfall-fetch`
    # downloads and parses it for the watch-zone districts - a repeatable, sourced
    # refresh with no manual CSV. Override only if IMD moves the file.
    imd_all_india_rainfall_url: str = (
        "https://mausam.imd.gov.in/Rainfall/DISTRICT_RAINFALL_DISTRIBUTION_COUNTRY_INDIA_cd.pdf"
    )
    # Google Agricultural Understanding (ALU/AMED)-partner access pending.
    # Endpoint URLs are not public; set them from the partner documentation when
    # access is granted. Empty => the scaffold reports "access pending" and
    # fetches nothing.
    google_agri_api_key: str | None = None
    google_alu_api_url: str | None = None
    google_amed_api_url: str | None = None

    # --- Flood Hub (Google Research) riverine flood overlay (M15, SCAFFOLD) ---
    # A tail-event RISK OVERLAY, never a band feature and never rainfall: Flood Hub
    # forecasts riverine flooding only. Free REST API but API-key + activation gated
    # (waitlist). Without the key, `vervana supply floodhub-fetch` reports "access
    # pending (waitlist)" and fetches nothing. Gauges are discovered by AREA
    # (SearchGaugesByArea) on first access - no gauge IDs are hardcoded.
    floodhub_api_key: str | None = None
    floodhub_api_url: str = "https://floodforecasting.googleapis.com/v1"

    # --- WeatherNext 3 (Google DeepMind) forward weather forecast (M13) ---
    # SCAFFOLD until the allowlist approves access. The feed emits weather_forecast
    # rows (precip p10/p50/p90, tmax/tmin per zone per valid date), NOT prices and
    # NOT chain signals. Served from BigQuery: set the project + the precomputed-
    # percentiles table, and a service-account JSON path (or rely on ADC via
    # GOOGLE_APPLICATION_CREDENTIALS). With any of these unset the feed reports
    # "access pending (allowlist)" and fetches nothing - it never fabricates a row.
    # Historical forecast backfill is CC BY 4.0; real-time forecasts are under
    # Google's experimental terms (commercial use gated on sign-off - see M13 plan).
    weathernext_gcp_project: str | None = None
    weathernext_bq_dataset: str | None = None
    weathernext_bq_table: str | None = None
    weathernext_credentials_path: str | None = None

    # --- WeatherUnion (Zomato) hyperlocal weather (M11 context layer) ---
    # Real-time temperature/humidity/wind/rain (and PM2.5/PM10) from Zomato's
    # crowd-sourced station network, keyed by lat/long. A WEATHER signal, NOT a
    # price: it never touches price_observation. The endpoint needs a free API key
    # (header X-Zomato-Api-Key) you register for on the WeatherUnion dashboard;
    # without it `vervana weather capture` reports "not configured" and stores
    # nothing - it never invents a reading. Override the URL only if Zomato moves it.
    weather_union_api_key: str | None = None
    weather_union_url: str = (
        "https://www.weatherunion.com/gw/weather/external/v0/get_weather_data"
    )
    weather_union_timeout_seconds: float = 30.0

    # --- Secrets (no real defaults; must come from env when the feature needs them) ---


def get_settings() -> Settings:
    """Return a freshly-loaded Settings instance.

    Deliberately not cached: tests and CLI want to construct Settings against a
    controlled environment. Callers that want a process-wide singleton can hold
    onto the returned value themselves.
    """
    return Settings()
