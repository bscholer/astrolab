"""The mosaic blend (nodes/basic/_mosaic.py) on synthetic panels: one sky,
cut into two overlapping nights at different scale and offset, as per-night
stacks come out of Siril (each scaled into [0, 1] by its own brightest pixel).

What it must do: put each night where Siril's sequence file says, match the
levels so there is no step at a panel edge, and keep every star its true
brightness, also inside the feathered border (Siril's -feather scaled star
cores there 2-5x on M 31)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits

from nodes.basic import _mosaic as mosaic

H, W = 96, 160
STARS = [(30, 20), (60, 58), (40, 66), (70, 75), (20, 100), (50, 140), (80, 120), (15, 60)]


def _sky(seed: int = 0) -> np.ndarray:
    """Gradient, a soft nebula, stars; three channels."""
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    sky = 0.02 + 0.00005 * x + 0.02 * np.exp(-((x - 80) ** 2 + (y - 50) ** 2) / 800)
    for sy, sx in STARS:
        sky += 0.3 * np.exp(-((x - sx) ** 2 + (y - sy) ** 2) / 4.0)
    rng = np.random.default_rng(seed)
    return np.stack([sky * f for f in (1.0, 0.9, 0.8)]) + rng.normal(0, 0.0005, (3, H, W)).astype(np.float32)


def _write_nights(work: Path, sky: np.ndarray, cuts, transforms) -> None:
    """Each night: sky[:, :, a:b] * scale + offset, written bottom row first as
    FITS stores it, with Siril's top-down shifts in r_night_.seq."""
    lines = ["#Siril sequence file", f"S 'r_night_' 1 {len(cuts)} {len(cuts)} 5 0 1 1 0 0", "L 3"]
    for i, ((a, b), (scale, offset)) in enumerate(zip(cuts, transforms, strict=True)):
        d = (sky[:, :, a:b] * scale + offset).astype(np.float32)
        fits.PrimaryHDU(d).writeto(work / f"r_night_{i + 1:05d}.fit")
        lines.append(f"I {i + 1} 1 {b - a},{H}")
    for a, _ in cuts:
        lines.append(f"R1 2.0 2.0 0.9 0 0.01 100 H 1 0 {a} 0 1 0 0 0 1")
    (work / "r_night_.seq").write_text("\n".join(lines) + "\n")


def test_layout_reads_shifts_and_counts_rows_from_the_bottom(tmp_path) -> None:
    d = np.ones((3, 40, 50), np.float32)
    fits.PrimaryHDU(d).writeto(tmp_path / "r_night_00001.fit")
    fits.PrimaryHDU(np.ones((3, 30, 50), np.float32)).writeto(tmp_path / "r_night_00002.fit")
    (tmp_path / "r_night_.seq").write_text(
        "R1 1 1 1 0 0 1 H 1 0 5 0 1 -2 0 0 1\nR1 1 1 1 0 0 1 H 1 0 0 0 1 20 0 0 1\n"
    )
    lay = mosaic.layout(tmp_path)
    assert (lay.height, lay.width) == (52, 55)
    first, second = lay.nights
    assert (first.x0, second.x0) == (5, 0)
    # Night 1 starts at the top (shift -2 is the smallest), so in bottom-up
    # rows it ends at the top edge; night 2 sits 22 rows lower.
    assert first.y0 + first.h == 52
    assert second.y0 + second.h == 52 - 22


def test_rotation_left_in_the_registration_means_no_layout(tmp_path) -> None:
    for i in (1, 2):
        fits.PrimaryHDU(np.ones((3, 10, 10), np.float32)).writeto(tmp_path / f"r_night_0000{i}.fit")
    (tmp_path / "r_night_.seq").write_text(
        "R1 1 1 1 0 0 1 H 1 0 0 0 1 0 0 0 1\nR1 1 1 1 0 0 1 H 0.99 0.1 3 -0.1 0.99 2 0 0 1\n"
    )
    assert mosaic.layout(tmp_path) is None


@pytest.fixture
def blended(tmp_path):
    sky = _sky()
    # Night 2 is half as bright with a raised background: another night's
    # normalization and sky glow.
    _write_nights(tmp_path, sky, [(0, 90), (50, 160)], [(1.0, 0.0), (0.5, 0.03)])
    lay = mosaic.layout(tmp_path)
    out = tmp_path / "out.fit"
    mosaic.blend(lay, out, feather=24)
    return sky, fits.getdata(out).astype(np.float32)


def test_levels_match_with_no_step_at_the_panel_edges(blended) -> None:
    sky, out = blended
    assert out.shape == sky.shape
    lum, true = out.mean(0), sky.mean(0)
    star_free = np.ones(true.shape, bool)
    for sy, sx in STARS:
        star_free[max(0, sy - 6) : sy + 7, max(0, sx - 6) : sx + 7] = False
    # One straight line maps the true sky onto the result everywhere.
    a, b = np.polyfit(true[star_free], lum[star_free], 1)
    resid = (lum - (a * true + b))[star_free]
    assert np.abs(resid).max() < 0.02 * (lum[star_free].max() - lum[star_free].min()) + 0.004
    # Either side of each panel edge (x=50 and x=90) the background agrees.
    for edge in (50, 90):
        left = np.median(lum[10:-10, edge - 4 : edge - 1] - (a * true + b)[10:-10, edge - 4 : edge - 1])
        right = np.median(lum[10:-10, edge + 1 : edge + 4] - (a * true + b)[10:-10, edge + 1 : edge + 4])
        assert abs(left - right) < 0.002


def test_stars_keep_their_brightness_inside_the_feather(blended) -> None:
    sky, out = blended
    lum, true = out.mean(0), sky.mean(0)

    def flux(img, y, x):
        box = img[y - 4 : y + 5, x - 4 : x + 5]
        ring = np.concatenate([img[y - 6, x - 6 : x + 7], img[y + 6, x - 6 : x + 7]])
        return float((box - np.median(ring)).sum())

    ratios = [flux(lum, y, x) / flux(true, y, x) for y, x in STARS]
    # Stars in one panel only, in the overlap, and in a feathered border
    # (x=58, 66, 75 sit inside both nights' ramps) all agree.
    assert max(ratios) / min(ratios) < 1.06


def test_no_data_stays_zero_and_the_result_is_in_range(tmp_path) -> None:
    sky = _sky()
    sky[:, :, :] = np.maximum(sky, 0.001)
    _write_nights(tmp_path, sky, [(0, 70), (60, 120)], [(1.0, 0.0), (1.0, 0.0)])
    lay = mosaic.layout(tmp_path)
    mosaic.blend(lay, tmp_path / "o.fit", feather=16)
    out = fits.getdata(tmp_path / "o.fit")
    assert out.shape == (3, H, 120)
    assert out.max() == pytest.approx(1.0) and out.min() >= 0
    assert mosaic.share(lay) == pytest.approx(60 / 120, abs=0.07)
