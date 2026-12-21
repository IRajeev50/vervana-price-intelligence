"""NASA MODIS 8-day surface reflectance: year-on-year greenness. No network, no database.

MOD09A1 (Terra) and MYD09A1 (Aqua) give 500 m red (band 1) and near-infrared (band 2)
reflectance plus a per-pixel state bit field, as served by the ORNL DAAC subset API.
Unlike AWiFS the product carries its own cloud flags, so cloud is screened with
those, not by brightness.

Display only: the kind below is in no chain step, so it never moves an outlook.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

MODIS_SIGNAL_KIND = "ndvi_anomaly_modis"
MODIS_PRODUCTS = ("MOD09A1", "MYD09A1")
MODIS_SOURCE = (
    "NASA MODIS Terra/Aqua 8-day surface reflectance (MOD09A1/MYD09A1) via ORNL DAAC; "
    "NDVI computed by Vervana"
)
MODIS_SOURCE_URL = "https://modis.ornl.gov/"

#: A pair needs at least this share of the box clear in both years.
MIN_CLEAR_SHARE = 0.5
#: Fewer matched pairs than this and the district is reported as missing.
MIN_PAIRS = 3

#: Valid surface reflectance (scaled by 10000); -28672 is the fill value.
MAX_REFLECTANCE = 16000

# sur_refl_state_500m bits (MOD09 user guide): 0-1 cloud state (00 = clear),
# 2 cloud shadow, 8-9 cirrus (00 = none), 10 internal cloud algorithm flag.
# Land/water bits (3-5) are not used: like AWiFS, every surface in the box counts.
_CLOUDY = 0b11 | (1 << 2) | (0b11 << 8) | (1 << 10)


@dataclass(frozen=True)
class Composite:
    """One 8-day composite over the zone box, flattened to 1-D pixel arrays."""

    red: np.ndarray
    nir: np.ndarray
    state: np.ndarray


def clear(c: Composite) -> np.ndarray:
    """Pixels with no cloud, shadow or cirrus flag and valid reflectance."""
    flags_ok = (c.state.astype(np.int64) & _CLOUDY) == 0
    red_ok = (c.red > 0) & (c.red <= MAX_REFLECTANCE)
    nir_ok = (c.nir > 0) & (c.nir <= MAX_REFLECTANCE)
    return flags_ok & red_ok & nir_ok


def _ndvi(c: Composite, mask: np.ndarray) -> float:
    red = c.red[mask].astype(float)
    nir = c.nir[mask].astype(float)
    return float(np.mean((nir - red) / (nir + red)))


def pair_ndvi(now: Composite, then: Composite) -> tuple[float, float] | None:
    """Mean NDVI now and a year earlier, over pixels clear in both; None if too cloudy."""
    shapes = {a.shape for c in (now, then) for a in (c.red, c.nir, c.state)}
    if len(shapes) != 1 or now.state.size == 0:
        return None
    both = clear(now) & clear(then)
    if both.mean() < MIN_CLEAR_SHARE:
        return None
    return _ndvi(now, both), _ndvi(then, both)
