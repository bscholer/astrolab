"""Finishing defaults picked from what the catalog knows about a target.

A recipe is a set of parameter overrides for the stack_per_night template's
finishing nodes. Target masters start from one, and every value stays
editable on the project page.

The values come from the projects tuned by hand so far (C 20, C 34): GraXpert
background extraction and denoise on. The stretch is the image-based 'auto'
method (nodes/basic/stretch.py), which lifts the target's own faint signal
and keeps the sky between 0.08 and 0.15; the template's fixed background of
0.05 rendered faint targets nearly black.

December 2026, from the masters tuned by hand since (M 31, M 33, M 33 with
duo-band, NGC 6960, NGC 2238, IC 1396, NGC 1499, NGC 7380):

- Galaxies: StarNet on with the stars a little down and tightened (M 31
  0.85 and 0.2, M 33 0.79 and 0.29), stronger denoise (0.79 to 0.85), a
  firmer black point (0.025 to 0.06 of pixels clipped), and more color now
  that color_calibrate balances it from the stars (M 33 duo-band at 1.6,
  NGC 7380 at 1.2).
- Broadband nebulae: more color likewise.
- Duo-band nebulae: the fixed-background stretch at 0.14 with a deeper
  shadow clip (NGC 2238 and IC 1396, and C 20 in broadband), and denoise
  at full strength (NGC 2238, NGC 1499).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

NEBULA_TYPES = {
    "H II Region",
    "Emission Nebula",
    "Supernova Remnant",
    "Nebula",
    "Cluster with Nebula",
    "Planetary Nebula",
    "Reflection Nebula",
    "Dark Nebula",
}
GALAXY_TYPES = {"Galaxy", "Galaxy Pair", "Galaxy Triplet", "Galaxy Group"}
DUO_BAND = {"HAOIII", "DUO", "DUAL"}


@dataclass(frozen=True)
class Recipe:
    id: str
    label: str
    overrides: dict[str, dict[str, Any]] = field(default_factory=dict)


def is_duo(filter_name: str | None) -> bool:
    return (filter_name or "").replace("-", "").replace(" ", "").upper() in DUO_BAND


def _kind(object_type: str | None) -> str:
    if object_type in NEBULA_TYPES:
        return "nebula"
    if object_type in GALAXY_TYPES:
        return "galaxy"
    return "stars"


def recipe_for(object_type: str | None, filter_name: str | None) -> Recipe:
    kind = _kind(object_type)
    duo = is_duo(filter_name)
    base: dict[str, dict[str, Any]] = {"graxpert_bg": {"enabled": True}}
    if kind == "nebula":
        # Duo-band masters use stack_per_night_duo, which splits H-alpha and
        # OIII before debayering and has HOO on and SCNR off by default.
        if duo:
            base["graxpert_denoise"] = {"enabled": True, "strength": 1.0}
            base["stretch"] = {"target_bg": 0.14, "shadows_clip": -3.5}
            return Recipe("nebula-duo", "Emission nebula, duo-band", base)
        base["graxpert_denoise"] = {"enabled": True}
        base["stretch"] = {"method": "auto", "saturation": 1.3}
        return Recipe("nebula", "Nebula", base)
    if kind == "galaxy":
        base["graxpert_denoise"] = {"enabled": True, "strength": 0.85}
        base["auto_bp_shift"] = {"clip_fraction": 0.03}
        base["stretch"] = {"method": "auto", "saturation": 1.3}
        base["starnet_extract"] = {"enabled": True}
        base["starnet_recombine"] = {"stars": 0.85, "tighten": 0.25}
        return Recipe("galaxy", "Galaxy", base)
    base["stretch"] = {"method": "auto"}
    return Recipe("stars", "Star field or cluster", base)
