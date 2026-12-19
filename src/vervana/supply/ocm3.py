"""EOS-06 OCM-3 NDVI composite raster reader. No network, no database.

Encoding per NRSC's product note (March 2024):
https://bhoonidhi.nrsc.gov.in/bhoonidhi_resources/help/docs/2_UIM2024_OCM3_LAC_NDVI_Composites.pdf
GeoTIFF, WGS-84, 360 m, one all-India tile; NDVI = DN * 0.005; usable DN 0-200;
240 snow, 250 cloud and cloud shadow, 255 background.

A raster that does not look like that is refused, never reinterpreted.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

OCM3_SOURCE = "EOS-06 OCM-3 LAC NDVI 8-day, National Remote Sensing Centre, ISRO (Bhoonidhi)"
OCM3_SOURCE_URL = "https://bhoonidhi.nrsc.gov.in/"

#: Kept apart from `ndvi_anomaly`: the chain averages same-kind values, so sharing
#: the kind would blend two different sensors into one number.
OCM3_SIGNAL_KIND = "ndvi_anomaly_ocm3"

SCALE = 0.005
MAX_USABLE_DN = 200

#: Below this share of usable pixels a box is reported missing, not estimated.
MIN_CLEAR_SHARE = 0.5

#: Half-side of the box in degrees; same as the Sentinel-2 feed so the two compare.
BOX_HALF_DEG = 0.05

_TAG_PIXEL_SCALE = 33550
_TAG_TIEPOINT = 33922


@dataclass(frozen=True)
class NdviRaster:
    pixels: np.ndarray
    west: float
    north: float
    dx: float
    dy: float

    def box_mean(self, lat: float, lon: float) -> tuple[float | None, float]:
        """(mean NDVI, usable share) for the box around a point; mean None if unusable."""
        row0 = round((self.north - (lat + BOX_HALF_DEG)) / self.dy)
        row1 = round((self.north - (lat - BOX_HALF_DEG)) / self.dy)
        col0 = round((lon - BOX_HALF_DEG - self.west) / self.dx)
        col1 = round((lon + BOX_HALF_DEG - self.west) / self.dx)
        expected = (row1 - row0) * (col1 - col0)
        box = self.pixels[max(row0, 0) : max(row1, 0), max(col0, 0) : max(col1, 0)]
        usable = box[box <= MAX_USABLE_DN]
        share = usable.size / expected if expected else 0.0
        if share < MIN_CLEAR_SHARE:
            return None, share
        return float(usable.mean()) * SCALE, share


def load_raster(path: Path) -> NdviRaster:
    with warnings.catch_warnings():
        # The all-India tile is ~95 megapixels, just over Pillow's warning level.
        # Its hard limit (twice that) still applies.
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        with Image.open(path, formats=["TIFF"]) as img:
            if img.mode not in ("L", "P"):
                raise ValueError(f"expected a single-band 8-bit image, got mode {img.mode}")
            scale = img.tag_v2.get(_TAG_PIXEL_SCALE)
            tie = img.tag_v2.get(_TAG_TIEPOINT)
            if not scale or not tie or len(tie) < 6:
                raise ValueError("image has no georeferencing tags")
            pixels = np.asarray(img)
    dx, dy = float(scale[0]), float(scale[1])
    if not (0 < dx < BOX_HALF_DEG and 0 < dy < BOX_HALF_DEG):
        raise ValueError(f"georeferencing is not in degrees (pixel size {dx} x {dy})")
    return NdviRaster(
        pixels=pixels,
        west=float(tie[3]) - float(tie[0]) * dx,
        north=float(tie[4]) + float(tie[1]) * dy,
        dx=dx,
        dy=dy,
    )
