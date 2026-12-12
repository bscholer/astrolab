"""combine_stacks: align several stacks of one target and stack them into one image.

Input port  : images (IMAGE_FITS_LIST) - one stack per night (per session), any exposure
Output port : image  (IMAGE_FITS)      - the combined stack at out_dir/image.fit

Built for the stack-per-night template: each night is calibrated, registered, and
stacked on its own (and cached), then this node joins the nights. The sub-stacks
are plate-solved and reprojected onto the first one's grid (star matching if
plate solving fails), then stacked with additive+scale normalization and noise
weighting, so a long or 30 s night counts for more than a short or 15 s one.
Nights are matched on the sky they share (overlap normalization). When they
form a mosaic (one night covers well under the whole frame) they are blended
by nodes/basic/_mosaic.py instead: levels matched panel by panel and borders
feathered, so panels at different background levels do not leave a step at
every edge. Alignment and stacking are separate runs so the mosaic check can
look at the registered nights in between.
Rejection only runs with enough stacks to judge outliers; satellites and planes
were already rejected within each night.

The output is always plate-solved and the right way round (north up, east
left as displayed): the crop frames the picture on the sky, and that needs a
solve. One night passes through and star matching keeps the first night's
grid, so those are solved here; per-night duo stacks come out mirrored, and
Siril's solve turns them over. An image that cannot be solved fails the run
rather than going on unsolved.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Literal

import numpy as np
from astropy.io import fits
from pydantic import BaseModel, Field

from nodes._seq_runner import image_ref, quote
from nodes.base import Node
from nodes.basic import _mosaic as mosaic
from nodes.basic.starsize import fwhm_of_file, sharp_enough
from server.models import Ref, RunContext
from server.ports import PortType
from server.registry import register
from server.siril import SirilRuntime, make_progress_handler


class CombineStacksParams(BaseModel):
    weight: Literal["noise", "nbstack", "none"] = Field(
        default="noise",
        description="How much each night counts. 'noise' weights by measured background "
        "noise, which accounts for both exposure length and frame count; 'nbstack' by "
        "frame count only.",
        json_schema_extra={"ui_section": "advanced"},
    )
    soft_night_ratio: float = Field(
        default=2.5,
        ge=0.0,
        description="Leave out a night whose stars are more than this many times as wide "
        "as the sharpest night's. A soft night (poor seeing, focus drift, heavy "
        "resampling) adds little depth but blurs every star, and noise weighting "
        "trusts it because resampling smooths its noise. 0 keeps every night.",
        json_schema_extra={"ui_section": "advanced", "hash_precision": 2},
    )
    min_for_rejection: int = Field(
        default=5,
        ge=3,
        description="Use winsorized rejection across nights only with at least this "
        "many nights; fewer get a plain weighted mean.",
        json_schema_extra={"ui_section": "advanced"},
    )
    min_coverage: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="0 (default) keeps every night's whole area, the union: "
        "you frame the picture yourself, and a mosaic and single-frame nights "
        "combine onto one canvas. Above 0, trims to the area that got at least "
        "this share of the exposure (never into the strongest night's own "
        "footprint).",
        json_schema_extra={"hash_precision": 3, "ui_section": "advanced"},
    )
    overlap_norm: bool = Field(
        default=True,
        description="Match the nights' brightness on the area they share rather than "
        "over each whole image. Mosaic panels sit at different background levels "
        "(sky glow, gradients, a different night), and matching on whole images "
        "leaves a step at every panel edge. If Siril refuses (nights that do not "
        "overlap), the combine falls back to whole-image matching.",
        json_schema_extra={"ui_section": "advanced"},
    )
    feather: int = Field(
        default=200,
        ge=0,
        le=2000,
        description="For a mosaic, blend each night's border over this many pixels, "
        "so a panel fades into its neighbour instead of ending in a hard line "
        "(astrolab's own blend, nodes/basic/_mosaic.py). Nights of one field go "
        "through Siril's stack instead. 0 always uses Siril's stack.",
        json_schema_extra={"ui_section": "advanced"},
    )
    flatten_degree: int = Field(
        default=3,
        ge=0,
        le=4,
        description="For a mosaic, take each night's smooth background out before "
        "blending: a polynomial of this degree through its sky (nebula and star "
        "clusters left out of the fit). Removes the vignetting and sky glow that "
        "show as dark bands along overlaps and a step at every panel edge. "
        "Lower it if a nebula that fills a whole panel loses its faint outskirts; "
        "0 turns it off.",
        json_schema_extra={"ui_section": "advanced"},
    )
    framing: Literal["max", "min", "first"] = Field(
        default="max",
        description="Output frame: 'max' keeps the union of all nights, 'min' only the "
        "area every night covers, 'first' the first night's frame.",
        json_schema_extra={"ui_section": "advanced"},
    )


@register("combine_stacks")
class CombineStacksNode(Node[CombineStacksParams]):
    id = "combine_stacks"
    version = 11
    tier = "keep"
    uses_siril = True

    inputs = {"images": PortType.IMAGE_FITS_LIST}
    outputs = {"image": PortType.IMAGE_FITS}
    params_schema = CombineStacksParams

    @staticmethod
    def _siril(work: Path, lines: list[str], ctx: RunContext):
        return SirilRuntime().run(
            [f"cd {quote(work.resolve())}", *lines],
            working_dir=work,
            on_log=make_progress_handler(ctx),
            cancel=ctx.cancel,
        )

    def run(
        self,
        inputs: dict[str, Ref],
        params: CombineStacksParams,
        ctx: RunContext,
        out_dir: object,
    ) -> dict[str, Ref]:
        out_dir_path = Path(out_dir)  # type: ignore[arg-type]
        images: list[Ref] = inputs["images"]  # type: ignore[assignment]
        out_image = out_dir_path / "image.fit"
        if not images:
            raise RuntimeError("combine_stacks: no stacks to combine")
        images = drop_soft_nights(images, params.soft_night_ratio, ctx)
        work = out_dir_path / "_combine"
        work.mkdir(parents=True, exist_ok=True)
        if len(images) == 1:
            shutil.copyfile(images[0].path, out_image)
            ensure_solved(out_image, work, ctx)
            shutil.rmtree(work, ignore_errors=True)
            return {"image": image_ref(out_image)}

        for i, ref in enumerate(images):
            # Ends in a letter so Siril doesn't read it as frame i of a sequence.
            (work / f"in{i:04d}x.fit").symlink_to(Path(ref.path).resolve())

        rejection = "w" if len(images) >= params.min_for_rejection else "n"
        base_stack = (
            f"stack r_night rej {rejection} 3 3 -norm=addscale -output_norm -rgb_equal"
            + ("" if params.weight == "none" else f" -weight={params.weight}")
        )
        out_opt = f" -out={quote(out_image.resolve())}"
        aligners = {
            "plate solving": [
                "seqplatesolve night -nocache -force",
                f"seqapplyreg night -framing={_siril_framing(params.framing)}",
            ],
            "star matching": [
                "register night -2pass",
                f"seqapplyreg night -framing={_siril_framing(params.framing)}",
            ],
        }
        errors: list[str] = []
        done = False
        for name, align in aligners.items():
            ctx.progress(0.1, f"combine_stacks: aligning {len(images)} stacks by {name}")
            result = self._siril(work, ["link night", *align], ctx)
            if result.returncode != 0 or not list(work.glob("r_night_*.fit*")):
                errors.append(f"{name}: siril exited {result.returncode}\n{result.stdout[-2000:]}")
                _clear(work)
                continue
            lay = mosaic.layout(work)
            share = mosaic.share(lay) if lay is not None else None
            if share is not None:
                kind = "a mosaic" if share < MOSAIC_SHARE else "one field"
                ctx.progress(
                    0.6,
                    f"combine_stacks: {kind} (the smallest night covers {share:.0%} of the frame)",
                )
            if lay is not None and share is not None and share < MOSAIC_SHARE and params.feather:
                try:
                    notes = mosaic.blend(
                        lay, out_image, params.feather,
                        lambda f, m: ctx.progress(0.6 + 0.3 * f, f"combine_stacks: {m}"),
                        flatten_degree=params.flatten_degree,
                    )
                    for note in notes:
                        ctx.warn("partial", f"combine_stacks: {note}")
                    done = True
                    break
                except Exception as exc:  # fall back to Siril's stack
                    errors.append(f"{name}, mosaic blend: {type(exc).__name__}: {exc}")
                    out_image.unlink(missing_ok=True)
            # Overlap matching first, then plain: Siril may refuse overlap
            # matching (nights that share no sky), and a plain combine beats
            # no combine. Never Siril's -feather: near a night's border it
            # scaled star cores 2-5x, which StarNet turned into ringed halos.
            blend = " -maximize -overlap_norm" if params.overlap_norm else ""
            stacks = {"overlap matching": base_stack + blend + out_opt} if blend else {}
            stacks["plain"] = base_stack + out_opt
            for how, stack in stacks.items():
                ctx.progress(0.7, f"combine_stacks: stacking ({how})")
                result = self._siril(work, [stack], ctx)
                if result.returncode == 0 and out_image.exists():
                    done = True
                    break
                errors.append(
                    f"{name}, {how}: siril exited {result.returncode}\n{result.stdout[-2000:]}"
                )
                out_image.unlink(missing_ok=True)
            if done:
                break
            _clear(work)
        if not done:
            raise RuntimeError("combine_stacks: could not align the stacks\n" + "\n".join(errors))

        if params.min_coverage > 0:
            cov, top_share = footprint_coverage(work, out_image)
            # Never trim into the strongest night's own footprint: two nights
            # of similar weight framed a little apart each cover ~50%, and a
            # 0.7 cut kept only their overlap (the Rosette lost its top).
            threshold = min(params.min_coverage, 0.95 * top_share)
            kept = mask_low_coverage(out_image, threshold, cov)
            ctx.progress(0.95, f"combine_stacks: {kept:.0%} of the frame is well covered")
        # After the coverage mask: that compares against the nights' grid.
        ensure_solved(out_image, work, ctx)
        shutil.rmtree(work, ignore_errors=True)
        ctx.progress(1.0, f"combine_stacks: combined {len(images)} stacks")
        return {"image": image_ref(out_image)}


MOSAIC_SHARE = 0.85
"""Nights form a mosaic when one of them covers less than this share of the
combined frame. Dithering and a night's small framing drift stay above it."""


