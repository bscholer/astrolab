"""Where on the sky each session's frames landed, and which sessions overlap.

A session's footprint is the box its frames cover: centred on the position
the scope was sent to (the RA/DEC the scope writes in every frame), and as
large as the frame, from the focal length, pixel size and image size in the
headers. Plate solves of the stacks show the DWARF 3 frames come out north
up with the long side east-west, within a few degrees, so the box is aligned
with RA and Dec.

Masters group sessions by overlap rather than by target name: a mosaic panel
that covers part of the Heart Nebula belongs in the Heart's stack, and a
panel between the Heart and the Soul joins both into one image.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import statistics
from dataclasses import dataclass

from server.catalog.filter_aliases import canonicalize
from server.recipes import is_duo

# DWARF 3 tele: 3856 x 2180 px of 2 um behind 150 mm.
TELE_W_DEG = 2.95
TELE_H_DEG = 1.67
MIN_OVERLAP = 0.1
"""Two frames must share at least this share of their extent along each axis
to count as overlapping, enough for the combine to plate solve them onto one
grid and match their backgrounds."""
PANEL_MARK = " panel "
"""Separates a mosaic's name from the panel number in a panel's target name.
The scope puts the name in folder and file names, split by underscores, so
panel names stay plain ASCII without '/' or '_'."""


@dataclass(frozen=True)
class Footprint:
    ra_deg: float
    dec_deg: float
    width_deg: float
    """East-west extent."""
    height_deg: float
    """North-south extent."""


def _frame_size_deg(headers: dict) -> tuple[float, float] | None:
    try:
        focal = float(headers["FOCALLEN"])
        px = float(headers.get("XPIXSZ") or headers["YPIXSZ"])
        n1, n2 = int(headers["NAXIS1"]), int(headers["NAXIS2"])
        binning = int(headers.get("XBINNING") or 1)
    except (KeyError, TypeError, ValueError):
        return None
    if focal <= 0 or px <= 0 or n1 <= 0 or n2 <= 0:
        return None
    # Frames saved binned still report the unbinned pixel size.
    scale = math.degrees(px * binning / 1000 / focal)
    if n1 * scale > 20:  # the wide camera or a bad header; not ours to box
        return None
    return n1 * scale, n2 * scale


def footprints(conn: sqlite3.Connection) -> dict[int, Footprint]:
    """Footprint of every session whose frames carry a position."""
    positions: dict[int, list[tuple[float, float]]] = {}
    first_frame: dict[int, int] = {}
    for sid, fid, ra, dec in conn.execute(
        """
        SELECT sf.session_id, f.id, f.ra, f.dec
        FROM session_frames sf JOIN frames f ON f.id = sf.frame_id
        WHERE f.image_type = 'LIGHT'
        """
    ):
        first_frame.setdefault(sid, fid)
        # Frames of the Moon and planets carry 0, 0.
        if ra is None or dec is None or (ra == 0 and dec == 0):
            continue
        positions.setdefault(sid, []).append((float(ra), float(dec)))
    sizes: dict[int, tuple[float, float]] = {}
    ids = [first_frame[s] for s in positions]
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        marks = ",".join("?" * len(chunk))
        for fid, raw in conn.execute(
            f"SELECT id, fits_headers FROM frames WHERE id IN ({marks})", chunk
        ):
            try:
                headers = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                headers = {}
            size = _frame_size_deg(headers) if isinstance(headers, dict) else None
            if size:
                sizes[fid] = size
    out: dict[int, Footprint] = {}
    for sid, pts in positions.items():
        ra = _median_ra([p[0] for p in pts])
        dec = statistics.median(p[1] for p in pts)
        w, h = sizes.get(first_frame[sid], (TELE_W_DEG, TELE_H_DEG))
        out[sid] = Footprint(ra, dec, w, h)
    return out


def _median_ra(ras: list[float]) -> float:
    """Median RA that survives the 0/360 wrap."""
    ref = ras[0]
    offsets = [((r - ref + 180) % 360) - 180 for r in ras]
    return (ref + statistics.median(offsets)) % 360


def offset_deg(a: Footprint, b: Footprint) -> tuple[float, float]:
    """East-west and north-south distance from a to b, in degrees on the sky."""
    dra = ((b.ra_deg - a.ra_deg + 180) % 360) - 180
    mid = math.radians((a.dec_deg + b.dec_deg) / 2)
    return dra * math.cos(mid), b.dec_deg - a.dec_deg


def overlaps(a: Footprint, b: Footprint, min_share: float = MIN_OVERLAP) -> bool:
    """True when the two boxes share at least `min_share` of their extent on both axes."""
    if abs(a.dec_deg - b.dec_deg) > 30:
        return False
    dx, dy = offset_deg(a, b)
    return abs(dx) <= (1 - min_share) * (a.width_deg + b.width_deg) / 2 and abs(dy) <= (
        1 - min_share
    ) * (a.height_deg + b.height_deg) / 2


def contains(f: Footprint, ra_deg: float, dec_deg: float) -> bool:
    """True when the point falls inside the box."""
    if abs(f.dec_deg - dec_deg) > f.height_deg:
        return False
    dx, dy = offset_deg(f, Footprint(ra_deg, dec_deg, 0.0, 0.0))
    return abs(dx) <= f.width_deg / 2 and abs(dy) <= f.height_deg / 2


def filter_kind(name: str | None) -> str | None:
    """One name per physical filter, whichever vocabulary wrote it: the plan
    says 'duo', lights say 'Duo' (stored as 'HaOIII'), file names 'Duo-Band'.
    Broadband filters keep their own name in lower case ('astro', 'vis')."""
    canonical = canonicalize(name)
    if canonical is None:
        return None
    return "duo" if is_duo(canonical) else canonical.lower()


@dataclass(frozen=True)
class ShotSession:
    footprint: Footprint | None
    """None when the frames carry no position."""
    target: str
    usable_s: float
    """Good and rescued frames times the exposure, the curator's rule."""
    filter: str | None = None
    """The session's filter_kind."""
    rejected_s: float = 0.0
    """Frames the scope saved as failed and triage hasn't rescued."""
    usable_since_s: float = 0.0
    """Usable seconds of frames that reached disk at or after `since`."""


