"""color_calibrate: photometric color calibration against Gaia stars.

Input port  : image (IMAGE_FITS) - linear, plate-solved, background extracted
Output port : image (IMAGE_FITS) - the same image with calibrated white balance

The stack's colors come out of the sensor's raw response: the Bayer matrix
has twice as many green photosites, and the camera, filter, and sky each tilt
the balance. SCNR (color_balance) only pulls green down. Calibration measures
the stars in the field against their catalog colors and scales the channels
so a star looks the color it is, which also neutralizes the background.

Two Siril methods:

- SPCC (spectrophotometric) integrates each Gaia star's measured spectrum
  through the camera's sensor curve (Sony IMX678) and the filter's curve
  (the DWARF 3 Astro filter, digitized from DWARFLAB's graph). It needs Gaia's
  xp_sampled catalog, which Siril reads locally from gaia_photometric.dat or
  else fetches from Zenodo.
- PCC (photometric) matches star colors to catalog magnitudes. It runs on
  the local Gaia astrometric catalog that plate solving already installed,
  in under a second and without the network.

'auto' runs SPCC when the local xp_sampled catalog is installed and PCC
otherwise. Neither depends on an online service: both fall over for hours
at a time (Zenodo and VizieR were both down when this node was written).

A calibration that cannot run (image not plate-solved, no catalog, too few
stars) never fails the render: the image passes through and a warning says
why. Color is worth having, not worth losing a picture over.

The SPCC curves live in catalogs/spcc (see SOURCE.md there) and are linked to
where Siril reads its SPCC database before each run.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Literal

from astropy.io import fits
from pydantic import BaseModel, Field

from nodes._seq_runner import image_ref, quote
from nodes.base import Node
from nodes.basic.framing import celestial_wcs
from server.models import Ref, RunContext
from server.ports import PortType
from server.registry import register
from server.siril import SirilRuntime, make_progress_handler

SPCC_DATA = Path(__file__).resolve().parents[2] / "catalogs" / "spcc"
SENSOR = "Sony IMX678"
FILTER = "DWARF 3 Astro"


class ColorCalibrateParams(BaseModel):
    enabled: bool = Field(
        default=True,
        description="When off the node passes the input through unchanged.",
    )
    method: Literal["auto", "spcc", "pcc"] = Field(
        default="auto",
        description="'spcc' measures star spectra through the DWARF 3 sensor and "
        "filter curves (needs Gaia's spectra catalog, local or online); 'pcc' "
        "matches star colors against the local Gaia catalog. 'auto' uses SPCC "
        "when its catalog is installed locally and PCC otherwise.",
        json_schema_extra={"ui_section": "advanced"},
    )
    white_reference: Literal["Average Spiral Galaxy"] = Field(
        default="Average Spiral Galaxy",
        description="What SPCC calls white. An average spiral galaxy is Siril's "
        "default and suits most fields.",
        json_schema_extra={"ui_section": "advanced", "ui_hidden": True},
    )


def spcc_link() -> Path:
    """Where Siril reads its SPCC database (Siril 1.4)."""
    return Path.home() / ".local" / "share" / "siril-spcc-database"


def photometric_catalog() -> Path:
    """Siril's local Gaia xp_sampled catalog, which SPCC reads offline."""
    return Path.home() / ".local" / "share" / "siril" / "gaia_photometric.dat"


def astrometric_catalog() -> Path:
    return Path.home() / ".local" / "share" / "siril" / "gaia_astrometric.dat"


def ensure_spcc_data() -> bool:
    """Point Siril's SPCC database at catalogs/spcc. False if something else
    (a real directory, say a full copy of the database) is already there."""
    link = spcc_link()
    if link.is_symlink():
        if link.resolve() == SPCC_DATA:
            return True
        link.unlink()
    elif link.exists():
        return False
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(SPCC_DATA)
    return True


