"""The mosaic blend on panels as the DWARF's per-night stacks come out:
vignetting and a sky gradient of their own (no flats), each scaled into
[0, 1] by its own brightest pixel, some nights far noisier than others.

On IC 1805 (Heart and Soul, four panels, 16 nights) the old blend left the
background 20% apart across the mosaic, star brightness up to 2x apart
between nights, and a hard line next to the one-night panel. Each test
here pins one of those down on a synthetic sky."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits

from nodes.basic import _mosaic as mosaic

PH, PW, OV = 320, 400, 100
H, W = PH, 2 * PW - OV


def _sky(seed: int = 3) -> tuple[np.ndarray, list[tuple[float, float, float]]]:
    """Flat sky, a faint nebula, and stars (y, x, flux) on three channels."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    neb = 0.004 * np.exp(-((x - 380) ** 2 / 9000 + (y - 150) ** 2 / 3000))
    sky = np.stack([0.02 + neb * f for f in (1.0, 0.4, 0.3)]).astype(np.float32)
    stars = []
    for _ in range(700):
        sy, sx = rng.uniform(15, H - 15), rng.uniform(15, W - 15)
        fl = float(rng.uniform(0.02, 0.3))
        g = fl * np.exp(-((x - sx) ** 2 + (y - sy) ** 2) / 3.0)
        sky += g[None] * np.array([1.0, 0.95, 0.9], np.float32)[:, None, None]
        stars.append((sy, sx, fl))
    return sky, stars


def _write(work: Path, sky: np.ndarray, panels: list[dict], seed: int = 0) -> None:
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:PH, 0:PW].astype(np.float32)
    vig = 1 - 0.3 * (((yy - PH / 2) / (PH / 2)) ** 2 * 0.6 + ((xx - PW / 2) / (PW / 2)) ** 2)
    lines = []
    for i, p in enumerate(panels):
        x0 = p["x0"]
        d = sky[:, :, x0 : x0 + PW].copy()
        gy, gx = p.get("grad", (0.0, 0.0))
        d = (d + gy * (yy / PH - 0.5) + gx * (xx / PW - 0.5)) * vig
        d += rng.normal(0, p["noise"], d.shape).astype(np.float32)
        d = np.minimum(d, 0.25) * p.get("scale", 1.0) + p.get("offset", 0.0)
        d /= d.max() * p.get("peak", 1.0)  # Siril -output_norm: its brightest pixel
        fits.PrimaryHDU(d.astype(np.float32)).writeto(work / f"r_night_{i + 1:05d}.fit")
        lines.append(f"R1 2 2 0.9 0 0.01 100 H 1 0 {x0} 0 1 0 0 0 1")
    (work / "r_night_.seq").write_text("\n".join(lines) + "\n")


def _blend(work: Path, feather: int = 60, **kw) -> np.ndarray:
    out = work / "out.fit"
    mosaic.blend(mosaic.layout(work), out, feather, **kw)
    return fits.getdata(out).astype(np.float32)


def _flux(img: np.ndarray, y: float, x: float) -> float:
    yi, xi = int(round(y)), int(round(x))
    box = img[yi - 4 : yi + 5, xi - 4 : xi + 5]
    ring = np.concatenate([img[yi - 8, xi - 8 : xi + 9], img[yi + 8, xi - 8 : xi + 9],
                           img[yi - 8 : yi + 9, xi - 8], img[yi - 8 : yi + 9, xi + 8]])
    return float((box - np.median(ring)).sum())


def _sky_level(img: np.ndarray, ys: slice, xs: slice) -> float:
    return float(np.median(img[ys, xs]))


@pytest.fixture
def two_panels(tmp_path):
    sky, stars = _sky()
    _write(tmp_path, sky, [
        dict(x0=0, noise=0.0004, grad=(0.004, -0.003)),
        dict(x0=PW - OV, noise=0.0005, grad=(-0.003, 0.005), scale=0.6, offset=0.02),
    ])
    return sky, stars, tmp_path


