# MODIS crop greenness backup - short design

**Why:** the AWiFS feed came back missing for four of six watch districts in
December 2026 (Ludhiana, Solapur, Agra, Kolar: too few clear matched scenes). The
user wants a second source so every district shows a greenness reading.

**Decided by the user (2026-12-21):** display only. MODIS readings are shown, never
scored: they move no price outlook. Sentinel-2's `ndvi_anomaly` stays the only
scored greenness input.

**Source:** NASA MODIS 8-day surface reflectance, `MOD09A1` (Terra) and `MYD09A1`
(Aqua), 500 m, through the ORNL DAAC MODIS Web Service subset API
(https://modis.ornl.gov/rst/api/v1/). No login. Bands: `sur_refl_b01` (red),
`sur_refl_b02` (near infrared), `sur_refl_state_500m` (cloud and shadow flags).

## Approaches considered
1. **Show only, AWiFS first, MODIS fills gaps** - chosen by the user. Changes no
   forecast; the outlook keeps no greenness input until Sentinel-2's login is fixed.
2. **Feed the outlook** - would fill Sentinel-2's gap, but lets a coarse, untested
   source move forecasts. Not chosen.
3. **MOD13Q1 16-day NDVI (250 m)** - finer and ready-made, but 16-day composites
   give too few matched dates in a month to reach three pairs. Not chosen (my call).

## Behaviour
- `vervana supply modis-ndvi [--zone <id>] [--days 32]`: all zones by default. It
  is a few small requests per zone, so `--all` needs no warning flag.
- Per product and 8-day composite date in the last `--days`, pair it with the same
  composite date a year earlier. Mean NDVI over the same ~10 km box as the other
  feeds (5 km each side), over pixels clear in **both** years: state flags say no
  cloud, no cloud shadow, and reflectances are valid. Under 50% clear = no pair.
- Reading = median change over all pairs from both satellites. Fewer than three
  pairs = missing, recorded as a rejected row like AWiFS (`too_few_clear_pairs`).
- Stored as its own kind, `ndvi_anomaly_modis`, dated at the newest composite used,
  in **no** chain step. Re-running adds no duplicate rows. The note records the pair
  count and range, as AWiFS does.
- Network failures, timeouts and empty answers are reported per zone; one zone
  failing does not stop the others.

## Where it shows
- **Intelligence page, greenness table:** one row per district. AWiFS reading if it
  has one, otherwise MODIS; each row says which ("AWiFS" or "MODIS (backup)"). If
  the AWiFS reading is more than 30 days older than the MODIS one, MODIS is shown
  (my call: a stale reading should not hide a fresh one). Same "under 0.03 = no clear
  change" wording for both.
- **Feeds table:** a new entry, always configured (no login), "display only, not
  scored".
- **Live site:** an admin endpoint `POST /api/v1/admin/supply/modis-ndvi`, called by
  the daily-ingest workflow after the NDVI call.

## Non-goals
- No scoring, no change to the chain.
- No VIIRS yet. Terra and Aqua are near end of life; moving to VIIRS (`VNP09A1`)
  is a later change if MODIS data stops.

## Left to the builder
- Exact state-flag bits used, retry and timeout values, fixture shape for offline
  tests (tests never call the network).
