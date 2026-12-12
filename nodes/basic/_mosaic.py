"""Blend registered nights into a mosaic: matched levels, feathered borders.

Siril's `stack -feather` was tried first. Near any night's frame border it
scaled star cores by 2 to 5 times (with rejection or without), and StarNet
turned those into ringed halos (M 31, six nights). Without feathering, the
panels of a mosaic kept a visible step at every edge (IC 1805, four panels).
So the mosaic case is blended here, where the arithmetic is plain:

- Layout: after Siril's `seqapplyreg -framing=max`, each registered night is
  written at its own size; Siril's sequence file holds the shift that places
  it on the shared canvas (what `stack -maximize` uses).
- Background: each night's smooth background (vignetting, sky glow) is
  fitted through its sky tiles and taken out first (`flatten`), so panels
  meet at one flat, neutral sky level.
- Levels: nights are added one at a time, each next the one sharing the most
  sky with what is already placed. It is matched to the mosaic so far over
  the sky they share, per channel: the scale from the stars both see, the
  offset from the median difference.
- Weights: each night counts by its noise once scaled (1 / sky variance)
  times a ramp that rises from 0 at its border to 1 at `feather` pixels
  inside; the ramp also fades the noise weighting in, so a clean night still
  hands over gradually to a noisy one. The result is the weighted mean with
  the weights summed per pixel, so a star near a border keeps its
  brightness: only the mix of nights changes.

There is no rejection across nights here: each night's stack already
rejected satellites and planes among its own frames.
"""

from __future__ import annotations

import math
import re
import warnings
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from astropy.io import fits
from numpy.lib.stride_tricks import sliding_window_view

BLOCK = 8
EDGE = 6
"""Pixels dropped round each night's data: registration interpolates its
outermost pixels against the empty border, which left a dark line along a
panel edge (IC 1805)."""
MIN_SHARED_BLOCKS = 16
"""Fewer shared 8x8 blocks than this and a night is placed unmatched (with a note)."""


@dataclass
class Night:
    path: Path
    x0: int
    y0: int
    h: int
    w: int


@dataclass
class Layout:
    nights: list[Night]
    height: int
    width: int


def _translations(seq: Path) -> list[tuple[float, float]] | None:
    """Each image's (x, y) shift from Siril's sequence file: the registration
    homography of its first registered layer, when it is a pure translation."""
    if not seq.is_file():
        return None
    by_layer: dict[str, list[tuple[float, float]]] = {}
    for line in seq.read_text().splitlines():
        parts = line.split()
        if not parts or not parts[0].startswith("R") or "H" not in parts:
            continue
        h = [float(v) for v in parts[parts.index("H") + 1 : parts.index("H") + 10]]
        if len(h) != 9:
            return None
        a, b, tx, c, d, ty, g, k, m = h
        if abs(a - 1) > 1e-6 or abs(d - 1) > 1e-6 or abs(b) > 1e-6 or abs(c) > 1e-6:
            return None  # rotation or scale left in: not one shared grid
        if abs(g) > 1e-9 or abs(k) > 1e-9 or abs(m - 1) > 1e-6:
            return None
        by_layer.setdefault(parts[0], []).append((tx, ty))
    return next(iter(by_layer.values()), None)


def layout(work: Path) -> Layout | None:
    """Where each registered night sits on the shared canvas, from the shifts
    in Siril's r_night_.seq (as `stack -maximize` places them). None when the
    nights are not plain shifts of one grid; Siril stacks them then.

    Not from the nights' WCS: after seqapplyreg their CRPIX1 agreed with the
    shifts but CRPIX2 did not (M 31: night 2 off by 1500 rows)."""
    paths = sorted(work.glob("r_night_*.fit*"))
    shifts = _translations(work / "r_night_.seq")
    if len(paths) < 2 or shifts is None or len(shifts) != len(paths):
        return None
    sizes = []
    for p in paths:
        h = fits.getheader(p)
        sizes.append((int(h["NAXIS2"]), int(h["NAXIS1"])))
    min_x = min(round(tx) for tx, _ in shifts)
    min_y = min(round(ty) for _, ty in shifts)
    height = max(round(ty) - min_y + h for (_, ty), (h, _) in zip(shifts, sizes, strict=True))
    width = max(round(tx) - min_x + w for (tx, _), (_, w) in zip(shifts, sizes, strict=True))
    # Siril's shifts count rows from the top; FITS data (and numpy here)
    # starts at the bottom row, so a night's row offset is from the bottom.
    nights = [
        Night(p, x0=round(tx) - min_x, y0=height - h - (round(ty) - min_y), h=h, w=w)
        for p, (tx, ty), (h, w) in zip(paths, shifts, sizes, strict=True)
    ]
    return Layout(nights, height, width)


