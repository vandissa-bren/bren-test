"""
venue_cancels.py  --  13 Dec 2026

How often each venue cancels its own sessions, from pbp_lessons (every lesson
of every programme, read daily from the programme pages since 13 Dec 2026).

PlayByPoint rarely marks a cancelled lesson (deleted_at: 1 of 7,659 on the
first read); it mostly just drops it from the programme's page. So a lesson
counts as cancelled by the venue when either
  - it carries deleted_at or enrollment_cancelled_at, or
  - it VANISHED: its programme's page was read again at least READ_GAP later
    without it, while the lesson was still upcoming at its last sighting.
Pages list lessons from months back, so a lesson that has merely happened is
still listed; one that's gone was removed. A lesson moved to another day
reads as one cancelled and one new.

Only lessons dated from the day after reading began count (before that a
removal can't be seen), and only up to the latest read. Venue and session
counts, never people.
"""
from __future__ import annotations

import pandas as pd

READ_GAP = pd.Timedelta(hours=12)
MIN_LESSONS = 10          # a venue's rate is shown from this many lessons


def flag(lessons: pd.DataFrame) -> pd.DataFrame:
    """lessons (the lessons export) with a `cancelled` column and `how`."""
    if lessons is None or lessons.empty:
        return pd.DataFrame()
    x = lessons.copy()
    for c in ("read_at", "first_read", "deleted_at", "enrollment_cancelled_at"):
        x[c] = pd.to_datetime(x[c], utc=True, errors="coerce", format="mixed") if c in x else pd.NaT
    x["lesson_date"] = pd.to_datetime(x["lesson_date"], errors="coerce").dt.date
    last_prog = x.groupby("program_slug")["read_at"].transform("max")
    read_day = x["read_at"].dt.tz_convert("Australia/Melbourne").dt.date
    marked = x["deleted_at"].notna() | x["enrollment_cancelled_at"].notna()
    vanished = (x["read_at"] < last_prog - READ_GAP) & (x["lesson_date"] > read_day)
    x["cancelled"] = marked | vanished
    x["how"] = [("marked" if m else "vanished") if c else None for c, m in zip(x["cancelled"], marked)]
    return x


def build(lessons: pd.DataFrame, vmap: dict, kind_of=None) -> dict | None:
    """{since, to, lessons, cancelled, pct, venues: [...], kinds: [...]}.
    kind_of: session_key -> kind (from the sessions), for the by-kind split."""
    x = flag(lessons)
    if x.empty:
        return None
    since = (x["first_read"].min().tz_convert("Australia/Melbourne") + pd.Timedelta(days=1)).date()
    to = x["read_at"].max().tz_convert("Australia/Melbourne").date()
    x = x[(x["lesson_date"] >= since) & (x["lesson_date"] <= to)]
    if x.empty:
        return {"since": str(since), "to": str(to), "lessons": 0, "cancelled": 0, "pct": None,
                "venues": [], "kinds": []}

    def row(a):
        n, c = int(len(a)), int(a["cancelled"].sum())
        return {"lessons": n, "cancelled": c, "pct": round(100 * c / n, 1) if n else None}
    venues = []
    for v, a in x.groupby("venue_id"):
        if len(a) < MIN_LESSONS:
            continue
        fid = int(str(v).split("-")[-1]) if str(v).split("-")[-1].isdigit() else None
        venues.append({"fid": fid, "name": (vmap.get(fid) or {}).get("name"), **row(a),
                       "series": int(a["batch_id"].nunique()) if "batch_id" in a else None})
    kinds = []
    if kind_of is not None:
        x = x.assign(kind=x["session_key"].map(kind_of))
        for k, a in x.dropna(subset=["kind"]).groupby("kind"):
            if len(a) >= MIN_LESSONS:
                kinds.append({"kind": k, **row(a)})
    return {"since": str(since), "to": str(to), **row(x), "minLessons": MIN_LESSONS,
            "venues": sorted(venues, key=lambda r: -(r["pct"] or 0)),
            "kinds": sorted(kinds, key=lambda r: -(r["pct"] or 0))}
