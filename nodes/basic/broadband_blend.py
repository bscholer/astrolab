"""broadband_blend: join a night-set of broadband stacks with a night-set of duo-band stacks.

Input ports : broadband   (IMAGE_FITS) - combined broadband stack, RGB, linear
              narrowband  (IMAGE_FITS) - combined duo-band stack from narrowband_pack
                                         (red H-alpha, green and blue OIII), linear
Output port : image       (IMAGE_FITS) - RGB, linear, on the broadband stack's grid

Broadband data (the DWARF's "Astro" filter) has natural star color, the galaxy's continuum and
dust that a duo-band filter blocks. Duo-band data has the emission lines (H-alpha, OIII) at far
better contrast but white-ish stars and nothing else. This node puts the two on one picture.
Siril plate-solves the duo-band stack onto the broadband grid (same size, same pixels); then
one of two blends, both on the linear data, before the usual finishing steps:

ha_rgb    Broadband with the emission lines added on top. The stars are taken out of the
          narrowband stack first (a grey opening, the same quick split the editor preview
          uses), the sky gradient is taken off and only what stands clear of the noise is
          kept, so only the nebula is added: H-alpha to red, OIII to green and blue, both
          scaled so the H-alpha is as bright as the same nebula already is in the broadband
          red, times a strength. A nebula with no OIII adds none. Stars and galaxy keep their
          natural color.

hoo_rgb   The nebula colored as HOO from the narrowband stack (channel_map's maths), the stars
          from the broadband stack. Both are split into starless and stars first; the
          broadband stars are cut at the sky's noise (so no broadband noise rides along),
          scaled to the narrowband stars' brightness, and added to the HOO starless image.

Pure numpy apart from the alignment, so the blends are tested without Siril.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Literal

import cv2
import numpy as np
from astropy.io import fits
from pydantic import BaseModel, Field

from nodes._seq_runner import image_ref, quote
from nodes.base import Node
from nodes.basic.channel_map import hoo
from nodes.basic.narrowband_pack import MAX_SHIFT_PX, measure_shift, shift
from server import finish_math as fm
from server.models import Ref, RunContext
from server.ports import PortType
from server.registry import register
from server.siril import SirilRuntime, make_progress_handler


class BroadbandBlendParams(BaseModel):
    mode: Literal["ha_rgb", "hoo_rgb"] = Field(
        default="ha_rgb",
        description="ha_rgb adds the H-alpha and OIII nebula to the broadband color picture; "
        "hoo_rgb colors the nebula as HOO from the narrowband stack and takes the stars from "
        "the broadband stack.",
    )
    ha_strength: float = Field(
        default=0.8,
        ge=0.0,
        le=3.0,
        description="ha_rgb: how much H-alpha is added to red. 1 adds as much as the nebula's "
        "own red already has.",
    )
    oiii_strength: float = Field(
        default=0.8,
        ge=0.0,
        le=3.0,
        description="ha_rgb: how much OIII is added to green and blue. hoo_rgb: the OIII "
        "strength of the HOO color (as in the Color tab).",
    )
    star_strength: float = Field(
        default=1.0,
        ge=0.0,
        le=3.0,
        description="hoo_rgb: how bright the broadband stars are against the nebula; 1 matches "
        "their brightness to the narrowband stars'.",
    )
    star_size: float = Field(
        default=1.0,
        ge=0.5,
        le=3.0,
        description="Size of the filter that takes stars out, in star widths. Raise it for "
        "bloated stars that leave a halo behind.",
        json_schema_extra={"ui_section": "advanced"},
    )


# ---- the blends ---------------------------------------------------------------------


def _luma(x: np.ndarray) -> np.ndarray:
    return x.mean(axis=0)


def _background(c: np.ndarray, valid: np.ndarray, cell: int = 96) -> np.ndarray:
    """The slow gradient under a starless channel: a low percentile per cell, smoothed."""
    h, w = c.shape
    gh, gw = max(2, h // cell), max(2, w // cell)
    grid = np.zeros((gh, gw), np.float32)
    good = np.zeros((gh, gw), bool)
    for i in range(gh):
        for j in range(gw):
            blk = c[i * h // gh:(i + 1) * h // gh, j * w // gw:(j + 1) * w // gw]
            ok = valid[i * h // gh:(i + 1) * h // gh, j * w // gw:(j + 1) * w // gw]
            if ok.sum() > 50:
                grid[i, j] = np.percentile(blk[ok], 30)
                good[i, j] = True
    if not good.any():
        return np.zeros_like(c)
    # A cell with too little coverage takes its nearest good cell's value, not an average
    # of the whole frame: a gradient makes those very different near the rim.
    while not good.all():
        nxt, got = grid.copy(), good.copy()
        for i in range(gh):
            for j in range(gw):
                if good[i, j]:
                    continue
                near = [grid[a, b] for a in range(max(0, i - 1), min(gh, i + 2))
                        for b in range(max(0, j - 1), min(gw, j + 2)) if good[a, b]]
                if near:
                    nxt[i, j], got[i, j] = float(np.mean(near)), True
        grid, good = nxt, got
    grid = cv2.GaussianBlur(grid, (0, 0), 1.0, borderType=cv2.BORDER_REPLICATE)
    return cv2.resize(grid, (w, h), interpolation=cv2.INTER_CUBIC)


def _nebula(src: np.ndarray, cover: np.ndarray, size: float) -> np.ndarray:
    """The starless nebula of one channel: gradient out, and only where it is signal.

    Taking the sky off and clipping at zero keeps the positive half of the noise, which is
    a pedestal over the whole frame (and holes where stars were); a pixel is kept only to
    the degree its neighborhood stands clear of the noise.
    """
    sl, _ = fm.split_stars(src, size)
    valid, feather = _interior(cover)
    if not valid.any():
        return np.zeros_like(src, dtype=np.float32)
    res = sl - _background(sl, valid)
    smooth = cv2.GaussianBlur(res, (0, 0), 2.0)
    sig = 1.4826 * float(np.median(np.abs(smooth[valid] - np.median(smooth[valid]))))
    if sig <= 0:
        return np.zeros_like(src, dtype=np.float32)
    t = np.clip((smooth / sig - 1.5) / 2.0, 0.0, 1.0)
    gate = t * t * (3.0 - 2.0 * t)
    return (np.clip(res, 0.0, None) * gate * feather).astype(np.float32)


EDGE_PX = 150
FADE_PX = 250
"""Within EDGE_PX of where a stack's coverage ends the nebula is dropped, and it fades in over
the next FADE_PX: the rim of a stack of rotated nights is thin, its level falls off steeply
and more noise rides on it."""


def _interior(cover: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(pixels well inside the coverage mask, a 0..1 weight rising from the rim)."""
    # The picture's own border counts as an edge: the stack's falloff goes on past it.
    covered = np.pad(cover.astype(np.uint8), 1)
    dist = cv2.distanceTransform(covered, cv2.DIST_L2, 3)[1:-1, 1:-1]
    k = min(1.0, min(cover.shape) / 2000.0)  # the margins are sized for a DWARF frame
    edge, fade = EDGE_PX * k, FADE_PX * k
    return dist > edge, np.clip((dist - edge) / fade, 0.0, 1.0).astype(np.float32)


