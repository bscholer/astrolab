"""deconvolve: Richardson-Lucy deconvolution with a PSF measured from the stars.

Input ports : image (IMAGE_FITS)      - the linear image to sharpen
              psf_source (IMAGE_FITS) - optional: measure the PSF on this one
                                        instead (it needs stars; `image` may
                                        be starless)
Output port : image (IMAGE_FITS) - the sharpened image, still linear

Stands in for BlurXterminator, the second step of Naztronomy's finishing
flow. BlurX is a trained network and not something we can ship; Siril 1.4's
deconvolution is the closest open tool. `makepsf stars` fits a PSF to the
stars Siril detects, so the kernel follows this night's seeing and focus,
and `rl` runs Richardson-Lucy with Total Variation regularization, which
keeps it from turning the background noise into worms.

`-mul` (the classic multiplicative update) matters: Siril's default
gradient descent steps 0.0005 per iteration and did nothing measurable in
10-30 iterations. Measured on California (45 stars, green channel): FWHM
4.37 px -> 4.07 at 10 iterations, 3.91 at 20, background noise unchanged;
20 also stretched the already elongated stars (1.42 -> 1.48), so 10 is the
default. The PSF is left asymmetric because this mount's stars are.

It runs on linear data: the PSF only describes the optics where the light
still adds up linearly. Given a starless image and a psf_source it sharpens
only the nebula, BlurX's "sharpen nonstellar". On this scope's data neither
way paid off: RL on whole stars rang around every bright core, and on the
starless layer it turned StarNet's leftover halos into rings, so
stack_per_night_duo_starless ships with it off. If Siril finds too few stars
to build a PSF the node passes the image through with a warning rather than
failing the render.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from pydantic import BaseModel, Field

from nodes._seq_runner import image_ref, quote
from nodes.base import Node
from server.models import Ref, RunContext
from server.ports import PortType
from server.registry import register
from server.siril import SirilRuntime, make_progress_handler


class DeconvolveParams(BaseModel):
    enabled: bool = Field(
        default=False,
        description="Off passes the image through. On sharpens stars and fine "
        "structure with Richardson-Lucy and a PSF measured from the stars.",
        json_schema_extra={"agent_hint": "Turn on for tighter stars and crisper nebula edges."},
    )
    iterations: int = Field(
        default=10,
        ge=1,
        le=60,
        description="Richardson-Lucy iterations. More sharpens more and costs "
        "time; past about 20 the stars start to stretch along their tails.",
    )
    regularization: float = Field(
        default=3000.0,
        ge=100.0,
        le=100000.0,
        description="Siril's alpha for Total Variation regularization. Lower "
        "holds the background smoother (more regularization); 3000 is Siril's "
        "default.",
        json_schema_extra={"hash_precision": 0, "ui_section": "advanced"},
    )


@register("deconvolve")
class DeconvolveNode(Node[DeconvolveParams]):
    id = "deconvolve"
    version = 1
    tier = "keep"
    uses_siril = True

    inputs = {"image": PortType.IMAGE_FITS, "psf_source": PortType.IMAGE_FITS}
    optional_inputs = frozenset({"psf_source"})
    outputs = {"image": PortType.IMAGE_FITS}
    params_schema = DeconvolveParams

    def run(
        self,
        inputs: dict[str, Ref],
        params: DeconvolveParams,
        ctx: RunContext,
        out_dir: object,
    ) -> dict[str, Ref]:
        out_dir_path = Path(out_dir)  # type: ignore[arg-type]
        src = inputs["image"].path
        if not src.exists():
            raise RuntimeError(f"deconvolve: input image does not exist: {src}")
        out_image = out_dir_path / "image.fit"

        if not params.enabled:
            ctx.progress(0.5, "deconvolve: disabled - passing through")
            shutil.copy(src, out_image)
            return {"image": image_ref(out_image)}

        ctx.progress(0.1, f"deconvolve: PSF from stars, {params.iterations} RL iterations")
        psf_src = inputs["psf_source"].path if "psf_source" in inputs else src
        if not psf_src.exists():
            raise RuntimeError(f"deconvolve: psf_source does not exist: {psf_src}")
        commands = [
            f"cd {quote(out_dir_path.resolve())}",
            f"load {quote(psf_src.resolve())}",
            "makepsf stars -savepsf=psf.fit",
            f"load {quote(src.resolve())}",
            f"rl -loadpsf=psf.fit -iters={params.iterations} -mul -tv "
            f"-alpha={params.regularization:g}",
            f"save {quote(out_image.with_suffix('').name)}",
        ]
        result = SirilRuntime().run(
            commands,
            working_dir=out_dir_path,
            on_log=make_progress_handler(ctx),
            cancel=ctx.cancel,
        )
        if result.returncode != 0 or not out_image.exists():
            # Usually too few stars for a PSF (a small crop, heavy cloud).
            # Sharpening is a nicety; the render should still finish.
            ctx.warn(
                "fallback",
                "Deconvolution failed, so this step was skipped. Siril could not "
                "build a PSF, usually because it found too few stars.",
                {"stdout_tail": result.stdout[-1500:]},
            )
            shutil.copy(src, out_image)
            return {"image": image_ref(out_image)}

        ctx.progress(1.0, "deconvolve: done")
        return {"image": image_ref(out_image)}