def shot_sessions(conn: sqlite3.Connection, since: float | None = None) -> list[ShotSession]:
    """What the library holds, session by session: the one record of time on
    the sky. Sessions the curator scrapped are gone; sessions it hasn't judged
    yet count, as their good frames are on disk. `since` (epoch seconds) also
    counts the usable time of frames copied in from then on, so the scheduler
    can tell its own tally of tonight from what the mirror has delivered."""
    feet = footprints(conn)
    meta: dict[int, tuple[str, str | None, float]] = {}
    for sid, target, filt, exptime in conn.execute(
        """
        SELECT s.id, t.name, s.filter, s.exptime
        FROM sessions s
        JOIN targets t ON t.id = s.target_id
        LEFT JOIN session_verdicts v ON v.session_id = s.id
        WHERE v.verdict IS NULL OR v.verdict = 'keep'
        """
    ):
        meta[sid] = (target, filter_kind(filt), float(exptime or 0.0))
    good: dict[int, int] = {}
    bad: dict[int, int] = {}
    fresh: dict[int, int] = {}
    for sid, quality, rescued, mtime in conn.execute(
        """
        SELECT sf.session_id, f.quality, f.rescued, f.mtime
        FROM session_frames sf JOIN frames f ON f.id = sf.frame_id
        WHERE f.image_type = 'LIGHT'
        """
    ):
        if sid not in meta:
            continue
        if quality != "failed" or rescued == 1:
            good[sid] = good.get(sid, 0) + 1
            if since is not None and (mtime or 0.0) >= since:
                fresh[sid] = fresh.get(sid, 0) + 1
        else:
            bad[sid] = bad.get(sid, 0) + 1
    out = []
    for sid, (target, filt, exptime) in meta.items():
        if not exptime or (sid not in good and sid not in bad):
            continue
        out.append(
            ShotSession(
                feet.get(sid),
                target,
                good.get(sid, 0) * exptime,
                filt,
                bad.get(sid, 0) * exptime,
                fresh.get(sid, 0) * exptime,
            )
        )
    return out


