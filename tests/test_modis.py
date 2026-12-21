"""MODIS crop greenness backup (offline: no network)."""

from __future__ import annotations

import numpy as np
import pytest

from vervana.supply.modis import Composite, clear, pair_ndvi


def _c(red, nir, state):
    return Composite(np.array(red), np.array(nir), np.array(state))


def test_clear_uses_state_flags_and_valid_range():
    # 0 clear; 1 cloudy; 4 shadow; 1<<10 internal cloud; 1<<8 cirrus; 80 clear (land/aerosol bits)
    c = _c([500] * 7, [3000] * 7, [0, 1, 4, 1 << 10, 1 << 8, 80, 0])
    c.red[6] = -28672  # fill value
    assert clear(c).tolist() == [True, False, False, False, False, True, False]


def test_pair_uses_pixels_clear_in_both_years():
    now = _c([500] * 4, [3000] * 4, [0, 0, 0, 1])
    then = _c([500] * 4, [2000] * 4, [0, 0, 1, 0])
    n, t = pair_ndvi(now, then)
    assert n == pytest.approx(2500 / 3500)
    assert t == pytest.approx(1500 / 2500)


def test_pair_missing_under_half_clear():
    now = _c([500] * 4, [3000] * 4, [0, 1, 1, 0])
    then = _c([500] * 4, [3000] * 4, [0, 0, 0, 1])
    assert pair_ndvi(now, then) is None  # 1 of 4 clear in both
