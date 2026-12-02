"""Finishing steps as plain numpy, on (3, H, W) or (H, W) float32 arrays.

Two users:
- the quick preview (server/quick_preview.py) runs the whole finishing chain
  on a downscaled copy of the image in a fraction of a second, so the editor's
  sliders can update the picture while they move;
- starnet_recombine runs the last touches (tone, sharpen, tighten stars) on
  the full image, so the preview and the final render share that code.

stretch, color_balance and auto_bp_shift still run through Siril in the
pipeline. The versions here follow Siril's maths (autostretch, `mtf`,
`asinh`, SCNR average neutral) closely enough for a preview;
tests/test_finish_math.py pins their behaviour.
"""

from __future__ import annotations

import numpy as np

MAD_NORM = 1.4826


def _channels(data: np.ndarray) -> list[np.ndarray]:
    return [data[c] for c in range(data.shape[0])] if data.ndim == 3 else [data]


def mtf(x: np.ndarray | float, m: float) -> np.ndarray | float:
    """Midtones transfer function: 0 -> 0, m -> 0.5, 1 -> 1."""
    return (m - 1.0) * x / ((2.0 * m - 1.0) * x - m)


def apply_mtf(data: np.ndarray, black, mid, high=1.0) -> np.ndarray:
    """Siril's `mtf`: rescale [black, high] to [0, 1], then the midtones curve.

    black and mid may be scalars or one value per channel.
    """
    out = np.empty_like(data, dtype=np.float32)
    chans = _channels(data)
    blacks = np.broadcast_to(np.asarray(black, np.float32), (len(chans),))
    mids = np.broadcast_to(np.asarray(mid, np.float32), (len(chans),))
    highs = np.broadcast_to(np.asarray(high, np.float32), (len(chans),))
    for i, ch in enumerate(chans):
        span = max(float(highs[i] - blacks[i]), 1e-9)
        x = np.clip((ch - blacks[i]) / span, 0.0, 1.0)
        res = mtf(x, float(mids[i]))
        if out.ndim == 3:
            out[i] = res
        else:
            out[:] = res
    return out


