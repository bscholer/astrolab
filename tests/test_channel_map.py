"""HOO: colour from where OIII is relatively strong, brightness from both channels."""

from __future__ import annotations

import numpy as np

from nodes.basic.channel_map import _grow, hoo


def _scene(seed: int = 2):
    rng = np.random.default_rng(seed)
    h, w = 512, 768
    yy, xx = np.mgrid[0:h, 0:w]
    r = np.hypot(yy - 256, xx - 384)
    core = np.exp(-(r**2) / (2 * 60.0**2)).astype(np.float32)
    ring = np.exp(-((r - 170) ** 2) / (2 * 40.0**2)).astype(np.float32)
    stars = np.zeros((h, w), np.float32)
    for y, x in rng.uniform(10, [h - 10, w - 10], (300, 2)):
        stars += np.exp(-((yy - y) ** 2 + (xx - x) ** 2) / (2 * 1.5**2)).astype(np.float32)
    sky = 0.01
    ha = sky + 0.02 * ring + 0.01 * core + 0.05 * stars
    oiii = sky + 0.002 * ring + 0.012 * core + 0.2 * stars  # OIII in the core; stars bright in it
    rgb = np.stack([ha, oiii, oiii]) + rng.normal(0, 1e-4, (3, h, w)).astype(np.float32)
    return rgb, r


def test_core_comes_out_bluer_than_the_ring() -> None:
    rgb, r = _scene()
    out = hoo(rgb, 1.4)
    core, ring = r < 40, (r > 150) & (r < 190)

    def blue_over_red(m):
        return np.median(out[2][m]) / np.median(out[0][m])

    assert blue_over_red(core) > 1.5 * blue_over_red(ring)
    assert blue_over_red(ring) < 0.8  # the H-alpha ring stays red


def test_balance_turns_more_blue() -> None:
    rgb, r = _scene()
    mid = (r > 80) & (r < 140)
    lo, hi = hoo(rgb, 0.6), hoo(rgb, 1.8)
    assert np.median(hi[2][mid] / hi[0][mid]) > np.median(lo[2][mid] / lo[0][mid])


def test_zero_border_stays_zero() -> None:
    rgb, _ = _scene()
    rgb[:, :20, :] = 0
    out = hoo(rgb, 1.4)
    assert not out[:, :20, :].any()


def test_star_mask_is_round_and_soft_not_a_square() -> None:
    """A square, hard-edged mask left a flat gray box around every star."""
    m = np.zeros((41, 41), np.float32)
    m[20, 20] = 1.0
    out = _grow(m, 3)
    assert out[20, 20] == 1.0
    assert out[20, 23] > out[23, 23]  # corner of the old square is weaker than its edge middle
    assert out[23, 23] < 0.5
    assert 0.0 < out[20, 24] < out[20, 22]  # falls off smoothly past the radius
    assert out[20, 30] == 0.0


def test_sky_keeps_its_color_right_up_to_a_faint_star() -> None:
    """Switching color off around stars left a pale gray patch on a colored sky."""
    h, w = 256, 512
    yy, xx = np.mgrid[0:h, 0:w]
    neb = (xx < w // 2).astype(np.float32)  # nebula fills the left half
    r = np.hypot(yy - 128, xx - 128)
    star = np.exp(-(r**2) / (2 * 1.5**2)).astype(np.float32)
    ha, oiii = 0.01 + 0.03 * neb + 0.02 * star, 0.01 + 0.02 * neb + 0.04 * star
    noise = np.random.default_rng(5).normal(0, 2e-4, (3, h, w)).astype(np.float32)
    out = hoo(np.stack([ha, oiii, oiii]) + noise, 1.0)

    def blue_over_red(lo, hi):
        m = (r > lo) & (r < hi)
        return np.median(out[2][m]) / np.median(out[0][m])

    # Just outside the star's own light the sky is still colored (the old
    # mask left it neutral, a ratio near 1; the sky farther out is ~1.9).
    assert blue_over_red(4, 6) > 0.7 * blue_over_red(30, 40)
