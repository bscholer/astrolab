"""curves: a tone curve on stretched data (black point, contrast, shadows, highlights).

Input port  : image (IMAGE_FITS) - stretched, in [0, 1]
Output port : image (IMAGE_FITS)

Naztronomy's finishing flow runs Curves twice: once right after the GHS
stretch to set the sky and contrast, and once after noise reduction to put
back the punch denoising takes out. Same node, two places in the template.

The curve works on luminance and scales each pixel's color with it, so it
does not shift hues. Pure numpy (server/finish_math.py).
"""

from __future__ import annotations

import shutil
from pathlib import Path

from pydantic import BaseModel, Field

from nodes._image_io import read_fits, write_fits
from nodes._seq_runner import image_ref
from nodes.base import Node
from server import finish_math as fm
from server.models import Ref, RunContext
from server.ports import PortType
from server.registry import register


class CurvesParams(BaseModel):
    enabled: bool = Field(default=True, description="Off passes the image through.")
    black: float = Field(
        default=0.0,
        ge=0.0,
        le=0.3,
        description="Clip the faintest part of the range to black and rescale the "
        "rest. 0.02-0.05 darkens a grey sky without losing faint nebula.",
        json_schema_extra={"hash_precision": 3},
    )
    contrast: float = Field(
        default=0.0, ge=-1.0, le=1.0,
        description="S-curve around middle grey; negative flattens.",
        json_schema_extra={"hash_precision": 3},
    )
    shadows: float = Field(
        default=0.0, ge=-1.0, le=1.0,
        description="Lift (positive) or deepen (negative) the dark parts.",
        json_schema_extra={"hash_precision": 3},
    )
    highlights: float = Field(
        default=0.0, ge=-1.0, le=1.0,
        description="Lift (positive) or hold back (negative) the bright parts.",
        json_schema_extra={"hash_precision": 3},
    )


@register("curves")
class CurvesNode(Node[CurvesParams]):
    id = "curves"
    version = 1
    tier = "keep"
    preview_display_ready = True

    inputs = {"image": PortType.IMAGE_FITS}
    outputs = {"image": PortType.IMAGE_FITS}
    params_schema = CurvesParams

    def run(
        self,
        inputs: dict[str, Ref],
        params: CurvesParams,
        ctx: RunContext,
        out_dir: object,
    ) -> dict[str, Ref]:
        out_image = Path(out_dir) / "image.fit"  # type: ignore[arg-type]
        src = inputs["image"].path
        if not params.enabled:
            shutil.copy(src, out_image)
            return {"image": image_ref(out_image, display_ready=True)}
        data, header = read_fits(src, "curves")
        ctx.progress(0.3, "curves: applying")
        out = fm.curves(data, params.black, params.contrast, params.shadows, params.highlights)
        write_fits(out_image, out, header)
        ctx.progress(1.0, "curves: done")
        return {"image": image_ref(out_image, display_ready=True)}