def _level(c: np.ndarray, cover: np.ndarray, size: float) -> float:
    """How bright the nebula is in a channel: its 99.5th percentile above the gradient."""
    sl, _ = fm.split_stars(c, size)
    valid, _ = _interior(cover)
    if not valid.any():
        return 0.0
    res = (sl - _background(sl, valid))[valid]
    return float(np.percentile(res, 99.5))


def blend_ha_rgb(
    bb: np.ndarray, nb: np.ndarray, ha_strength: float, oiii_strength: float, size: float = 1.0
) -> np.ndarray:
    """Broadband (3,H,W) with the narrowband (3,H,W: Ha, OIII, OIII) nebula added to it.

    Ha is scaled to be as bright as the nebula is in the broadband red. OIII takes the same
    scale, so it is as strong against Ha as the narrowband stack says: a nebula with no OIII
    adds none, instead of its noise being turned up to match.
    """
    out = bb.astype(np.float32).copy()
    # Nights cover somewhat different sky, so near the stack's rim H-alpha or OIII can be
    # missing; the nebula is taken only where both are there, and the broadband's own
    # coverage bounds the level it is compared with.
    cover = (nb != 0).all(axis=0)
    both = cover & (bb != 0).any(axis=0)
    ha_add = _nebula(nb[0], cover, size)
    oiii_add = _nebula(0.5 * (nb[1] + nb[2]), cover, size)
    mine, like = _level(nb[0], both, size), _level(bb[0], both, size)
    k = like / mine if mine > 0 and like > 0 else 0.0
    out[0] += ha_strength * k * ha_add
    out[1] += oiii_strength * k * oiii_add
    out[2] += oiii_strength * k * oiii_add
    out = np.where((bb != 0).any(axis=0, keepdims=True), out, 0.0)
    peak = float(out.max())
    # The added nebula can push a bright core past 1, which later steps clip; scale it back.
    return (out / peak if peak > 1.0 else out).astype(np.float32)


def _star_layer_peak(stars: np.ndarray) -> float:
    lum = _luma(stars)
    nz = lum[lum > 0]
    return float(np.percentile(nz, 99.9)) if nz.size > 100 else 0.0


