"""star_stretch: stretch a linear stars layer on its own.

Input port  : image (IMAGE_FITS) - the stars layer from starnet_extract in
              linear mode (original minus starless, before any stretch)
Output port : image (IMAGE_FITS) - stretched stars, ready to screen back in

Step ten of Naztronomy's finishing flow, after the Star Stretch script
(Seti Astro): x * 3^a / ((3^a - 1) x + 1), an MTF whose gain near zero is
3^amount. Stretching stars apart from the nebula is the point of taking
them out while linear: the nebula can take a deep GHS stretch without the
stars bloating, and the stars get just enough to show their color.

On duo-band data a star's "color" is only its H-alpha to OIII ratio, so
`saturation` defaults to 1 and the template turns it down. `remove_green`
runs SCNR on the layer for stars that come out teal.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
from pydantic import BaseModel, Field

from nodes._image_io import read_fits, write_fits
from nodes._seq_runner import image_ref
from nodes.base import Node
from server import finish_math as fm
from server.models import Ref, RunContext
from server.ports import PortType
from server.registry import register


class StarStretchParams(BaseModel):
    enabled: bool = Field(default=True, description="Off passes the layer through.")
    amount: float = Field(
        default=5.0,
        ge=0.0,
        le=8.0,
        description="Stretch strength: the faint wings are lifted 3^amount "
        "times. 5 is the Star Stretch default; lower for smaller, fainter stars.",
        json_schema_extra={"hash_precision": 2},
    )
    saturation: float = Field(
        default=1.0,
        ge=0.0,
        le=3.0,
        description="Star color: 1 as stretched, 0 white, above 1 more vivid.",
        json_schema_extra={"hash_precision": 2},
    )
    remove_green: bool = Field(
        default=False,
        description="SCNR green removal on the stars (average neutral).",
    )


@register("star_stretch")
class StarStretchNode(Node[StarStretchParams]):
    id = "star_stretch"
    version = 1
    tier = "keep"
    preview_display_ready = True

    inputs = {"image": PortType.IMAGE_FITS}
    outputs = {"image": PortType.IMAGE_FITS}
    params_schema = StarStretchParams

    def run(
        self,
        inputs: dict[str, Ref],
        params: StarStretchParams,
        ctx: RunContext,
        out_dir: object,
    ) -> dict[str, Ref]:
        out_image = Path(out_dir) / "image.fit"  # type: ignore[arg-type]
        src = inputs["image"].path
        if not params.enabled:
            shutil.copy(src, out_image)
            return {"image": image_ref(out_image, display_ready=True)}
        data, header = read_fits(src, "star_stretch")
        ctx.progress(0.3, f"star_stretch: amount {params.amount:g}")
        out = fm.star_stretch(data, params.amount, params.saturation)
        if params.remove_green:
            # SCNR keeps each pixel's brightness by scaling it back up, which
            # can lift a bright core past 1.
            out = np.clip(fm.scnr(out, 1.0), 0.0, 1.0)
        write_fits(out_image, out, header)
        ctx.progress(1.0, "star_stretch: done")
        return {"image": image_ref(out_image, display_ready=True)}
