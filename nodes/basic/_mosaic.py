"""Blend registered nights into a mosaic: matched levels, feathered borders.

Siril's `stack -feather` was tried first. Near any night's frame border it
scaled star cores by 2 to 5 times (with rejection or without), and StarNet
turned those into ringed halos (M 31, six nights). Without feathering, the
panels of a mosaic kept a visible step at every edge (IC 1805, four panels).
So the mosaic case is blended here, where the arithmetic is plain:

- Layout: after Siril's `seqapplyreg -framing=max`, each registered night is
  written at its own size; Siril's sequence file holds the shift that places
  it on the shared canvas (what `stack -maximize` uses).
- Levels: nights are added one at a time, each next the one sharing the most
  sky with what is already placed. It is matched to the mosaic so far over
  the sky they share: median and spread of 8x8 block means, per channel, so
  both sides are measured on the same stars and nebula.
- Weights: each night counts by its noise (1 / sky variance) times a ramp
  that rises from 0 at its border to 1 at `feather` pixels inside. The
  result is the weighted mean with the weights summed per pixel, so a star
  near a border keeps its brightness: only the mix of nights changes.

There is no rejection across nights here: each night's stack already
rejected satellites and planes among its own frames.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from astropy.io import fits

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


QUANTILES = (50, 70, 80, 90, 95, 98, 99.5)


def _match(ours: np.ndarray, theirs: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per-channel scale and offset taking `ours` onto `theirs`, both (c, n)
    block means over the same sky: a straight line through their matched
    quantiles. The upper quantiles are stars and nebula, seen by both, so
    the scale follows the signal rather than either night's noise. (A
    spread of the middle 68% read mostly noise over sky-only overlaps and
    left star brightness 30% apart between regions on M 31.) Each night's
    stack was scaled into [0, 1] by its own brightest pixel, so scales can
    differ several times over."""
    q_o = np.percentile(ours, QUANTILES, axis=1)
    q_t = np.percentile(theirs, QUANTILES, axis=1)
    a = np.empty(ours.shape[0])
    b = np.empty(ours.shape[0])
    for ch in range(ours.shape[0]):
        slope, icept = np.polyfit(q_o[:, ch], q_t[:, ch], 1)
        a[ch] = np.clip(slope, 0.2, 5.0)
        b[ch] = float(np.median(q_t[:, ch] - a[ch] * q_o[:, ch])) if a[ch] != slope else icept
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


def blend(lay: Layout, out: Path, feather: int, progress=lambda f, m: None) -> list[str]:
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
    # means of each night, averaged with one weight per block, and only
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

    for k, i in enumerate(order):
        n = lay.nights[i]
        progress(k / len(order), f"blending night {k + 1} of {len(order)}")
        d = _load(n.path)
        lum = d.mean(axis=0)
        lit = _shrink(lum != 0, EDGE)
        d[:, ~lit] = 0
        weight = ramp(lit, feather) / sky_sigma(lum, lit) ** 2
        if k > 0:
            # Block grid of this night on the canvas: shift so blocks align.
            dy, dx = (-n.y0) % BLOCK, (-n.x0) % BLOCK
            sub = d[:, dy:, dx:]
            mine = _block_means(sub)
            ok = _lit_blocks(lit[dy:, dx:])
            by, bx = (n.y0 + dy) // BLOCK, (n.x0 + dx) // BLOCK
            h, w = min(ok.shape[0], Hb - by), min(ok.shape[1], Wb - bx)
            region = (slice(by, by + h), slice(bx, bx + w))
            have = Wbk[region] > 0
            shared = ok[:h, :w] & have
            if shared.sum() >= MIN_SHARED_BLOCKS:
                theirs = (Sb[(slice(None), *region)] / np.where(have, Wbk[region], 1))[:, shared]
                a, b = _match(mine[:, :h, :w][:, shared], theirs)
                d = np.where(lit, d * a[:, None, None].astype(np.float32)
                             + b[:, None, None].astype(np.float32), 0)
            else:
                notes.append(f"{n.path.name} shares too little sky with the others to match")
        ys, xs = slice(n.y0, n.y0 + n.h), slice(n.x0, n.x0 + n.w)
        S[:, ys, xs] += d * weight
        Wt[ys, xs] += weight
        dy, dx = (-n.y0) % BLOCK, (-n.x0) % BLOCK
        full = _lit_blocks(lit[dy:, dx:])
        means = _block_means(d[:, dy:, dx:])
        wsub = weight[dy:, dx:]
        bh, bw = full.shape
        wb = wsub[: bh * BLOCK, : bw * BLOCK].reshape(bh, BLOCK, bw, BLOCK).mean(axis=(1, 3))
        wb = np.where(full, wb, 0)
        by, bx = (n.y0 + dy) // BLOCK, (n.x0 + dx) // BLOCK
        h, w = min(bh, Hb - by), min(bw, Wb - bx)
        Wbk[by : by + h, bx : bx + w] += wb[:h, :w]
        Sb[:, by : by + h, bx : bx + w] += means[:, :h, :w] * wb[:h, :w]
        del d, weight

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
