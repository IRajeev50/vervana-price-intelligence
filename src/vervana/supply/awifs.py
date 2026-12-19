"""ResourceSat-2/2A AWiFS surface-reflectance reader. No network, no database.

Layout as found in a real Bhoonidhi product on 2026-12-19: a zip holding
BAND_META.txt and one 16-bit GeoTIFF per band (2 green, 3 red, 4 near infrared),
56 m, Lambert conformal conic on WGS-84, reflectance = DN * 0.0001, 0 = no data.

The product carries NO cloud layer, so cloud is screened here by brightness. The
limits are ours, not NRSC's, set from one scene; they err towards "missing".
A product that does not look like the above is refused, never reinterpreted.
"""

from __future__ import annotations

import math
import re
import warnings
import zipfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from vervana.supply.zones import SupplyZone

AWIFS_SOURCE = (
    "ResourceSat-2/2A AWiFS surface reflectance, "
    "National Remote Sensing Centre, ISRO (Bhoonidhi); NDVI computed by Vervana"
)
AWIFS_SOURCE_URL = "https://bhoonidhi.nrsc.gov.in/"

#: Kept apart from `ndvi_anomaly`: the chain averages same-kind values, so sharing
#: the kind would blend two different sensors into one number.
AWIFS_SIGNAL_KIND = "ndvi_anomaly_awifs"

#: Changes smaller than this are within the feed's error against MODIS (2026-12-19).
MIN_CLEAR_CHANGE = 0.03

GREEN, RED, NIR = 2, 3, 4
SCALE = 0.0001

#: Cloud and haze are bright in green; clear farmland in the sample scene was not.
MAX_CLEAR_GREEN = 0.12
#: Water and deep shadow are dark in near infrared.
MIN_LAND_NIR = 0.10

#: Below this share of usable pixels a box is reported missing, not estimated.
MIN_CLEAR_SHARE = 0.5

#: Half-side of the box in degrees; same as the Sentinel-2 feed so the two compare.
BOX_HALF_DEG = 0.05

_WGS84_A = 6378137.0
_WGS84_F = 1 / 298.257223563


@dataclass(frozen=True)
class Lcc:
    """Lambert conformal conic, two standard parallels, WGS-84 (Snyder 1987, ch. 15)."""

    lat0: float
    lon0: float
    sp1: float
    sp2: float
    false_easting: float = 0.0
    false_northing: float = 0.0

    def forward(self, lat: float, lon: float) -> tuple[float, float]:
        e = math.sqrt(2 * _WGS84_F - _WGS84_F**2)

        def m(phi: float) -> float:
            return math.cos(phi) / math.sqrt(1 - (e * math.sin(phi)) ** 2)

        def t(phi: float) -> float:
            s = e * math.sin(phi)
            return math.tan(math.pi / 4 - phi / 2) / ((1 - s) / (1 + s)) ** (e / 2)

        p1, p2 = math.radians(self.sp1), math.radians(self.sp2)
        n = (math.log(m(p1)) - math.log(m(p2))) / (math.log(t(p1)) - math.log(t(p2)))
        af = _WGS84_A * m(p1) / (n * t(p1) ** n)
        rho = af * t(math.radians(lat)) ** n
        rho0 = af * t(math.radians(self.lat0)) ** n
        theta = n * math.radians(lon - self.lon0)
        return (
            self.false_easting + rho * math.sin(theta),
            self.false_northing + rho0 - rho * math.cos(theta),
        )


@dataclass(frozen=True)
class _Grid:
    lcc: Lcc
    west: float
    north: float
    dx: float
    dy: float

    def window(self, lat: float, lon: float) -> tuple[int, int, int, int]:
        """Pixel box (left, top, right, bottom) around a point."""
        h = BOX_HALF_DEG
        corners = [self.lcc.forward(lat + a, lon + b) for a in (-h, h) for b in (-h, h)]
        xs, ys = zip(*corners, strict=True)
        return (
            round((min(xs) - self.west) / self.dx),
            round((self.north - max(ys)) / self.dy),
            round((max(xs) - self.west) / self.dx),
            round((self.north - min(ys)) / self.dy),
        )