def test_vignetting_and_gradients_come_out_of_each_panel(two_panels) -> None:
    _, _, work = two_panels
    flat = _blend(work).mean(axis=0)
    raw = _blend(work, flatten_degree=0).mean(axis=0)

    def spread(img):
        # Sky level in a grid of star-light boxes across the whole mosaic.
        levels = [_sky_level(img, slice(y, y + 40), slice(x, x + 40))
                  for y in range(20, H - 60, 50) for x in range(20, W - 60, 50)]
        lv = np.array(levels)
        return (np.percentile(lv, 90) - np.percentile(lv, 10)) / np.median(lv)

    # Without flattening the vignetting alone spreads the sky by tens of
    # percent; flattened, only the faint nebula is left.
    assert spread(raw) > 0.1
    assert spread(flat) < 0.04


def test_stars_match_across_panels_with_different_gradients(two_panels) -> None:
    sky, stars, work = two_panels
    out = _blend(work).mean(axis=0)
    true = sky.mean(axis=0)
    # Stars clear of the vignetted corners, in panel 1 only and panel 2 only.
    left = [s for s in stars if 60 < s[1] < PW - OV - 20 and 60 < s[0] < H - 60 and s[2] > 0.08]
    right = [s for s in stars if PW + 20 < s[1] < W - 60 and 60 < s[0] < H - 60 and s[2] > 0.08]
    assert len(left) > 15 and len(right) > 15

    def ratio(group):
        return float(np.median([_flux(out, y, x) / _flux(true, y, x) for y, x, _ in group]))

    # Vignetting dims panel 2's middle as much as panel 1's, so the two must
    # agree; the old quantile match left them about 20% apart here.
    assert ratio(left) / ratio(right) == pytest.approx(1.0, abs=0.04)


def test_noise_is_weighted_after_scaling(tmp_path) -> None:
    """Two nights of the same field with equal noise; the second's stack came
    out at a quarter of the scale (a brighter pixel set its normalization).
    Weighted by its own unscaled noise it counted 16x as much and the result
    was nearly as noisy as that one night: it must come out as quiet as when
    both nights have one scale."""
    sky, _ = _sky()
    wide = np.concatenate([sky[:, :, :PW], sky[:, :, : PW - OV]], axis=2)

    def rel_noise(peak: float) -> float:
        work = tmp_path / f"peak{peak}"
        work.mkdir()
        _write(work, wide, [
            dict(x0=0, noise=0.002),
            dict(x0=0, noise=0.002, peak=peak),
            dict(x0=PW - OV, noise=0.002),
        ])
        out = _blend(work).mean(axis=0)
        d = np.diff(out[100:220, 80:200], axis=1)
        flux = np.median([_flux(out, y, x) for y, x, f in _sky()[1] if f > 0.1
                          and 100 < y < 220 and 90 < x < 190])
        return float(np.median(np.abs(d - np.median(d)))) / flux

    assert rel_noise(4.0) < 1.1 * rel_noise(1.0)


def test_a_noisy_panel_takes_over_across_the_feather(tmp_path) -> None:
    sky, _ = _sky()
    _write(tmp_path, sky, [dict(x0=0, noise=0.0003), dict(x0=PW - OV, noise=0.004)])
    feather = 80
    out = _blend(tmp_path, feather=feather).mean(axis=0)

    def noise_at(x):
        d = np.diff(out[60:260, x - 4 : x + 4], axis=1)
        return float(np.median(np.abs(d - np.median(d))))

    edge = PW - mosaic.EDGE  # where panel 1's data ends
    quiet, loud = noise_at(edge - 110), noise_at(edge + 20)
    assert loud > 8 * quiet
    # 30 px inside panel 1's border the noisy panel already shows; with the
    # plain product of ramp and noise weight panel 1 kept all the weight up
    # to its last few pixels, and the noise jumped 10x in 20 px.
    assert noise_at(edge - 30) > 1.6 * quiet
