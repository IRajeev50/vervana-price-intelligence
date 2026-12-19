# Bhoonidhi crop greenness (ResourceSat AWiFS) - short design

**Why:** an Indian, independent second reading of crop greenness in the watch
districts, to check Sentinel-2 against before either is trusted as an early
warning ahead of mandi prices.

**Source:** `ResourceSat-2_AWIFS_BOA` and `ResourceSat-2A_AWIFS_BOA` (surface
reflectance, 56 m) through the official API, with the user's own registered login.
API: https://bhoonidhi.nrsc.gov.in/bhoonidhi-api/

## Approaches considered
1. **EOS-06 8-day NDVI** - first choice, built, then dropped on 2026-12-19:
   `EOS-06_OCM-LAC_NDVI_8day_360m` is in NRSC's documentation but not in the live
   catalogue, and every EOS-06 NDVI item found for 2026 was offline.
2. **Soil moisture (EOS-04)** - current and downloadable, but measures dryness, not
   greenness. Not chosen.
3. **AWiFS reflectance** - chosen by the user. Current, with year-ago scenes. Costs
   larger downloads and our own NDVI and cloud screening.

## Behaviour
- `vervana supply bhoonidhi-ndvi --zone <id> | --all [--days 45]`: the median
  year-on-year change over up to five pairs of scenes, from the same satellite and
  track, dated within 16 days of a year apart. Both years are averaged over the same
  clear pixels. Fewer than three pairs = missing. At most eight pairs are tried. `--all` is explicit because it is many GB.
- Mean NDVI over the same ~10 km box as Sentinel-2. Under 50% usable pixels = missing.
- Stored as its own kind, `ndvi_anomaly_awifs`, in **no** chain step: the chain
  averages same-kind values, so sharing `ndvi_anomaly` would blend two sensors.
- Re-running a date adds no duplicate rows.
- Scenes go to a temporary folder, one at a time, and are deleted. The licence allows
  derived products and bars internet hosting of the originals.

## Why a median of pairs
The first version compared one scene with one scene and read +0.003 over Nashik, where
MODIS showed about -0.04 to -0.06. On 2026-12-19 five matched pairs ranged from -0.007
to -0.119, median -0.042. A single pair is mostly noise (residual haze and viewing
angle; which dominates was not established). Matching tracks alone did not fix it.
Limits: a median of five is still rough, so small changes mean little, and haze on the
northern plains can leave too few pairs (Agra: one).
Indore, not used in the design, read -0.007 (four pairs) against MODIS -0.023 and
-0.035: same direction, about 0.02-0.03 too small. Treat changes under ~0.03 as "no
clear change" until more districts are compared.

Also seen live: some scenes, including every 2025 ResourceSat-2 one tried, are listed as
available but answer 404 on download; they are skipped and counted.

## Product facts (one real scene, 2026-11-28)
333 MB zip: BAND_META.txt and 16-bit GeoTIFFs BAND2-BAND5; DN x 0.0001; 0 = no data;
Lambert conformal conic, WGS-84, parameters differ per scene. No cloud layer.

## Our judgement calls
Cloud/haze = green reflectance >= 0.12; water/shadow = near infrared < 0.10. Set from
that one scene. Bright dry soil may be wrongly rejected (reported missing).
A 365-day offset is used for "a year ago".

## Non-goals
No hosted endpoint or daily schedule (large files; free host), no imagery in the UI.