def plan(method: str) -> list[str]:
    """The calibrations to try, in order, given what is installed locally."""
    spcc_local = photometric_catalog().exists()
    pcc_local = astrometric_catalog().exists()
    if method == "spcc":
        return ["spcc"]
    if method == "pcc":
        return ["pcc"] if pcc_local else []
    steps = []
    if spcc_local:
        steps.append("spcc")
    if pcc_local:
        steps.append("pcc")
    return steps


def command(step: str, params: ColorCalibrateParams) -> str:
    if step == "spcc":
        catalog = " -catalog=localgaia" if photometric_catalog().exists() else ""
        return (
            f'spcc "-oscsensor={SENSOR}" "-oscfilter={FILTER}" '
            f'"-whiteref={params.white_reference}"{catalog}'
        )
    return "pcc -catalog=localgaia"


_FACTOR = re.compile(r"^log: K([012]): ([0-9.]+)", re.M)


def factors(stdout: str) -> list[float]:
    """The channel scale factors Siril reports (R, G, B)."""
    found: dict[int, float] = {}
    for k, v in _FACTOR.findall(stdout):
        found[int(k)] = float(v)
    return [found[i] for i in range(3)] if len(found) == 3 else []


@register("color_calibrate")
class ColorCalibrateNode(Node[ColorCalibrateParams]):
    id = "color_calibrate"
    version = 1
    tier = "keep"
    uses_siril = True

    inputs = {"image": PortType.IMAGE_FITS}
    outputs = {"image": PortType.IMAGE_FITS}
    params_schema = ColorCalibrateParams

    def run(
        self,
        inputs: dict[str, Ref],
        params: ColorCalibrateParams,
        ctx: RunContext,
        out_dir: object,
    ) -> dict[str, Ref]:
        out_dir_path = Path(out_dir)  # type: ignore[arg-type]
        src = inputs["image"].path
        if not src.exists():
            raise RuntimeError(f"color_calibrate: input image does not exist: {src}")
        out_image = out_dir_path / "image.fit"

        def passthrough(reason: str | None) -> dict[str, Ref]:
            if reason:
                ctx.warn("fallback", f"color_calibrate: {reason}; colors left as stacked")
            shutil.copy(src, out_image)
            ctx.progress(1.0, "color_calibrate: passed through")
            return {"image": image_ref(out_image)}

        if not params.enabled:
            return passthrough(None)
        header = fits.getheader(src)
        if int(header.get("NAXIS", 0)) != 3:
            return passthrough("the image is not color")
        if celestial_wcs(header) is None:
            return passthrough("the image is not plate-solved")
        steps = plan(params.method)
        if not steps:
            return passthrough(
                "no local Gaia catalog is installed (install it from Settings for plate solving)"
            )
        if "spcc" in steps and not ensure_spcc_data():
            steps = [s for s in steps if s != "spcc"]
            ctx.warn(
                "fallback",
                f"color_calibrate: {spcc_link()} is a directory astrolab did not make; "
                "skipping SPCC",
            )
            if not steps:
                return passthrough("SPCC was asked for and cannot run")

        save_stem = out_image.with_suffix("").name
        tried: list[str] = []
        for step in steps:
            ctx.progress(0.2, f"color_calibrate: {step.upper()}")
            result = SirilRuntime().run(
                [
                    f"cd {quote(out_dir_path.resolve())}",
                    f"load {quote(src.resolve())}",
                    command(step, params),
                    f"save {quote(save_stem)}",
                ],
                working_dir=out_dir_path,
                on_log=make_progress_handler(ctx),
                cancel=ctx.cancel,
            )
            if result.returncode == 0 and out_image.exists():
                k = factors(result.stdout)
                shown = " ".join(f"{c}={v:.3f}" for c, v in zip("RGB", k, strict=True))
                ctx.progress(1.0, f"color_calibrate: {step.upper()} done {shown}".rstrip())
                return {"image": image_ref(out_image)}
            last = [ln for ln in result.stdout.splitlines() if ln.startswith("log: ")][-3:]
            tried.append(f"{step.upper()} failed ({' / '.join(ln[5:] for ln in last)})")
            out_image.unlink(missing_ok=True)
        return passthrough("; ".join(tried))
