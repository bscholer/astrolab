"""Read-only mode for the public demo.

ASTROLAB_DEMO=1 turns it on. Anything that is not a plain read is refused with a 403
before it reaches a route, so a write endpoint added later is blocked without anyone
remembering to protect it. The background workers that talk to a scope, the NAS or the
network stay off too. See tests/test_demo.py, which walks every route.
"""

from __future__ import annotations

import json
import os

from starlette.types import ASGIApp, Receive, Scope, Send

DEMO_ENV = "ASTROLAB_DEMO"
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# GET routes that start work or read outside the demo's own files. Refused in demo mode.
BLOCKED_GET_PREFIXES: tuple[str, ...] = ()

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
        if scope["type"] == "http" and (
            scope["method"] not in READ_METHODS or scope["path"].startswith(BLOCKED_GET_PREFIXES)
        ):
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
