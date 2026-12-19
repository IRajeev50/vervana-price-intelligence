# Bhoonidhi crop greenness (EOS-06 OCM-3 NDVI) - short design

**Why:** an Indian, independent second reading of crop greenness in the watch
districts, to check Sentinel-2 against before either is trusted as an early
warning ahead of mandi prices.

**Source:** collection `EOS-06_OCM-LAC_NDVI_8day_360m` through the official
Bhoonidhi API. Needs the user's own registered login, with API access enabled by NRSC.
- API: https://bhoonidhi.nrsc.gov.in/bhoonidhi-api/
- Product: https://bhoonidhi.nrsc.gov.in/bhoonidhi_resources/help/docs/2_UIM2024_OCM3_LAC_NDVI_Composites.pdf
  (GeoTIFF, WGS-84, one all-India tile, since Jun 2023; NDVI = DN x 0.005;
  usable DN 0-200; 240 snow, 250 cloud, 255 background)

## Approaches considered
1. **Soil moisture (EOS-04)** - new information, but a new signal. Not chosen.
2. **Crop greenness (EOS-06)** - chosen by the user. Overlaps Sentinel-2, so it
   is a cross-check, not new evidence.

## Behaviour
- `vervana supply bhoonidhi-ndvi [--zone] [--days]`: latest composite, and the one
  nearest the same date a year earlier (within 8 days). Two national files serve
  every zone.
- Mean over the same ~10 km box as Sentinel-2. Under 50% usable pixels = missing.
- Stored as its own kind, `ndvi_anomaly_ocm3`. It is **not** in any chain step: the
  chain averages same-kind values, so sharing `ndvi_anomaly` would silently blend
  two sensors. Promotion needs a comparison against Sentinel-2 first.
- Re-running a composite adds no duplicate rows.
- Images go to a temporary folder and are deleted. The licence allows derived
  products and bars internet hosting of the originals.

## Non-goals
No hosted endpoint or daily schedule (large files; free host), no imagery in the UI.

## Unverified until a login exists
Live item date fields, download packaging (bare TIFF and zip both handled) and
file size. Anything unexpected raises an error rather than guessing.
