"""selective_color: saturation and brightness by hue (reds, yellows, ... magentas).

Input port  : image (IMAGE_FITS) - stretched, in [0, 1]
Output port : image (IMAGE_FITS)

Step seven of Naztronomy's finishing flow. On a HOO picture it is how the
OIII gets its own push: raise cyans and blues without making the H-alpha
gold any louder, or calm the reds where hydrogen dominates.

Six bands centred every 60 degrees (red at 0) blend into each other, so a
hue between two bands gets a mix of both settings. Grey pixels (sky, white
stars) have no hue and are left alone. Pure numpy (server/finish_math.py).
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


def _sat(band: str) -> float:
    return Field(
        default=1.0, ge=0.0, le=3.0,
        description=f"Saturation of the {band}: 1 unchanged, 0 grey, 2 twice as vivid.",
        json_schema_extra={"hash_precision": 2},
    )


def _light(band: str) -> float:
    return Field(
        default=1.0, ge=0.3, le=2.0,
        description=f"Brightness of the {band}: 1 unchanged.",
        json_schema_extra={"hash_precision": 2, "ui_section": "advanced"},
    )


class SelectiveColorParams(BaseModel):
    enabled: bool = Field(default=True, description="Off passes the image through.")
    reds: float = _sat("reds")
    yellows: float = _sat("yellows (and the gold of HOO H-alpha)")
    greens: float = _sat("greens")
    cyans: float = _sat("cyans (teal OIII)")
    blues: float = _sat("blues (azure OIII)")
    magentas: float = _sat("magentas")
    reds_light: float = _light("reds")
    yellows_light: float = _light("yellows")
    greens_light: float = _light("greens")
    cyans_light: float = _light("cyans")
    blues_light: float = _light("blues")
    magentas_light: float = _light("magentas")


@register("selective_color")
class SelectiveColorNode(Node[SelectiveColorParams]):
    id = "selective_color"
    version = 1
    tier = "keep"
    preview_display_ready = True

    inputs = {"image": PortType.IMAGE_FITS}
    outputs = {"image": PortType.IMAGE_FITS}
    params_schema = SelectiveColorParams

    def run(
        self,
        inputs: dict[str, Ref],
        params: SelectiveColorParams,
        ctx: RunContext,
        out_dir: object,
    ) -> dict[str, Ref]:
        out_image = Path(out_dir) / "image.fit"  # type: ignore[arg-type]
        src = inputs["image"].path
        if not params.enabled:
            shutil.copy(src, out_image)
            return {"image": image_ref(out_image, display_ready=True)}
        data, header = read_fits(src, "selective_color")
        ctx.progress(0.3, "selective_color: adjusting hue bands")
        sat = {b: getattr(params, b) for b in fm.HUE_BANDS}
        light = {b: getattr(params, f"{b}_light") for b in fm.HUE_BANDS}
        write_fits(out_image, fm.selective_color(data, sat, light), header)
        ctx.progress(1.0, "selective_color: done")
        return {"image": image_ref(out_image, display_ready=True)}
