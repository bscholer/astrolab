"""How wide are the stars in a stack, and which stacks are too soft to join.

A night with poor seeing, focus drift or heavy resampling gives soft stars, and
noise weighting alone favours it: resampling smooths pixel noise, so a soft
stack reads as clean. On the Veil, one soft night out of four (stars 2x as wide)
cost the combined stack 8 to 15% in star width and about a fifth of its
detectable stars, for 3 to 7% less noise.

The width is a median over a few hundred stars of the area above half of each
star's peak, expressed as an equivalent FWHM in pixels. It is only meant for
comparing nights of one target with each other.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from astropy.io import fits

WINDOW = 1600
MIN_STARS = 40


def median_fwhm(data: np.ndarray) -> float | None:
    """Median star FWHM (pixels) of an image, (H, W) or (C, H, W); None if too few stars."""
    img = np.asarray(data, dtype=np.float32)
    if img.ndim == 3:
        img = img.mean(axis=0)
    img = np.nan_to_num(img)
    valid = img != 0
    if valid.sum() < 10_000:
        return None
    ys, xs = np.where(valid)
    # The middle of the covered area, away from ragged registration edges.
    cy, cx = int(np.median(ys)), int(np.median(xs))
    y0, x0 = max(0, cy - WINDOW // 2), max(0, cx - WINDOW // 2)
    c = np.ascontiguousarray(img[y0 : y0 + WINDOW, x0 : x0 + WINDOW])
    h, w = c.shape
    if min(h, w) < 200:
        return None
    small = cv2.resize(c, (w // 8, h // 8), interpolation=cv2.INTER_AREA)
    bg = cv2.GaussianBlur(cv2.medianBlur(small, 5), (0, 0), 3)
    r = c - cv2.resize(bg, (w, h))
    mad = float(np.median(np.abs(r - np.median(r))) * 1.4826)
    if mad <= 0:
        return None
    sm = cv2.GaussianBlur(r, (0, 0), 1.0)
    peaks = (sm == cv2.dilate(sm, np.ones((15, 15), np.uint8))) & (sm > 15 * mad)
    ys, xs = np.where(peaks)
    cap = 0.2 * float(np.percentile(r, 99.99))  # leave out the saturated cores
    widths = []
    for k in np.argsort(-sm[ys, xs])[:1200]:
        y, x = int(ys[k]), int(xs[k])
        if not (12 < y < h - 12 and 12 < x < w - 12) or sm[y, x] > cap:
            continue
        win = r[y - 10 : y + 11, x - 10 : x + 11]
        widths.append(2 * np.sqrt((win > win.max() / 2).sum() / np.pi))
    return float(np.median(widths)) if len(widths) >= MIN_STARS else None


def fwhm_of_file(path: Path) -> float | None:
    with fits.open(path, memmap=True) as hdul:
        return median_fwhm(hdul[0].data)


def sharp_enough(widths: list[float | None], ratio: float) -> list[bool]:
    """Which stacks to keep: those whose stars are within `ratio` of the sharpest.

    A stack whose width could not be measured is kept. ratio <= 1 keeps everything.
    """
    known = [w for w in widths if w]
    if ratio <= 1 or len(known) < 2:
        return [True] * len(widths)
    best = min(known)
    return [w is None or w <= ratio * best for w in widths]