def blend_hoo_rgb(
    bb: np.ndarray,
    nb: np.ndarray,
    oiii_strength: float,
    star_strength: float = 1.0,
    size: float = 1.0,
) -> np.ndarray:
    """HOO nebula from `nb`, stars from `bb`, both (3,H,W), on one grid."""
    colored = hoo(nb, oiii_strength, pixel_scale=1.0)
    nebula, nb_stars = fm.split_stars(colored, size)
    _, bb_stars = fm.split_stars(bb, size)
    # The split leaves the broadband sky's noise in the stars layer (the opening sits about a
    # sigma under the sky, so the residual is about a sigma of it); cut it at three times its
    # median so only stars come along.
    lum = _luma(bb_stars)
    nz = lum[lum > 0]
    if nz.size:
        floor = 3.0 * float(np.median(nz))
        bb_stars = np.clip(bb_stars - floor, 0.0, None)
    ref, mine = _star_layer_peak(nb_stars), _star_layer_peak(bb_stars)
    scale = ref / mine if ref > 0 and mine > 0 else 1.0
    out = nebula + star_strength * scale * bb_stars
    valid = (bb != 0).any(axis=0) & (nb != 0).any(axis=0)
    return np.where(valid[None], np.clip(out, 0.0, 1.0), 0.0).astype(np.float32)


def blend(
    bb: np.ndarray, nb: np.ndarray, p: BroadbandBlendParams
) -> np.ndarray:
    if p.mode == "hoo_rgb":
        return blend_hoo_rgb(bb, nb, p.oiii_strength, p.star_strength, p.star_size)
    return blend_ha_rgb(bb, nb, p.ha_strength, p.oiii_strength, p.star_size)


# ---- the node -----------------------------------------------------------------------


def _read(path: Path) -> tuple[np.ndarray, fits.Header]:
    with fits.open(path, memmap=False) as hdul:
        data, header = hdul[0].data, hdul[0].header.copy()
    if data is None or data.ndim != 3 or data.shape[0] != 3:
        raise RuntimeError(f"broadband_blend: {path.name} is not an RGB image")
    return np.asarray(data, dtype=np.float32), header


@register("broadband_blend")
class BroadbandBlendNode(Node[BroadbandBlendParams]):
    id = "broadband_blend"
    version = 2
    tier = "keep"
    uses_siril = True

    inputs = {"broadband": PortType.IMAGE_FITS, "narrowband": PortType.IMAGE_FITS}
    outputs = {"image": PortType.IMAGE_FITS}
    params_schema = BroadbandBlendParams

    def run(
        self,
        inputs: dict[str, Ref],
        params: BroadbandBlendParams,
        ctx: RunContext,
        out_dir: object,
    ) -> dict[str, Ref]:
        out_dir_path = Path(out_dir)  # type: ignore[arg-type]
        out_image = out_dir_path / "image.fit"
        work = out_dir_path / "_pair"
        work.mkdir(parents=True, exist_ok=True)
        # Ends in a letter so Siril doesn't read it as frame i of a sequence. The broadband
        # stack is first, and `current` framing puts both on its grid.
        (work / "in0001x.fit").symlink_to(Path(inputs["broadband"].path).resolve())
        (work / "in0002x.fit").symlink_to(Path(inputs["narrowband"].path).resolve())
        ctx.progress(0.05, "broadband_blend: aligning the duo-band stack onto the broadband one")
        result = SirilRuntime().run(
            [
                f"cd {quote(work.resolve())}",
                "link pair",
                "seqplatesolve pair -nocache -force",
                "seqapplyreg pair -framing=current",
            ],
            working_dir=work,
            on_log=make_progress_handler(ctx, low=0.05, high=0.4),
            cancel=ctx.cancel,
        )
        reg = sorted(work.glob("r_pair_*.fit"))
        if result.returncode != 0 or len(reg) != 2:
            raise RuntimeError(
                "broadband_blend: could not align the stacks\n" + result.stdout[-2000:]
            )
        bb, header = _read(reg[0])
        nb, _ = _read(reg[1])
        if bb.shape != nb.shape:
            raise RuntimeError(f"broadband_blend: grids differ, {bb.shape} against {nb.shape}")
        # Siril puts them within a pixel or so; measure what is left on the stars.
        dy, dx = measure_shift(bb[1], nb[1])
        if max(abs(dy), abs(dx)) <= MAX_SHIFT_PX and max(abs(dy), abs(dx)) > 0.05:
            nb = np.stack([shift(c, dy, dx) for c in nb])
        ctx.progress(0.5, f"broadband_blend: {params.mode}, {dx:+.2f}, {dy:+.2f} px off")
        out = blend(bb, nb, params)
        fits.PrimaryHDU(out, header=header).writeto(out_image, overwrite=True)
        shutil.rmtree(work, ignore_errors=True)
        ctx.progress(1.0, "broadband_blend: done")
        return {"image": image_ref(out_image)}