def shot_at(
    sessions: list[ShotSession],
    ra_deg: float,
    dec_deg: float,
    skip_target: str | None = None,
    filter_name: str | None = None,
) -> float:
    """Usable seconds of every session whose frames cover this point, whatever
    target they were shot under: a Heart and Soul mosaic panel counts for the
    Heart if it covers the Heart. `skip_target` leaves out one target's own
    sessions, for callers that count those another way. With `filter_name`,
    only sessions through that filter count: astro nights don't fill a
    duo-band goal, since they can't stack with it."""
    kind = filter_kind(filter_name) if filter_name else None
    return sum(
        s.usable_s
        for s in sessions
        if s.target != skip_target
        and s.footprint is not None
        and (kind is None or s.filter == kind)
        and contains(s.footprint, ra_deg, dec_deg)
    )


@dataclass(frozen=True)
class TargetTime:
    usable_s: float
    """Its own sessions plus other sessions covering it, through its filter."""
    usable_since_s: float
    """The part of its own sessions' usable time that reached disk since `since`."""
    rejected_s: float
    """Its own sessions' frames the scope rejected and triage didn't rescue."""


def target_time(
    sessions: list[ShotSession], name: str, ra_deg: float, dec_deg: float, filter_name: str | None
) -> TargetTime:
    """A plan target's time in the library: what goals, the plan and the
    scheduler's choice of target all go by."""
    kind = filter_kind(filter_name) if filter_name else None
    own = [s for s in sessions if s.target == name and (kind is None or s.filter == kind)]
    return TargetTime(
        sum(s.usable_s for s in own)
        + shot_at(sessions, ra_deg, dec_deg, skip_target=name, filter_name=filter_name),
        sum(s.usable_since_s for s in own),
        sum(s.rejected_s for s in own),
    )


def base_name(target: str) -> str:
    """The mosaic's name for a panel target, or the name itself."""
    return target.split(PANEL_MARK, 1)[0]


_PANEL_RE = re.compile(r"^(.+) panel (\d+) of (\d+)$")


def parse_panel(target: str | None) -> tuple[str, int, int] | None:
    """(mosaic, index, count) for a panel target named by panel_name, else None."""
    m = _PANEL_RE.match((target or "").strip())
    if m is None:
        return None
    return m.group(1), int(m.group(2)), int(m.group(3))


def safe_name(name: str) -> str:
    """A name the scope can put in a folder name: ASCII letters, digits, spaces and + . -"""
    cleaned = re.sub(r"[^A-Za-z0-9 +.\-]+", " ", name)
    return " ".join(cleaned.split())


def panel_name(mosaic: str, index: int, count: int) -> str:
    return f"{safe_name(mosaic)}{PANEL_MARK}{index} of {count}"


@dataclass(frozen=True)
class Panel:
    index: int
    ra_deg: float
    dec_deg: float


def plan_mosaic(
    ra_deg: float,
    dec_deg: float,
    cols: int,
    rows: int,
    overlap: float = 0.2,
    frame_w_deg: float = TELE_W_DEG,
    frame_h_deg: float = TELE_H_DEG,
) -> list[Panel]:
    """Panel centres of a cols x rows grid around a centre, row by row from the
    north-east corner. Neighbours share `overlap` of the frame.

    The frames come out north up, so the grid follows RA and Dec: each row
    keeps one declination and its columns step by the frame width at that
    declination."""
    if cols < 1 or rows < 1:
        raise ValueError("a mosaic needs at least one row and one column")
    if not 0 <= overlap < 0.9:
        raise ValueError("overlap must be in 0..0.9")
    step_x = frame_w_deg * (1 - overlap)
    step_y = frame_h_deg * (1 - overlap)
    top = dec_deg + (rows - 1) / 2 * step_y
    if abs(top) > 89 or abs(dec_deg - (rows - 1) / 2 * step_y) > 89:
        raise ValueError("the mosaic reaches the pole")
    panels = []
    for r in range(rows):
        dec = top - r * step_y
        per_deg = 1 / max(math.cos(math.radians(dec)), 1e-6)
        for c in range(cols):
            # Column 0 is the eastern edge: east is higher RA.
            ra = (ra_deg + ((cols - 1) / 2 - c) * step_x * per_deg) % 360
            panels.append(Panel(r * cols + c + 1, ra, dec))
    return panels