def _clear(work: Path) -> None:
    """Empty the work folder except the input links, for another attempt."""
    for f in work.iterdir():
        if f.name.startswith("in") and f.is_symlink():
            continue
        if f.is_dir() and not f.is_symlink():
            shutil.rmtree(f, ignore_errors=True)
        else:
            f.unlink(missing_ok=True)


def drop_soft_nights(images: list[Ref], ratio: float, ctx: RunContext) -> list[Ref]:
    """The stacks whose stars are within `ratio` of the sharpest night's."""
    if ratio <= 1 or len(images) < 2:
        return images
    widths = [fwhm_of_file(Path(ref.path)) for ref in images]
    keep = sharp_enough(widths, ratio)
    if all(keep):
        return images
    shown = ", ".join("?" if w is None else f"{w:.1f}" for w in widths)
    left = [i + 1 for i, k in enumerate(keep) if not k]
    ctx.progress(0.05, f"combine_stacks: leaving out soft night(s) {left} (star widths {shown} px)")
    return [ref for ref, k in zip(images, keep, strict=True) if k]


def _siril_framing(framing: str) -> str:
    """Siril calls the first stack's own frame 'current'; it has no 'first'."""
    return "current" if framing == "first" else framing


def solved_upright(path: Path) -> bool:
    """Plate-solved, with the sky's own parity (east left of north as
    displayed, i.e. a negative CD determinant)."""
    from nodes.basic.framing import celestial_wcs

    w = celestial_wcs(fits.getheader(path))
    return w is not None and float(np.linalg.det(w.pixel_scale_matrix)) < 0