def _load(path: Path) -> np.ndarray:
    with fits.open(path, memmap=False) as hdul:
        d = np.nan_to_num(np.asarray(hdul[0].data, dtype=np.float32))
    return d if d.ndim == 3 else d[None]


def _lit_blocks(lit: np.ndarray) -> np.ndarray:
    """Blocks (BLOCK x BLOCK) entirely inside the night's data."""
    h, w = lit.shape[0] // BLOCK, lit.shape[1] // BLOCK
    return lit[: h * BLOCK, : w * BLOCK].reshape(h, BLOCK, w, BLOCK).all(axis=(1, 3))


def _block_means(d: np.ndarray) -> np.ndarray:
    c, H, W = d.shape
    h, w = H // BLOCK, W // BLOCK
    return d[:, : h * BLOCK, : w * BLOCK].reshape(c, h, BLOCK, w, BLOCK).mean(axis=(2, 4))


def _erode(m: np.ndarray) -> np.ndarray:
    out = m.copy()
    out[1:] &= m[:-1]
    out[:-1] &= m[1:]
    out[:, 1:] &= m[:, :-1]
    out[:, :-1] &= m[:, 1:]
    out[0, :] = out[-1, :] = False
    out[:, 0] = out[:, -1] = False
    return out


def _shrink(mask: np.ndarray, px: int) -> np.ndarray:
    """`mask` less `px` pixels all round its edge."""
    out = mask.copy()
    for _ in range(px):
        nxt = out.copy()
        nxt[1:] &= out[:-1]
        nxt[:-1] &= out[1:]
        nxt[:, 1:] &= out[:, :-1]
        nxt[:, :-1] &= out[:, 1:]
        out = nxt
    return out


