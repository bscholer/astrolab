"""The editor's sliders and switches, for callers that aren't the web editor.

A port of ui/src/lib/editor/controls.ts: the same ids, labels and 0-100 (or
-100..100) scales over the same pipeline params, so "contrast 25" means the
same in a chat as in the editor. Change both together; tests/test_edit_controls.py
checks that the two lists match.

A draft is a project's full override map (node id -> params), with params equal
to the template's value left out, as the server stores them.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from server.models import Template
from server.registry import lookup as registry_lookup

Draft = dict[str, dict[str, Any]]


@dataclass(frozen=True)
class Ctx:
    template: Template
    draft: Draft

    def has(self, node_id: str) -> bool:
        return any(n.id == node_id for n in self.template.nodes)

    def template_params(self, node_id: str) -> dict[str, Any]:
        """The node's own defaults with the template's values on top."""
        for spec in self.template.nodes:
            if spec.id == node_id:
                defaults = registry_lookup(spec.kind, spec.variant).params_schema()
                return {**defaults.model_dump(mode="json"), **(spec.params or {})}
        return {}

    def get(self, node_id: str, param: str) -> Any:
        own = self.draft.get(node_id) or {}
        return own[param] if param in own else self.template_params(node_id).get(param)

    def num(self, node_id: str, param: str) -> float:
        return float(self.get(node_id, param) or 0)

    def set(self, node_id: str, **values: Any) -> Ctx:
        base = self.template_params(node_id)
        node = dict(self.draft.get(node_id) or {})
        for key, value in values.items():
            if base.get(key) == value:
                node.pop(key, None)
            else:
                node[key] = value
        draft = {k: v for k, v in self.draft.items() if k != node_id}
        if node:
            draft[node_id] = node
        return Ctx(self.template, draft)


@dataclass(frozen=True)
class Control:
    id: str
    label: str
    hint: str
    live: bool
    """The quick preview can show it. The rest need a full render."""
    show: Callable[[Ctx], bool]
    read: Callable[[Ctx], float | bool]
    write: Callable[[Ctx, Any], Ctx]
    min: float | None = None
    """None for a switch."""
    max: float | None = None

    @property
    def is_switch(self) -> bool:
        return self.min is None


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _unlerp(a: float, b: float, x: float) -> float:
    return (x - a) / (b - a)


def _root(a: float, b: float, x: float) -> float:
    return 100 * math.sqrt(min(max(_unlerp(a, b, x), 0.0), 1.0))


def _hoo_on(c: Ctx) -> bool:
    return c.has("channel_map") and bool(c.get("channel_map", "enabled"))


def _stars_split(c: Ctx) -> bool:
    return bool(c.get("starnet_extract", "enabled"))


def _has_stars(c: Ctx) -> bool:
    return c.has("starnet_extract") and c.has("starnet_recombine")


def _write_stars(c: Ctx, stars: float, tighten: float) -> Ctx:
    """Stars and Tighten need StarNet; it runs only while either is in use."""
    return c.set("starnet_extract", enabled=stars < 1 or tighten > 0).set(
        "starnet_recombine", stars=round(stars, 3), tighten=round(tighten, 3)
    )


def _read_brightness(c: Ctx) -> float:
    if c.get("stretch", "method") != "autostretch":
        return 100 * _unlerp(0.15, 0.7, c.num("stretch", "auto_object"))
    return _root(0.01, 0.35, c.num("stretch", "target_bg"))


def _write_brightness(c: Ctx, v: float) -> Ctx:
    if c.get("stretch", "method") != "autostretch":
        return c.set("stretch", auto_object=round(_lerp(0.15, 0.7, v / 100), 3))
    return c.set("stretch", target_bg=round(_lerp(0.01, 0.35, (v / 100) ** 2), 3))


def _write_denoise(c: Ctx, v: float) -> Ctx:
    if v == 0:
        return c.set("graxpert_denoise", enabled=False)
    return c.set("graxpert_denoise", enabled=True, strength=round(v / 100, 2))


def _touch(param: str, label: str, hint: str, low: float) -> Control:
    """A slider over one of the last touches, stored as a fraction."""
    return Control(
        param, label, hint, True,
        show=lambda c: c.has("starnet_recombine"),
        read=lambda c: 100 * c.num("starnet_recombine", param),
        write=lambda c, v: c.set("starnet_recombine", **{param: round(v / 100, 2)}),
        min=low, max=100,
    )


def _hue(param: str, label: str, hint: str) -> Control:
    return Control(
        param, label, hint, True,
        show=_hoo_on,
        read=lambda c: c.num("channel_map", param),
        write=lambda c, v: c.set("channel_map", **{param: round(v)}),
        min=0, max=360,
    )


CONTROLS: tuple[Control, ...] = (
    Control(
        "brightness", "Brightness", "How bright the picture comes out.", True,
        show=lambda c: c.has("stretch")
        and c.get("stretch", "method") in ("autostretch", "auto", "ghs"),
        read=_read_brightness, write=_write_brightness, min=0, max=100,
    ),
    Control(
        "background", "Background",
        "How dark the sky gets: more pushes the faintest pixels to black.", True,
        show=lambda c: c.has("auto_bp_shift") and c.get("auto_bp_shift", "enabled") is not False,
        read=lambda c: _root(0.0005, 0.08, c.num("auto_bp_shift", "clip_fraction")),
        write=lambda c, v: c.set(
            "auto_bp_shift", clip_fraction=round(_lerp(0.0005, 0.08, (v / 100) ** 2), 5)
        ),
        min=0, max=100,
    ),
    _touch("contrast", "Contrast", "Darks darker and lights lighter, or the other way.", -100),
    _touch(
        "highlights", "Highlights", "Lift or hold back the bright parts of the nebula.", -100
    ),
    _touch("shadows", "Shadows", "Lift faint detail out of the dark, or deepen it.", -100),
    Control(
        "gradient", "Remove gradient",
        "Takes out light pollution and glow. Turn off if a nebula fills the frame.", False,
        show=lambda c: c.has("graxpert_bg"),
        read=lambda c: bool(c.get("graxpert_bg", "enabled")),
        write=lambda c, on: c.set("graxpert_bg", enabled=on),
    ),
    Control(
        "balance", "Ha ↔ OIII", "How much of the nebula takes the OIII color.", True,
        show=_hoo_on,
        read=lambda c: 100 * (c.num("channel_map", "oiii_strength") - 1),
        write=lambda c, v: c.set("channel_map", oiii_strength=round(1 + v / 100, 2)),
        min=-100, max=100,
    ),
    _hue(
        "ha_hue", "H-alpha color",
        "The color of hydrogen-rich nebula: 24 gold, 4 classic red.",
    ),
    _hue("oiii_hue", "OIII color", "The color of oxygen-rich nebula: 215 azure, 190 teal."),
    Control(
        "saturation", "Saturation", "50 leaves color as it is; more is more vivid.", True,
        show=lambda c: c.has("stretch"),
        read=lambda c: 50 * c.num("stretch", "saturation"),
        write=lambda c, v: c.set("stretch", saturation=round(v / 50, 2)),
        min=0, max=100,
    ),
    Control(
        "green", "Remove green cast",
        "Color cameras see too much green; this neutralises it.", True,
        show=lambda c: c.has("color_balance") and not _hoo_on(c),
        read=lambda c: c.get("color_balance", "enabled") is not False,
        write=lambda c, on: c.set("color_balance", enabled=on),
    ),
    Control(
        "stars", "Stars",
        "100 keeps the stars as shot; lower shrinks them, faint ones first.", True,
        show=_has_stars,
        read=lambda c: 100 * c.num("starnet_recombine", "stars") if _stars_split(c) else 100,
        write=lambda c, v: _write_stars(
            c, v / 100, c.num("starnet_recombine", "tighten") if _stars_split(c) else 0
        ),
        min=0, max=100,
    ),
    Control(
        "tighten", "Tighten stars", "Pulls bloated stars back to points.", True,
        show=_has_stars,
        read=lambda c: 100 * c.num("starnet_recombine", "tighten") if _stars_split(c) else 0,
        write=lambda c, v: _write_stars(
            c, c.num("starnet_recombine", "stars") if _stars_split(c) else 1, v / 100
        ),
        min=0, max=100,
    ),
    _touch("sharpen", "Sharpen", "Crisper fine structure. A little goes a long way.", 0),
    Control(
        "denoise", "Noise reduction", "GraXpert AI denoise. 40-60 is the usual range.", False,
        show=lambda c: c.has("graxpert_denoise"),
        read=lambda c: 100 * c.num("graxpert_denoise", "strength")
        if c.get("graxpert_denoise", "enabled")
        else 0,
        write=_write_denoise,
        min=0, max=100,
    ),
)
BY_ID = {c.id: c for c in CONTROLS}


def shown(ctx: Ctx) -> list[Control]:
    """The controls this project has, given its template and current settings."""
    return [c for c in CONTROLS if c.show(ctx)]


def apply(ctx: Ctx, settings: dict[str, float | bool | None]) -> Ctx:
    """The context with these controls moved. None puts one back to the recipe's value.

    Raises ValueError for a control the project does not have or a value off its scale.
    """
    available = {c.id for c in shown(ctx)}
    unknown = sorted(set(settings) - available)
    if unknown:
        raise ValueError(
            f"this project has no control {', '.join(unknown)}. "
            f"It has: {', '.join(c.id for c in shown(ctx))}"
        )
    for control in CONTROLS:
        if control.id not in settings:
            continue
        value = settings[control.id]
        if value is None:
            value = control.read(Ctx(ctx.template, {}))
        elif control.is_switch != isinstance(value, bool):
            kind = "true or false" if control.is_switch else "a number"
            raise ValueError(f"{control.id} takes {kind}")
        elif not control.is_switch and not control.min <= value <= control.max:  # type: ignore[operator]
            raise ValueError(f"{control.id} goes from {control.min:g} to {control.max:g}")
        ctx = control.write(ctx, value)
    return ctx


def patch_between(old: Draft, new: Draft) -> dict[str, dict[str, Any]]:
    """The override patch that turns `old` into `new` (None resets a param)."""
    out: dict[str, dict[str, Any]] = {}
    for node in old.keys() | new.keys():
        before, after = old.get(node, {}), new.get(node, {})
        diff: dict[str, Any] = {k: None for k in before.keys() - after.keys()}
        diff |= {k: v for k, v in after.items() if k not in before or before[k] != v}
        if diff:
            out[node] = diff
    return out