def _stats(ch: np.ndarray) -> tuple[float, float]:
    """Median and normalised MAD of the lit pixels of a channel, on a sample."""
    flat = ch.ravel()
    if flat.size > 2_000_000:
        flat = flat[:: flat.size // 2_000_000]
    lit = flat[np.isfinite(flat) & (flat != 0)]
    if lit.size == 0:
        return 0.0, 0.0
    med = float(np.median(lit))
    return med, float(MAD_NORM * np.median(np.abs(lit - med)))


def autostretch_params(
    data: np.ndarray, shadows_clip: float = -2.8, target_bg: float = 0.25, linked: bool = True
) -> tuple[np.ndarray, np.ndarray]:
    """(black, midtones) per channel, as Siril's `autostretch` picks them.

    The shadows sit `shadows_clip` sigma (normalised MAD) from the median and
    the midtones balance puts the median at `target_bg`. Linked averages the
    channels' shadows and medians first, so one curve serves all three.
    """
    stats = [_stats(ch) for ch in _channels(data)]
    if linked:
        c0 = max(0.0, float(np.mean([m + shadows_clip * s for m, s in stats])))
        med = float(np.mean([m for m, _ in stats]))
        mid = float(mtf(max(med - c0, 1e-9), target_bg))
        n = len(stats)
        return np.full(n, c0, np.float32), np.full(n, mid, np.float32)
    blacks, mids = [], []
    for m, s in stats:
        c0 = max(0.0, m + shadows_clip * s)
        blacks.append(c0)
        mids.append(float(mtf(max(m - c0, 1e-9), target_bg)))
    return np.array(blacks, np.float32), np.array(mids, np.float32)


def asinh_stretch(
    data: np.ndarray, beta: float, offset: float = 0.0, human: bool = False
) -> np.ndarray:
    """Siril's `asinh`: a color-preserving arcsinh curve on luminance."""
    x = np.clip(data - offset, 0.0, None).astype(np.float32)
    if x.ndim == 3 and x.shape[0] == 3:
        w = np.array([0.2126, 0.7152, 0.0722] if human else [1 / 3, 1 / 3, 1 / 3], np.float32)
        lum = np.tensordot(w, x, axes=1)
    else:
        lum = x
    k = np.arcsinh(beta * lum) / (np.maximum(lum, 1e-9) * np.arcsinh(beta))
    return np.clip(x * k, 0.0, 1.0).astype(np.float32)


def saturate(data: np.ndarray, amount: float) -> np.ndarray:
    """Scale each pixel's color away from its own luminance (stretch's saturation)."""
    if data.ndim != 3 or data.shape[0] != 3 or amount == 1.0:
        return data
    lum = data.mean(axis=0, keepdims=True)
    return np.clip(lum + amount * (data - lum), 0.0, 1.0).astype(np.float32)


def scnr(data: np.ndarray, amount: float = 1.0) -> np.ndarray:
    """SCNR green removal, average neutral: green no higher than (red + blue) / 2.

    Siril keeps each pixel's lightness; scaling the pixel back to its old mean
    does the same for a preview. `amount` blends between off and full.
    """
    if data.ndim != 3 or data.shape[0] != 3 or amount <= 0:
        return data
    r, g, b = data[0], data[1], data[2]
    g2 = np.minimum(g, 0.5 * (r + b))
    g2 = g + amount * (g2 - g)
    out = np.stack([r, g2, b]).astype(np.float32)
    before = data.mean(axis=0)
    after = out.mean(axis=0)
    scale = np.where(after > 1e-9, before / np.maximum(after, 1e-9), 1.0)
    return np.clip(out * scale[None], 0.0, None).astype(np.float32)


def _sky(channel: np.ndarray, lit: np.ndarray, block: int = 8, pct: float = 10) -> float:
    h, w = (channel.shape[0] // block) * block, (channel.shape[1] // block) * block
    if h == 0 or w == 0:
        return 0.0
    c = channel[:h, :w].reshape(h // block, block, w // block, block).swapaxes(1, 2)
    m = lit[:h, :w].reshape(h // block, block, w // block, block).swapaxes(1, 2)
    full = m.reshape(h // block, w // block, -1).all(axis=2)
    meds = np.median(c.reshape(h // block, w // block, -1), axis=2)[full]
    return float(np.percentile(meds, pct)) if meds.size else 0.0


def bp_shift(data: np.ndarray, clip_fraction: float, neutral_sky: bool = True) -> np.ndarray:
    """auto_bp_shift: the black point that clips `clip_fraction` of the pixels.

    With neutral_sky each color channel moves by how far its own sky sits
    from the mean, as the node does. Zero (no data) stays zero.
    """
    data = data.astype(np.float32)
    if data.ndim == 3 and data.shape[0] == 3:
        lit = (data != 0).any(axis=0)
        if not lit.any():
            return data
        sample = data[:, lit][:, ::7]
        bp = float(np.quantile(sample, clip_fraction))
        if neutral_sky:
            sky = np.array([_sky(data[c], lit) for c in range(3)])
            bps = np.clip(bp + (sky - sky.mean()), 0.0, 0.999999)
        else:
            bps = np.full(3, min(max(bp, 0.0), 0.999999))
        out = np.empty_like(data)
        for c in range(3):
            out[c] = np.clip((data[c] - bps[c]) / (1.0 - bps[c]), 0.0, 1.0)
        out[:, ~lit] = 0.0
        return out
    bp = min(max(float(np.quantile(data, clip_fraction)), 0.0), 0.999999)
    return np.clip((data - bp) / (1.0 - bp), 0.0, 1.0).astype(np.float32)


# ---- last touches, on stretched data in [0, 1] -------------------------------


def _box(a: np.ndarray, r: int, axis: int) -> np.ndarray:
    """Mean over a window of 2r+1 along one axis, edges clamped."""
    if r <= 0:
        return a
    pad = [(0, 0)] * a.ndim
    pad[axis] = (r + 1, r)
    c = np.cumsum(np.pad(a, pad, mode="edge"), axis=axis, dtype=np.float64)
    n = a.shape[axis]
    hi = np.take(c, np.arange(2 * r + 1, 2 * r + 1 + n), axis=axis)
    lo = np.take(c, np.arange(0, n), axis=axis)
    return ((hi - lo) / (2 * r + 1)).astype(np.float32)


def blur(a: np.ndarray, sigma: float) -> np.ndarray:
    """Gaussian-like blur of a 2-D array: three box passes per axis."""
    if sigma <= 0.3:
        return a
    r = max(1, int(round(sigma * 0.85)))
    out = a.astype(np.float32)
    for _ in range(3):
        out = _box(_box(out, r, 0), r, 1)
    return out


def _luma(data: np.ndarray) -> np.ndarray:
    return data.mean(axis=0) if data.ndim == 3 else data


def _with_luma(data: np.ndarray, old: np.ndarray, new: np.ndarray) -> np.ndarray:
    """Give each pixel the new luminance and keep its color."""
    if data.ndim != 3:
        return np.clip(new, 0.0, 1.0).astype(np.float32)
    ratio = np.where(old > 1e-6, new / np.maximum(old, 1e-6), 1.0)
    out = data * ratio[None]
    flat = old <= 1e-6
    if flat.any():
        out[:, flat] = new[flat][None]
    return np.clip(out, 0.0, 1.0).astype(np.float32)


def tone(data: np.ndarray, contrast: float = 0.0, highlights: float = 0.0,
         shadows: float = 0.0) -> np.ndarray:
    """Contrast, highlights and shadows, each in [-1, 1], on luminance.

    Each is a smooth curve that leaves black and white where they are:
    contrast an S around the middle grey, shadows a lift or dip peaking at a
    third of the range, highlights the same at two thirds.
    """
    if not (contrast or highlights or shadows):
        return data
    lum = np.clip(_luma(data), 0.0, 1.0)
    x = lum
    y = x + 2.0 * contrast * x * (1 - x) * (2 * x - 1)
    y = y + 1.5 * shadows * x * (1 - x) ** 2
    y = y + 1.5 * highlights * x**2 * (1 - x)
    return _with_luma(data, lum, np.clip(y, 0.0, 1.0))


def sharpen(data: np.ndarray, amount: float, sigma: float = 1.5) -> np.ndarray:
    """Unsharp mask on luminance. amount 0-1; sigma in pixels of this image."""
    if amount <= 0:
        return data
    lum = _luma(data)
    detail = lum - blur(lum, sigma)
    return _with_luma(data, lum, np.clip(lum + 1.5 * amount * detail, 0.0, 1.0))


def erode(a: np.ndarray) -> np.ndarray:
    """3x3 minimum filter of a 2-D array."""
    p = np.pad(a, 1, mode="edge")
    out = a.copy()
    for dy in (0, 1, 2):
        for dx in (0, 1, 2):
            np.minimum(out, p[dy : dy + a.shape[0], dx : dx + a.shape[1]], out=out)
    return out


def tighten_stars(stars: np.ndarray, amount: float, steps: float = 1.0) -> np.ndarray:
    """Pull a stars layer's edges in. amount 0-1; steps scales the erosion to
    the image (1 at full size, less on a downscaled preview)."""
    if amount <= 0:
        return stars
    weight = float(np.clip(amount * steps, 0.0, 1.0))
    eroded = np.stack([erode(c) for c in _channels(stars)]) if stars.ndim == 3 else erode(stars)
    if stars.ndim == 3:
        eroded = eroded.reshape(stars.shape)
    return (stars + weight * (eroded - stars)).astype(np.float32)


def shrink_stars(stars: np.ndarray, amount: float) -> np.ndarray:
    """Fade a stretched stars layer: identity at 1, nothing at 0 (faint wings first)."""
    if amount >= 1.0:
        return stars
    if amount <= 0.0:
        return np.zeros_like(stars)
    return np.power(np.clip(stars, 0.0, 1.0), 1.0 / amount).astype(stars.dtype, copy=False)


def split_stars(data: np.ndarray, size: float = 1.0) -> tuple[np.ndarray, np.ndarray]:
    """A quick (starless, stars) split for the preview, where StarNet is too slow.

    A grey opening (erode then dilate) of radius ~2.5 px times `size` removes
    the stars and keeps extended light; what it removed is the stars layer.
    """
    r = max(1, int(round(2.5 * size)))
    base = np.stack(_channels(data)) if data.ndim == 3 else data[None]
    starless = np.empty_like(base)
    for i, ch in enumerate(base):
        e = ch
        for _ in range(r):
            e = erode(e)
        d = e
        for _ in range(r):
            d = -erode(-d)
        starless[i] = np.minimum(d, ch)
    stars = np.clip(base - starless, 0.0, None)
    if data.ndim != 3:
        return starless[0], stars[0]
    return starless, stars


# ---- generalised hyperbolic stretch (GHS) ------------------------------------


def _ghs_base(u: np.ndarray, d: float, b: float) -> tuple[np.ndarray, np.ndarray]:
    """The GHS family's base curve and its slope, for u >= 0 away from SP.

    `d` is the real stretch factor (exp(D) - 1 for Siril's D); `b` picks the
    family: 0 exponential, above 0 hyperbolic (higher concentrates the
    contrast closer to SP). Siril's `ght` takes b in [0, 15] only, and these
    match its output to 1e-6 there (checked on a ramp against Siril 1.4.5).
    """
    if b <= 0.0:
        e = np.exp(-d * u)
        return 1.0 - e, d * e
    base = 1.0 + b * d * u
    return 1.0 - base ** (-1.0 / b), d * base ** (-1.0 / b - 1.0)


def ghs_curve(
    x: np.ndarray, stretch: float, b: float = 0.0, sp: float = 0.0, lp: float = 0.0,
    hp: float = 1.0,
) -> np.ndarray:
    """GHS as Siril's `ght -independent` defines it, on values in [0, 1].

    `stretch` is Siril's D (0-10; the curve's real factor is exp(D) - 1), `b`
    the local intensity, `sp` the symmetry point where the stretch is
    steepest, and below `lp` / above `hp` the curve goes on as a straight
    line, which keeps shadow and highlight detail. 0 maps to 0 and 1 to 1.
    """
    d = float(np.expm1(stretch))
    x = np.clip(np.asarray(x, dtype=np.float64), 0.0, 1.0)
    if d <= 1e-9:
        return x.astype(np.float32)
    sp = float(np.clip(sp, 0.0, 1.0))
    lp = float(np.clip(lp, 0.0, sp))
    hp = float(np.clip(hp, sp, 1.0))
    t_lp, s_lp = _ghs_base(np.float64(sp - lp), d, b)
    t_hp, s_hp = _ghs_base(np.float64(hp - sp), d, b)

    def f(v: np.ndarray) -> np.ndarray:
        out = np.empty_like(v)
        lo = v < lp
        mid_lo = (v >= lp) & (v < sp)
        mid_hi = (v >= sp) & (v <= hp)
        hi = v > hp
        out[lo] = -t_lp + s_lp * (v[lo] - lp)
        out[mid_lo] = -_ghs_base(sp - v[mid_lo], d, b)[0]
        out[mid_hi] = _ghs_base(v[mid_hi] - sp, d, b)[0]
        out[hi] = t_hp + s_hp * (v[hi] - hp)
        return out

    ends = f(np.array([0.0, 1.0]))
    span = max(float(ends[1] - ends[0]), 1e-12)
    return np.clip((f(x) - ends[0]) / span, 0.0, 1.0).astype(np.float32)


GHS_LUT_SIZE = 1 << 16


def ghs(
    data: np.ndarray, stretch: float, b: float = 0.0, sp: float = 0.0, lp: float = 0.0,
    hp: float = 1.0,
) -> np.ndarray:
    """GHS on an image, the same curve on every channel (Siril's -independent).

    Through a 64k-entry table: the curve is smooth and the table is far
    cheaper than the powers on 12 million pixels.
    """
    grid = np.linspace(0.0, 1.0, GHS_LUT_SIZE)
    lut = ghs_curve(grid, stretch, b, sp, lp, hp)
    x = np.clip(np.nan_to_num(data.astype(np.float32)), 0.0, 1.0)
    return np.interp(x, grid, lut).astype(np.float32)


def sky_level(data: np.ndarray) -> tuple[float, float]:
    """Median and normalised MAD of the luminance's lit pixels (zero is no data)."""
    return _stats(_luma(data).astype(np.float32))


def extended_signal(data: np.ndarray, block: int = 8, pct: float = 99.5) -> float:
    """Bright extended light (nebula, galaxy) with the stars erased: a high
    percentile of the luminance's block medians. Same measure as stretch's
    `auto` method."""
    lum = np.nan_to_num(_luma(data).astype(np.float32))
    h, w = (lum.shape[0] // block) * block, (lum.shape[1] // block) * block
    if h == 0 or w == 0:
        return float(np.percentile(lum, pct))
    blocks = lum[:h, :w].reshape(h // block, block, w // block, block).swapaxes(1, 2)
    meds = np.median(blocks.reshape(h // block, w // block, -1), axis=2)
    lit = meds[meds > 0]
    return float(np.percentile(lit if lit.size else meds, pct))


def _ghs_at(v: float, stretch: float, b: float, sp: float, lp: float, hp: float) -> float:
    return float(ghs_curve(np.array([v]), stretch, b, sp, lp, hp)[0])


def _bisect(fn, lo: float, hi: float, target: float, rising: bool, steps: int = 40) -> float:
    for _ in range(steps):
        mid = 0.5 * (lo + hi)
        below = fn(mid) < target
        if below == rising:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def ghs_auto(
    data: np.ndarray, target_bg: float, target_object: float, b: float,
    lp: float = 0.0, hp: float = 1.0, shadows_clip: float = 2.8,
) -> tuple[float, float, float]:
    """(black point, symmetry point, D) for one GHS pass, from the image.

    The black point goes `shadows_clip` sigma below the sky, as autostretch
    does. Then D is solved so the extended signal lands at `target_object`,
    and the symmetry point slides from the sky toward that signal until the
    sky lands at `target_bg`: a symmetry point above the sky spends the
    curve's steepest part on faint nebula rather than on sky noise. If the
    sky is already darker than the target with the symmetry point on it
    (a bright target), it stays there. SP is in the black-pointed units.

    Measured on a faint IC 1805 panel (signal 1.6 sigma above the sky) with
    b = 6: SP 60% of the way up, D 7.2, sky 0.12 and nebula 0.40.
    """
    sky, noise = sky_level(data)
    if sky <= 0.0:
        return 0.0, 0.0, 0.0
    bp = max(0.0, sky - shadows_clip * noise)
    scale = max(1.0 - bp, 1e-6)
    s = (sky - bp) / scale
    sig = (extended_signal(data) - bp) / scale
    if sig <= s * 1.0001:
        sig = s + max(noise / scale, 1e-6)

    def d_for(sp: float) -> float:
        if _ghs_at(sig, 10.0, b, sp, lp, hp) < target_object:
            return 10.0
        return _bisect(lambda d: _ghs_at(sig, d, b, sp, lp, hp), 0.0, 10.0, target_object, True)

    def sky_out(frac: float) -> float:
        sp = s + frac * (sig - s)
        return _ghs_at(s, d_for(sp), b, sp, lp, hp)

    if sky_out(0.0) <= target_bg:
        frac = 0.0
    elif sky_out(1.0) >= target_bg:
        frac = 1.0
    else:
        frac = _bisect(sky_out, 0.0, 1.0, target_bg, rising=False, steps=24)
    sp = s + frac * (sig - s)
    return bp, sp, d_for(sp)


def black_point(data: np.ndarray, bp: float) -> np.ndarray:
    """Clip below `bp` and rescale [bp, 1] to [0, 1]."""
    if bp <= 0.0:
        return np.clip(data, 0.0, 1.0).astype(np.float32)
    return np.clip((data - bp) / max(1.0 - bp, 1e-6), 0.0, 1.0).astype(np.float32)


# ---- curves, selective color, star stretch (stretched data) ------------------


def curves(data: np.ndarray, black: float = 0.0, contrast: float = 0.0,
           shadows: float = 0.0, highlights: float = 0.0) -> np.ndarray:
    """A curves pass: black point, then tone (contrast / shadows / highlights).

    The black point clips the faintest `black` of the range to zero and
    rescales the rest, on luminance so the color holds.
    """
    out = np.clip(data.astype(np.float32), 0.0, 1.0)
    if black > 0.0:
        lum = _luma(out)
        out = _with_luma(out, lum, np.clip((lum - black) / max(1.0 - black, 1e-6), 0.0, 1.0))
    return tone(out, contrast, highlights, shadows)


HUE_BANDS = ("reds", "yellows", "greens", "cyans", "blues", "magentas")
"""Centred on 0, 60, ... 300 degrees, the same six ranges as Photoshop's
selective color."""


def hue_of(data: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """HSV hue in degrees and chroma (max - min) of a (3, H, W) image."""
    r, g, b = data[0], data[1], data[2]
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    c = mx - mn
    safe = np.where(c > 1e-9, c, 1.0)
    h = np.where(mx == r, ((g - b) / safe) % 6.0,
                 np.where(mx == g, (b - r) / safe + 2.0, (r - g) / safe + 4.0))
    return (60.0 * h) % 360.0, c


def selective_color(data: np.ndarray, saturation: dict[str, float],
                    lightness: dict[str, float] | None = None) -> np.ndarray:
    """Scale saturation (and optionally lightness) by hue band.

    Each band's weight is a raised cosine 60 degrees either side of its
    centre, so neighbouring bands blend and the weights sum to one: a hue
    halfway between red and yellow gets the average of the two settings.
    Unset bands are 1 (unchanged).
    """
    if data.ndim != 3 or data.shape[0] != 3:
        return data
    img = np.clip(data.astype(np.float32), 0.0, 1.0)
    hue, chroma = hue_of(img)
    sat_f = np.zeros_like(hue)
    lit_f = np.zeros_like(hue)
    lightness = lightness or {}
    for i, band in enumerate(HUE_BANDS):
        dist = np.abs(((hue - 60.0 * i) + 180.0) % 360.0 - 180.0)
        w = np.where(dist < 60.0, 0.5 * (1.0 + np.cos(np.pi * dist / 60.0)), 0.0)
        sat_f += w * float(saturation.get(band, 1.0))
        lit_f += w * float(lightness.get(band, 1.0))
    # Grey pixels have no hue; they keep their color and brightness.
    colorful = np.clip(chroma / 0.05, 0.0, 1.0)
    sat_f = 1.0 + colorful * (sat_f - 1.0)
    lit_f = 1.0 + colorful * (lit_f - 1.0)
    lum = img.mean(axis=0, keepdims=True)
    out = (lum + sat_f[None] * (img - lum)) * lit_f[None]
    return np.clip(out, 0.0, 1.0).astype(np.float32)


def star_stretch(stars: np.ndarray, amount: float, saturation: float = 1.0) -> np.ndarray:
    """Stretch a linear stars layer: x * 3^a / ((3^a - 1) x + 1), then color.

    The curve of the Star Stretch script (Seti Astro) Naztronomy uses: an
    MTF whose gain near zero is 3^amount, so the default 5 lifts the faint
    wings 243 times while cores stay below 1.
    """
    k = 3.0 ** float(amount)
    x = np.clip(np.nan_to_num(stars.astype(np.float32)), 0.0, 1.0)
    out = (k * x) / ((k - 1.0) * x + 1.0)
    return saturate(out.astype(np.float32), saturation)


def invertible_prestretch(data: np.ndarray, target: float = 0.2) -> float:
    """MTF midtones that put the sky at `target`, with no black point so it inverts."""
    sky, _ = sky_level(data)
    sky = min(max(sky, 1e-6), 0.99)
    return float(mtf(sky, target))


def heal_star_spots(starless: np.ndarray, original: np.ndarray, grow: int,
                    noise_k: float = 5.0) -> np.ndarray:
    """Fill where StarNet took out stars with the local background.

    StarNet leaves a faint crescent where it removes a comet-shaped star
    (this mount's stars are), and a deep GHS stretch of the starless layer
    lifts every crescent into view. Mask the pixels the stars layer holds
    (original minus starless above `noise_k` sigma of the starless noise),
    widen the mask by `grow` px, and fill it with the mean of the unmasked
    pixels around it, in windows that grow until they find some (a bright
    star's mask can be wider than the smallest window).
    """
    import cv2

    starless = starless.astype(np.float32)
    _, noise = sky_level(starless)
    stars_lum = _luma(np.clip(original.astype(np.float32) - starless, 0.0, None))
    mask = (stars_lum > noise_k * max(noise, 1e-9)).astype(np.uint8)
    if grow > 0:
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * grow + 1, 2 * grow + 1))
        mask = cv2.dilate(mask, kernel)
    masked = mask.astype(bool) & (_luma(starless) != 0)
    if not masked.any():
        return starless
    valid = (~mask.astype(bool)).astype(np.float32)
    out = starless.copy()
    chans = [out[c] for c in range(out.shape[0])] if out.ndim == 3 else [out]
    # The fill is a smooth mean; give it the sky's grain back, or every
    # healed spot shows as a flat disc once stretched. Seeded, so the same
    # input heals the same way (the cache relies on it).
    # One grain field for all channels (green and blue are both OIII here,
    # their noise is shared), scaled by each channel's pixel-to-pixel noise:
    # the MAD of a 5x5 high-pass, which nebula structure doesn't inflate.
    grain = np.random.default_rng(0).normal(0.0, 1.0, size=int(masked.sum())).astype(np.float32)
    for ch in chans:
        hp = (ch - cv2.blur(ch, (5, 5)))[valid > 0]
        ch_noise = MAD_NORM * float(np.median(np.abs(hp))) * 1.1 if hp.size else 0.0
        todo = masked.copy()
        for size in (31, 91, 271, 811):
            num = cv2.blur(ch * valid, (size, size))
            den = cv2.blur(valid, (size, size))
            ok = todo & (den > 0.05)
            ch[ok] = num[ok] / den[ok]
            todo &= ~ok
            if not todo.any():
                break
        if todo.any():
            ch[todo] = float(np.median(ch[valid > 0])) if (valid > 0).any() else 0.0
        ch[masked] += grain * ch_noise
    return out