def ensure_solved(out_image: Path, work: Path, ctx: RunContext) -> None:
    """Plate-solve `out_image` in place unless it already is, upright.

    Siril's platesolve turns a mirrored image over ("Flipping image and
    updating astrometry data"), which per-night duo stacks need.
    """
    if solved_upright(out_image):
        return
    ctx.progress(0.9, "combine_stacks: plate solving the result")
    src = work / "solve_inx.fit"
    shutil.copyfile(out_image, src)
    result = SirilRuntime().run(
        [
            f"cd {quote(work.resolve())}",
            "load solve_inx",
            "platesolve -force -nocache",
            "save solve_outx",
        ],
        working_dir=work,
        on_log=make_progress_handler(ctx),
        cancel=ctx.cancel,
    )
    solved = work / "solve_outx.fit"
    if result.returncode != 0 or not solved.exists() or not solved_upright(solved):
        raise RuntimeError(
            "combine_stacks: could not plate-solve the combined image; the "
            "framing is placed on the sky and needs a solve\n" + result.stdout[-2000:]
        )
    shutil.move(solved, out_image)


COVERAGE_BLOCK = 64
EDGE_LOW_SHARE = 0.1
"""A rectangle edge may cross this share of poorly covered blocks (a bright
star or a galaxy core reads as low coverage too)."""


