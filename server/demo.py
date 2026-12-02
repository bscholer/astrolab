"""Read-only mode for the public demo.

ASTROLAB_DEMO=1 turns it on. Anything that is not a plain read is refused with a 403
before it reaches a route, so a write endpoint added later is blocked without anyone
remembering to protect it. The background workers that talk to a scope, the NAS or the
network stay off too. See tests/test_demo.py, which walks every route.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from server.paths import astrolab_home

DEMO_ENV = "ASTROLAB_DEMO"
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# GET routes that start work or read outside the demo's own files. Refused in demo mode.
BLOCKED_GET_PREFIXES: tuple[str, ...] = ()

# POST routes that only render a picture and change nothing, so the editor's tiles still load.
READ_ONLY_POSTS = re.compile(r"^/api/(projects/[^/]+/quick-preview|framing/[^/]+/[^/]+(/box)?)$")

_REFUSAL = json.dumps(
    {"detail": "This is a read-only demo. Install astrolab to change things."}
).encode()


def is_demo() -> bool:
    return os.environ.get(DEMO_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


class ReadOnlyDemoMiddleware:
    """Pure ASGI, so it sees every request, including ones to mounted apps."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        refused = scope["type"] == "http" and (
            (
                scope["method"] not in READ_METHODS
                and not (scope["method"] == "POST" and READ_ONLY_POSTS.match(scope["path"]))
            )
            or scope["path"].startswith(BLOCKED_GET_PREFIXES)
        )
        if refused:
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(_REFUSAL)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": _REFUSAL})
            return
        await self.app(scope, receive, send)


def showcase(name: str, headers: dict[str, str] | None = None) -> FileResponse:
    """A picture the seed carries for the scope page, which has no scope to ask in the demo."""
    path = astrolab_home() / "showcase" / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="no picture")
    return FileResponse(
        path, media_type="image/jpeg", headers={"Cache-Control": "no-cache", **(headers or {})}
    )


DEMO_WEATHER = {
    "max_cloud_pct": 8.0,
    "mean_cloud_pct": 4.0,
    "precip_mm": 0.0,
    "snow_cm": 0.0,
    "warn": False,
    "reason": None,
}


def look(path: Path, overrides: dict, max_edge: int) -> bytes:
    """A stand-in style tile for a project whose finishing steps cannot be previewed: its
    final picture with a color shift taken from the overrides, so each tile differs."""
    import numpy as np
    from PIL import Image, ImageEnhance

    digest = hashlib.sha256(json.dumps(overrides, sort_keys=True, default=str).encode()).digest()
    shift = (digest[0] / 255 - 0.5) * 60
    img = Image.open(path).convert("RGB")
    img.thumbnail((max_edge, max_edge))
    hsv = np.asarray(img.convert("HSV")).copy()
    hsv[..., 0] = (hsv[..., 0].astype(np.int16) + int(shift / 360 * 255)) % 256
    out = Image.fromarray(hsv, "HSV").convert("RGB")
    out = ImageEnhance.Color(out).enhance(0.8 + 0.5 * digest[1] / 255)
    out = ImageEnhance.Contrast(out).enhance(0.92 + 0.2 * digest[2] / 255)
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=84)
    return buf.getvalue()