def _upsample(a: np.ndarray, h: int, w: int) -> np.ndarray:
    """Bilinear from block centres to pixels."""
    def axis(n_out: int, n_in: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        x = np.clip((np.arange(n_out) + 0.5) / BLOCK - 0.5, 0, n_in - 1)
        i0 = np.floor(x).astype(int)
        i1 = np.minimum(i0 + 1, n_in - 1)
        return i0, i1, (x - i0).astype(np.float32)

    r0, r1, fr = axis(h, a.shape[0])
    c0, c1, fc = axis(w, a.shape[1])
    rows = a[r0] * (1 - fr)[:, None] + a[r1] * fr[:, None]
    return rows[:, c0] * (1 - fc) + rows[:, c1] * fc


def ramp(lit: np.ndarray, feather: int) -> np.ndarray:
    """0 at the night's border rising smoothly to 1 at `feather` px inside."""
    blocks = _lit_blocks(lit)
    steps = max(1, math.ceil(feather / BLOCK))
    dist = np.zeros(blocks.shape, np.float32)
    cur = blocks
    for _ in range(steps):
        if not cur.any():
            break
        dist += cur
        cur = _erode(cur)
    r = 0.5 - 0.5 * np.cos(np.pi * np.clip(dist / steps, 0, 1))
    full = _upsample(r.astype(np.float32), lit.shape[0], lit.shape[1])
    return np.where(lit, np.maximum(full, 1e-3), 0).astype(np.float32)


def sky_sigma(lum: np.ndarray, lit: np.ndarray) -> float:
    """Noise of the darker sky (neighbour differences), as the stack weights it."""
    vals = lum[lit]
    if vals.size < 100:
        return 1.0
    cut = float(np.percentile(vals[:: max(1, vals.size // 200_000)], 40))
    a, b = lum[:, 1:], lum[:, :-1]
    sky = (a != 0) & (b != 0) & (a <= cut) & (b <= cut)
    diff = (a - b)[sky]
    if diff.size < 100:
        return 1.0
    diff = diff[:: max(1, diff.size // 400_000)]
    return float(np.median(np.abs(diff - np.median(diff)))) / 0.6745 / math.sqrt(2) or 1.0


TILE = 32
"""Tile size (px) for the background model: big enough that one star barely
moves a tile's median, small enough to follow a panel's vignetting."""


def _poly_terms(x: np.ndarray, y: np.ndarray, degree: int) -> list[np.ndarray]:
    return [x**i * y**j for i in range(degree + 1) for j in range(degree + 1 - i)]


def background(d: np.ndarray, lit: np.ndarray, degree: int) -> np.ndarray | None:
    """A smooth background per channel (c, H, W) for one night: a polynomial
    of `degree` through the medians of its sky tiles.

    Each night's stack keeps its own vignetting (no flats) and its own sky
    glow; a per-sub plane leaves the curved part in. Seen in a mosaic that is
    a dark band along every overlap, where two vignetted edges meet, and a
    glow along a panel edge that no level match can take out (IC 1805 Heart
    and Soul, four panels). Tiles brighter than the fit (nebula, a star
    cluster) are dropped and the fit repeated, so the model follows the sky,
    not the nebula. None when too few tiles are fully inside the data."""
    c, H, W = d.shape
    th, tw = H // TILE, W // TILE
    if th < degree + 2 or tw < degree + 2:
        return None
    sub = d[:, : th * TILE, : tw * TILE].reshape(c, th, TILE, tw, TILE)
    full = lit[: th * TILE, : tw * TILE].reshape(th, TILE, tw, TILE).all(axis=(1, 3))
    med = np.median(sub.transpose(0, 1, 3, 2, 4).reshape(c, th, tw, -1), axis=3)
    ty, tx = np.nonzero(full)
    n_terms = (degree + 1) * (degree + 2) // 2
    if ty.size < 3 * n_terms:
        return None
    # Coordinates in [-1, 1] over the night's frame, at tile centres.
    yc = ((ty + 0.5) * TILE / H) * 2 - 1
    xc = ((tx + 0.5) * TILE / W) * 2 - 1
    A = np.stack(_poly_terms(xc, yc, degree), axis=1)
    lum = med.mean(axis=0)[ty, tx]
    keep = np.ones(ty.size, bool)
    for _ in range(8):
        coef, *_ = np.linalg.lstsq(A[keep], lum[keep], rcond=None)
        resid = lum - A @ coef
        sig = 1.4826 * float(np.median(np.abs(resid[keep] - np.median(resid[keep])))) or 1e-12
        nxt = (resid < 1.0 * sig) & (resid > -4.0 * sig)
        if nxt.sum() < 3 * n_terms or (nxt == keep).all():
            break
        keep = nxt
    gy = (np.arange(H, dtype=np.float32) + 0.5) / H * 2 - 1
    gx = (np.arange(W, dtype=np.float32) + 0.5) / W * 2 - 1
    out = np.zeros((c, H, W), np.float32)
    for ch in range(c):
        coef, *_ = np.linalg.lstsq(A[keep], med[ch][ty, tx][keep], rcond=None)
        k = 0
        for i in range(degree + 1):
            for j in range(degree + 1 - i):
                out[ch] += np.float32(coef[k]) * np.outer(gy**j, gx**i)
                k += 1
    return out


def flatten(d: np.ndarray, lit: np.ndarray, degree: int) -> np.ndarray:
    """`d` less its smooth background, the background's mean level added back
    the same in every channel: a flat, neutral sky at the night's own level,
    with stars and nebula untouched (the model is additive and smooth)."""
    if degree < 1:
        return d
    bg = background(d, lit, degree)
    if bg is None:
        return d
    level = float(np.mean([np.median(bg[ch][lit]) for ch in range(d.shape[0])]))
    return np.where(lit, d - bg + np.float32(level), 0).astype(np.float32)


QUANTILES = (50, 70, 80, 90, 95, 98, 99.5)
MIN_STAR_BLOCKS = 8
"""Fewer star blocks than this in the shared sky and the scale comes from
matched quantiles instead."""


def _quantile_match(ours: np.ndarray, theirs: np.ndarray) -> tuple[float, float]:
    """Scale and offset taking `ours` onto `theirs` (one channel, n block
    means over the same sky): a straight line through their matched
    quantiles. Used when the shared sky holds too few stars to measure."""
    q_o = np.percentile(ours, QUANTILES)
    q_t = np.percentile(theirs, QUANTILES)
    slope, icept = np.polyfit(q_o, q_t, 1)
    a = float(np.clip(slope, 0.2, 5.0))
    return a, float(np.median(q_t - a * q_o)) if a != slope else float(icept)


def _highpass(m: np.ndarray, mask: np.ndarray, k: int = 2) -> np.ndarray:
    """Each block less the median of the (2k+1)^2 blocks round it (inside
    `mask`): stars stay, the sky and anything smooth goes."""
    x = np.pad(np.where(mask, m, np.nan), ((0, 0), (k, k), (k, k)), constant_values=np.nan)
    win = sliding_window_view(x, (2 * k + 1, 2 * k + 1), axis=(1, 2))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN windows
        local = np.nanmedian(win.reshape(*win.shape[:3], -1), axis=3)
    return m - local


def _match(
    ours: np.ndarray, theirs: np.ndarray, shared: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Per-channel scale and offset taking `ours` onto `theirs`, both (c, h, w)
    block means on the same grid, compared where `shared` is set.

    The scale comes from the stars both nights see: each block less its
    neighbours' median, so sky glow, vignetting and nebula drop out, and the
    median ratio over the brightest star blocks (picked on both nights at
    once, so neither night's noise picks them). Matched quantiles of the
    whole overlap, used before, read every difference in the two nights'
    gradients as a difference in scale: on a four-panel test with vignetting
    and a horizon glow they set star brightness up to 2.5x apart between
    panels. The offset is then the median difference over the shared sky.
    Each night's stack was scaled into [0, 1] by its own brightest pixel, so
    scales can differ several times over."""
    c = ours.shape[0]
    a = np.empty(c)
    b = np.empty(c)
    ho, ht = _highpass(ours, shared), _highpass(theirs, shared)
    for ch in range(c):
        o, t = ho[ch][shared], ht[ch][shared]
        o_all, t_all = ours[ch][shared], theirs[ch][shared]
        so = 1.4826 * float(np.nanmedian(np.abs(o))) or 1e-12
        st = 1.4826 * float(np.nanmedian(np.abs(t))) or 1e-12
        z = np.nan_to_num(o / so + t / st, nan=-np.inf)
        stars = (z >= np.percentile(z, 95)) & (o > 3 * so) & (t > 3 * st)
        if stars.sum() >= MIN_STAR_BLOCKS:
            a[ch] = float(np.clip(np.median(t[stars] / o[stars]), 0.05, 20.0))
            b[ch] = float(np.median(t_all - a[ch] * o_all))
        else:
            a[ch], b[ch] = _quantile_match(o_all, t_all)
    return a, b


def share(lay: Layout) -> float:
    """The smallest share of the union any one night covers."""
    H, W = math.ceil(lay.height / BLOCK), math.ceil(lay.width / BLOCK)
    union = np.zeros((H, W), bool)
    areas = []
    for n in lay.nights:
        y, x = n.y0 // BLOCK, n.x0 // BLOCK
        h, w = math.ceil(n.h / BLOCK), math.ceil(n.w / BLOCK)
        union[y : y + h, x : x + w] = True
        areas.append(h * w)
    return min(areas) / max(int(union.sum()), 1)


def blend(
    lay: Layout,
    out: Path,
    feather: int,
    progress=lambda f, m: None,
    flatten_degree: int = 2,
) -> list[str]:
    """Write the blended mosaic to `out`. Returns notes worth showing (a night
    that shared no sky with the others, so its level could not be matched)."""
    notes: list[str] = []
    first = _load(lay.nights[0].path)
    c = first.shape[0]
    del first
    S = np.zeros((c, lay.height, lay.width), np.float32)
    Wt = np.zeros((lay.height, lay.width), np.float32)
    Hb, Wb = lay.height // BLOCK, lay.width // BLOCK
    # Block-level running mosaic, for matching the next nights: plain block
    # means of each night, averaged with one weight per night, and only
    # blocks a night covers entirely (a partly covered block averages in its
    # no-data zeros; a weight that varies inside a block, as the feather ramp
    # does, biases star blocks; both pulled the scale 6% low).
    Sb = np.zeros((c, Hb, Wb), np.float64)
    Wbk = np.zeros((Hb, Wb), np.float64)

    # Placement order: the night with the most data first, then always the
    # one sharing the most sky with what is placed.
    lit_blocks: dict[int, tuple[int, int, np.ndarray]] = {}
    for i, n in enumerate(lay.nights):
        with fits.open(n.path, memmap=True) as hdul:
            plane = np.asarray(hdul[0].data[0] if hdul[0].data.ndim == 3 else hdul[0].data)
        lit_blocks[i] = (n.y0, n.x0, _lit_blocks(plane != 0))
    placed = np.zeros((Hb, Wb), bool)

    def overlap(i: int) -> int:
        y0, x0, lb = lit_blocks[i]
        y, x = -(-y0 // BLOCK), -(-x0 // BLOCK)
        h, w = min(lb.shape[0], Hb - y), min(lb.shape[1], Wb - x)
        return int((placed[y : y + h, x : x + w] & lb[:h, :w]).sum())

    todo = list(range(len(lay.nights)))
    order = [max(todo, key=lambda i: int(lit_blocks[i][2].sum()))]
    while len(order) < len(todo):
        y0, x0, lb = lit_blocks[order[-1]]
        y, x = -(-y0 // BLOCK), -(-x0 // BLOCK)
        h, w = min(lb.shape[0], Hb - y), min(lb.shape[1], Wb - x)
        placed[y : y + h, x : x + w] |= lb[:h, :w]
        rest = [i for i in todo if i not in order]
        order.append(max(rest, key=overlap))

    def prepared(n: Night) -> tuple[np.ndarray, np.ndarray, float]:
        """The night's data with its border dropped and its sky flattened,
        where it has data, and its sky noise (before any scaling)."""
        d = _load(n.path)
        lum = d.mean(axis=0)
        lit = _shrink(lum != 0, EDGE)
        sigma = sky_sigma(lum, lit)
        del lum
        d[:, ~lit] = 0
        return flatten(d, lit, flatten_degree), lit, sigma

    # Pass 1, on 8x8 blocks: each night's scale and offset onto the mosaic
    # so far, and its noise once scaled. The noise has to be measured in the
    # mosaic's units: a night scaled up 3x to match is 3x as noisy, and
    # weighting it by its own unscaled noise trusted it 9x too much.
    gains: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    noise: dict[int, float] = {}
    for k, i in enumerate(order):
        n = lay.nights[i]
        progress(0.5 * k / len(order), f"matching night {k + 1} of {len(order)}")
        d, lit, sigma = prepared(n)
        a, b = np.ones(c), np.zeros(c)
        # Block grid of this night on the canvas: shift so blocks align.
        dy, dx = (-n.y0) % BLOCK, (-n.x0) % BLOCK
        mine = _block_means(d[:, dy:, dx:])
        full = _lit_blocks(lit[dy:, dx:])
        by, bx = (n.y0 + dy) // BLOCK, (n.x0 + dx) // BLOCK
        h, w = min(full.shape[0], Hb - by), min(full.shape[1], Wb - bx)
        region = (slice(by, by + h), slice(bx, bx + w))
        if k > 0:
            have = Wbk[region] > 0
            shared = full[:h, :w] & have
            if shared.sum() >= MIN_SHARED_BLOCKS:
                theirs = Sb[(slice(None), *region)] / np.where(have, Wbk[region], 1)
                a, b = _match(mine[:, :h, :w], theirs, shared)
            else:
                notes.append(f"{n.path.name} shares too little sky with the others to match")
        gains[i] = (a, b)
        noise[i] = sigma * float(np.mean(a))
        wb = np.where(full[:h, :w], 1.0 / noise[i] ** 2, 0.0)
        Wbk[region] += wb
        Sb[(slice(None), *region)] += (mine[:, :h, :w] * a[:, None, None] + b[:, None, None]) * wb
        del d, lit

    # Pass 2, on pixels: the weighted mean. Each night's weight is its
    # inverse variance times a ramp from its border, and the ramp also fades
    # the noise weighting itself: from the noisiest night's level at the
    # border to the night's own at `feather` px inside. With the plain
    # product, a clean night next to one 10x as noisy (100x less weight)
    # kept nearly all the weight until its last few pixels, so a 200 px
    # feather showed as a hard line.
    w_rel = {i: (min(noise.values()) / noise[i]) ** 2 for i in noise}
    w_floor = min(w_rel.values())
    for k, i in enumerate(order):
        n = lay.nights[i]
        progress(0.5 + 0.5 * k / len(order), f"blending night {k + 1} of {len(order)}")
        d, lit, _ = prepared(n)
        a, b = gains[i]
        d = np.where(lit, d * a[:, None, None].astype(np.float32)
                     + b[:, None, None].astype(np.float32), 0)
        r = ramp(lit, feather)
        weight = r * np.exp((1 - r) * math.log(w_floor) + r * math.log(w_rel[i])).astype(np.float32)
        weight = np.where(lit, weight, 0).astype(np.float32)
        ys, xs = slice(n.y0, n.y0 + n.h), slice(n.x0, n.x0 + n.w)
        S[:, ys, xs] += d * weight
        Wt[ys, xs] += weight
        del d, weight, r

    lit = Wt > 0
    img = np.where(lit, S / np.where(lit, Wt, 1), 0).astype(np.float32)
    del S
    # As Siril's -rgb_equal and -output_norm: channel backgrounds equal, and
    # the result in [0, 1] with no-data staying 0.
    if c == 3:
        stride = max(1, int(lit.sum()) // 500_000)
        meds = [float(np.median(img[ch][lit][::stride])) for ch in range(3)]
        target = float(np.mean(meds))
        for ch in range(3):
            if meds[ch] > 0:
                img[ch] *= target / meds[ch]
    floor = float(img[:, lit].min())
    if floor < 0:
        img[:, lit] -= floor
    top = float(img.max())
    if top > 0:
        img /= top
    img[:, ~lit] = 0

    # The nights' own WCS does not carry over to the canvas reliably (see
    # layout), so the blend goes out unsolved and the combine solves it.
    header = fits.getheader(lay.nights[order[0]].path)
    wcs_keys = re.compile(
        r"^(CTYPE|CRVAL|CRPIX|CDELT|CUNIT|CD\d|PC\d|PV\d|A_|B_|AP_|BP_"
        r"|LONPOLE|LATPOLE|RADESYS|EQUINOX|WCSAXES|PLTSOLVD)"
    )
    for key in [k for k in header if wcs_keys.match(k)]:
        del header[key]
    header["STACKCNT"] = sum(int(fits.getheader(n.path).get("STACKCNT", 0)) for n in lay.nights)
    header["HISTORY"] = f"astrolab mosaic blend of {len(lay.nights)} nights, feather {feather} px"
    fits.PrimaryHDU(img if c == 3 else img[0], header=header).writeto(out, overwrite=True)
    return notes