def coverage_map_shape(shape: tuple[int, ...], block: int = COVERAGE_BLOCK) -> tuple[int, int]:
    return shape[0] // block, (shape[1] - 1) // block


def coverage_map(lum: np.ndarray, block: int = COVERAGE_BLOCK) -> np.ndarray:
    """Relative coverage per block, from local noise.

    A pixel stacked from fewer nights is noisier, and noise goes as one over
    the square root of the exposure behind it, so (best noise / noise)^2 is
    the share of the exposure a block got. Noise is the MAD of neighbouring
    pixel differences, which ignores gradients. Blocks with little data are NaN.
    """
    h, w = (lum.shape[0] // block) * block, ((lum.shape[1] - 1) // block) * block
    diff = lum[:h, 1 : w + 1] - lum[:h, :w]
    valid = (lum[:h, 1 : w + 1] != 0) & (lum[:h, :w] != 0)
    shape = (h // block, block, w // block, block)
    d = diff.reshape(shape).swapaxes(1, 2).reshape(h // block, w // block, -1)
    v = valid.reshape(shape).swapaxes(1, 2).reshape(h // block, w // block, -1)
    sig = np.full(d.shape[:2], np.nan, dtype=np.float32)
    for i in range(d.shape[0]):
        for j in range(d.shape[1]):
            vals = d[i, j][v[i, j]]
            if vals.size > 0.8 * block * block:
                sig[i, j] = np.median(np.abs(vals - np.median(vals))) / 0.6745
    if np.all(np.isnan(sig)):
        return sig
    ref = np.nanpercentile(sig, 10)
    return (ref / sig) ** 2


def _block_mean(m: np.ndarray, block: int = COVERAGE_BLOCK) -> np.ndarray:
    h, w = (m.shape[0] // block) * block, ((m.shape[1] - 1) // block) * block
    return m[:h, :w].reshape(h // block, block, w // block, block).mean(axis=(1, 3))


def _sky_noise(lum: np.ndarray, lit: np.ndarray) -> float:
    """Noise of the sky: neighbour differences where both pixels are among the
    darker 40% (nebula and stars excluded, they add photon noise)."""
    vals = lum[lit]
    cut = float(np.percentile(vals[:: max(1, vals.size // 200_000)], 40))
    a, b = lum[:, 1:], lum[:, :-1]
    sky = (a != 0) & (b != 0) & (a <= cut) & (b <= cut)
    diff = (a - b)[sky]
    if diff.size < 100:
        return 1.0
    diff = diff[:: max(1, diff.size // 400_000)]
    sigma = float(np.median(np.abs(diff - np.median(diff)))) / 0.6745 / np.sqrt(2)
    return sigma or 1.0


def footprint_coverage(work: Path, out_image: Path) -> tuple[np.ndarray | None, float]:
    """Coverage per block from where each registered night has data.

    Each night counts by its noise weight (1 / background variance, as the
    stack weights it), so the map is the share of the total weight behind
    each block. Unlike the noise map this is blind to the image itself:
    a bright narrowband nebula raises local noise and used to read as
    poorly covered, which trimmed the California Nebula out of its own
    frame. Also returns the strongest night's share of the total weight
    (1.0 when unknown). None when the nights are not on the output canvas.
    """
    with fits.open(out_image, memmap=False) as hdul:
        shape = hdul[0].data.shape[-2:]
    nights = sorted(work.glob("r_night_*.fit*"))
    if len(nights) < 2:
        return None, 1.0
    total = np.zeros(shape, np.float32)
    weights = 0.0
    top = 0.0
    for p in nights:
        with fits.open(p, memmap=False) as hdul:
            d = hdul[0].data
        if d is None or d.shape[-2:] != shape:
            return None, 1.0
        lum = np.nan_to_num(d.mean(axis=0) if d.ndim == 3 else d).astype(np.float32)
        lit = lum != 0
        if not lit.any():
            continue
        sigma = _sky_noise(lum, lit)
        w = 1.0 / sigma**2
        total += w * lit
        weights += w
        top = max(top, w)
    if weights == 0:
        return None, 1.0
    return _block_mean(total / weights), top / weights


def mask_low_coverage(
    out_image: Path, min_coverage: float, cov: np.ndarray | None = None
) -> float:
    """Blank the combined image outside the largest well-covered rectangle.

    The rectangle shrinks from the bounding box, emptiest edge first, until
    each edge crosses at most EDGE_LOW_SHARE of blocks below `min_coverage`.
    Inside it nothing changes, so a bright core that reads as low coverage
    is never blanked; the crop node then trims the blank border away.
    Returns the share of the frame kept.
    """
    from nodes.basic.crop import _shrink_to_data

    with fits.open(out_image, memmap=False) as hdul:
        data, header = hdul[0].data, hdul[0].header.copy()
    lum = np.nan_to_num(data.mean(axis=0) if data.ndim == 3 else data).astype(np.float32)
    if cov is None or cov.shape != coverage_map_shape(lum.shape):
        cov = coverage_map(lum)
    if cov.size == 0 or np.all(np.isnan(cov)):
        return 1.0
    good = np.nan_to_num(cov, nan=0.0) >= min_coverage
    rows, cols = np.flatnonzero(good.any(axis=1)), np.flatnonzero(good.any(axis=0))
    if rows.size == 0:
        return 1.0
    x, y = int(cols[0]), int(rows[0])
    bw, bh = int(cols[-1]) - x + 1, int(rows[-1]) - y + 1
    x, y, bw, bh = _shrink_to_data(good, x, y, bw, bh, tol=EDGE_LOW_SHARE)
    b = COVERAGE_BLOCK
    y0, y1, x0, x1 = y * b, (y + bh) * b, x * b, (x + bw) * b
    keep = np.zeros(lum.shape, dtype=bool)
    keep[y0:y1, x0:x1] = True
    data = np.where(keep, data, 0).astype(data.dtype)
    fits.PrimaryHDU(data, header=header).writeto(out_image, overwrite=True)
    return float(keep.mean())