def _grid(img: Image.Image) -> _Grid:
    tags = img.tag_v2
    scale, tie = tags.get(33550), tags.get(33922)
    raw, doubles = tags.get(34735), tags.get(34736)
    if not (scale and tie and raw and doubles):
        raise ValueError("AWiFS band has no georeferencing tags")
    keys = {raw[i]: (raw[i + 1], raw[i + 3]) for i in range(4, len(raw), 4)}
    # 1024=1 projected, 2048=4326 WGS-84, 3075=8 Lambert conformal conic (2 parallels)
    if any(keys.get(k) != (0, v) for k, v in ((1024, 1), (2048, 4326), (3075, 8))):
        raise ValueError("AWiFS band is not in the expected Lambert/WGS-84 projection")
    try:
        lat0, lon0, sp1, sp2, fe, fn = (
            float(doubles[keys[k][1]]) for k in (3085, 3084, 3078, 3079, 3086, 3087)
        )
    except (KeyError, IndexError):
        raise ValueError("AWiFS band projection is incomplete") from None
    dx, dy = float(scale[0]), float(scale[1])
    return _Grid(
        lcc=Lcc(lat0, lon0, sp1, sp2, fe, fn),
        west=float(tie[3]) - float(tie[0]) * dx,
        north=float(tie[4]) + float(tie[1]) * dy,
        dx=dx,
        dy=dy,
    )


@dataclass(frozen=True)
class Box:
    """Band values around one zone centre."""

    green: np.ndarray
    red: np.ndarray
    nir: np.ndarray


def pair_ndvi(now: Box, then: Box) -> tuple[float, float] | None:
    """Mean NDVI of two scenes over the pixels usable in BOTH; None if too few.

    Screening each scene separately would average different ground in each year.
    """
    rows = min(now.green.shape[0], then.green.shape[0])  # rounding: boxes can differ by 1
    cols = min(now.green.shape[1], then.green.shape[1])
    cut = [
        [band[:rows, :cols].astype(float) * SCALE for band in (b.green, b.red, b.nir)]
        for b in (now, then)
    ]
    usable = np.ones((rows, cols), dtype=bool)
    for green, red, nir in cut:
        usable &= (green > 0) & (red > 0) & (green < MAX_CLEAR_GREEN) & (nir >= MIN_LAND_NIR)
    if not usable.size or usable.mean() < MIN_CLEAR_SHARE:
        return None
    current, baseline = (
        float(((nir[usable] - red[usable]) / (nir[usable] + red[usable])).mean())
        for _, red, nir in cut
    )
    return current, baseline


def read_boxes(path: Path, zones: list[SupplyZone]) -> dict[str, Box]:
    """Band values around every zone; pixels off the image are 0 (no data)."""
    if not zipfile.is_zipfile(path):
        raise ValueError("Bhoonidhi product is not a zip archive")
    boxes: dict[int, list[np.ndarray]] = {}
    first: _Grid | None = None
    with zipfile.ZipFile(path) as zf:

        def member(filename: str) -> str:
            hits = [n for n in zf.namelist() if n.rsplit("/", 1)[-1].lower() == filename.lower()]
            if len(hits) != 1:
                raise ValueError(f"expected one {filename} in the product, found {len(hits)}")
            return hits[0]

        meta = zf.read(member("BAND_META.txt")).decode("latin-1")
        found = re.search(r"^ScaleFactor\s*=\s*([\d.]+)", meta, re.MULTILINE)
        if not found or float(found.group(1)) != SCALE:
            raise ValueError(f"unexpected ScaleFactor: {found.group(1) if found else 'absent'}")

        for band in (GREEN, RED, NIR):
            with warnings.catch_warnings(), zf.open(member(f"BAND{band}.tif")) as fh:
                # Scenes are ~70 megapixels; Pillow's hard size limit still applies.
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                with Image.open(fh, formats=["TIFF"]) as img:
                    if not img.mode.startswith("I;16"):
                        raise ValueError(f"BAND{band} is not 16-bit (mode {img.mode})")
                    grid = _grid(img)
                    first = first or grid
                    if grid != first:
                        raise ValueError(f"BAND{band} is not aligned with the other bands")
                    # crop() fills anything off the image with 0, i.e. no data
                    boxes[band] = [np.asarray(img.crop(grid.window(z.lat, z.lon))) for z in zones]
    return {
        z.zone: Box(g, r, n)
        for z, g, r, n in zip(zones, boxes[GREEN], boxes[RED], boxes[NIR], strict=True)
    }
