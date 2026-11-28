"""Soft nights: measuring star width and leaving out a night much softer than the rest."""

from __future__ import annotations

import numpy as np

from nodes.basic.starsize import median_fwhm, sharp_enough


def _field(sigma: float, seed: int = 1, size: int = 1000, stars: int = 450) -> np.ndarray:
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    img = rng.normal(0.02, 0.0015, (size, size)).astype(np.float32)
    for y, x in rng.uniform(40, size - 40, (stars, 2)):
        # Brightness spread over a decade and a half, as in a real field; same flux, so a
        # softer star is dimmer.
        amp = 10 ** rng.uniform(-1.3, 0) * (1.5 / sigma) ** 2
        img += (amp * np.exp(-((yy - y) ** 2 + (xx - x) ** 2) / (2 * sigma**2))).astype(np.float32)
    return img


def test_width_follows_the_stars() -> None:
    sharp, soft = median_fwhm(_field(1.3)), median_fwhm(_field(2.6))
    assert sharp is not None and soft is not None
    assert 1.6 < soft / sharp < 2.4  # twice the sigma, about twice the width


def test_a_blank_or_starless_image_has_no_width() -> None:
    assert median_fwhm(np.zeros((1000, 1000), np.float32)) is None
    assert median_fwhm(np.random.default_rng(0).normal(0.02, 0.001, (1000, 1000)).astype(np.float32)) is None


def test_colour_stacks_are_measured_too() -> None:
    mono = _field(1.4)
    assert median_fwhm(np.stack([mono, mono, mono])) is not None


def test_only_the_soft_night_is_left_out() -> None:
    # Veil nights, H-alpha: 6.3 (soft), 3.2, 3.0, 3.4 px
    assert sharp_enough([6.3, 3.2, 3.0, 3.4], 1.5) == [False, True, True, True]


def test_ratio_zero_or_one_keeps_everything() -> None:
    assert sharp_enough([6.3, 3.0], 0) == [True, True]
    assert sharp_enough([6.3, 3.0], 1.0) == [True, True]


def test_an_unmeasurable_night_is_kept() -> None:
    assert sharp_enough([None, 3.0, 3.1], 1.5) == [True, True, True]


def test_one_measured_night_is_never_dropped() -> None:
    assert sharp_enough([None, 3.0], 1.5) == [True, True]
