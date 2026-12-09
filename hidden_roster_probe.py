#!/usr/bin/env python3
"""
hidden_roster_probe.py  --  9 Dec 2026

The roster job reads 116 sessions at 14 venues as "hidden": the player list
call (/api/public/clinics/lesson_players) comes back empty while the listing
counts bookings. Spot checks on the PlayByPoint site still show players at some
of these venues, and the site makes no player-list call when it does, so the
players may be built into the programme page itself.

For sessions in the next 3 days that the listing says have bookings, this:
  1. reads the player list the usual way (with players / empty);
  2. for the empty ones, reads their programme page and looks, inside the data
     the page is built from, for lists of people (entries with a name and an
     avatar or initials), and at the fields of that session's own entry.
It prints, per venue: how many were empty, how many programme pages held
people, how many people, and the FIELD NAMES where they were found. Counts and
field names only: never names, ids or ratings. Always exits 0.

Env: SUPABASE_URL, SUPABASE_KEY (service), PBP_COOKIES_JSON, PROBE_SESSIONS (default 60).
"""
import asyncio
import collections
import json
import os
from datetime import datetime, timedelta, timezone

import httpx
from dotenv import load_dotenv

load_dotenv()

from extract_thejar import PlayByPointAPI, _extract_react_props_from_html  # noqa: E402

SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://stwohmddmdwttasbyblt.supabase.co").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY") or os.environ.get("SUPABASE_SERVICE_KEY", "")
N = int(os.environ.get("PROBE_SESSIONS", "60"))


def people_lists(v, path="", out=None):
    """Every list of person-like dicts inside v: {path: count}."""
    out = {} if out is None else out
    if isinstance(v, dict):
        for k, x in v.items():
            people_lists(x, f"{path}.{k}" if path else k, out)
    elif isinstance(v, list):
        ppl = [x for x in v if isinstance(x, dict) and "name" in x
               and ({"avatar", "name_initials", "initials", "rating"} & set(x))]
        if ppl:
            out[path + "[]"] = out.get(path + "[]", 0) + len(ppl)
        for x in v[:200]:
            people_lists(x, path + "[]", out)
    return out


async def main():
    try:
        d = json.loads(os.environ.get("PBP_COOKIES_JSON", "")) or {}
    except Exception:
        d = {}
    if not d.get("cookies") or not SUPABASE_KEY:
        print("Missing PBP_COOKIES_JSON or SUPABASE_KEY")
        return
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.get(f"{SUPABASE_URL}/rest/v1/availability_cache",
                             params={"select": "id,data", "platform": "eq.playbypoint"},
                             headers={"apikey": SUPABASE_KEY})
        rows = r.json() if r.status_code == 200 else []
    today = datetime.now(timezone.utc).date()
    days = {(today + timedelta(days=k)).isoformat() for k in range(3)}
    picks, seen = [], set()
    for row in rows:
        for s in (row.get("data") or {}).get("sessions") or []:
            cap, left, lid = s.get("capacity"), s.get("spots_left"), s.get("lesson_id")
            if (lid and lid not in seen and s.get("date") in days and isinstance(cap, int)
                    and isinstance(left, int) and 0 <= left < cap):
                seen.add(lid)
                picks.append({"venue": row["id"], "lesson_id": lid, "slug": s.get("program_slug")})
    # spread over venues
    by_v = collections.defaultdict(list)
    for p in picks:
        by_v[p["venue"]].append(p)
    picks = [p for i in range(N) for v in by_v.values() if i < len(v) for p in [v[i]]][:N]
    print(f"{len(picks)} booked sessions in the next 3 days, at {len(by_v)} venues")

    stats = collections.defaultdict(collections.Counter)
    where = collections.defaultdict(collections.Counter)
    own_fields = collections.defaultdict(collections.Counter)
    pages = {}
    async with PlayByPointAPI(cookies=d["cookies"], club_slug="thejar") as api:
        api._user_id = d.get("user_id") or 0
        for p in picks:
            v = p["venue"]
            try:
                rd = await api._get_json("/api/public/clinics/lesson_players",
                                         params={"lesson_id": p["lesson_id"], "rating_provider": "dupr"})
                users = (rd or {}).get("users") or [] if isinstance(rd, dict) else []
            except Exception:
                stats[v]["list read failed"] += 1
                continue
            await asyncio.sleep(0.3)
            if users:
                stats[v]["list has players"] += 1
                continue
            stats[v]["list empty"] += 1
            # (9 Dec, second run) the site asks WITHOUT rating_provider=dupr; and
            # The Jar HQ rates by NPRP. Does either bring the players back?
            for label, params in (("no rating_provider", {"lesson_id": p["lesson_id"]}),
                                  ("rating_provider=nprp", {"lesson_id": p["lesson_id"], "rating_provider": "nprp"})):
                try:
                    rd2 = await api._get_json("/api/public/clinics/lesson_players", params=params)
                    u2 = (rd2 or {}).get("users") or [] if isinstance(rd2, dict) else []
                    stats[v][f"{label}: with players" if u2 else f"{label}: still empty"] += 1
                    if u2:
                        stats[v][f"{label}: players"] += len(u2)
                        own_fields[v]["player fields " + json.dumps(sorted(u2[0].keys()))] += 1
                except Exception:
                    stats[v][f"{label}: failed"] += 1
                await asyncio.sleep(0.3)
            if not p["slug"]:
                stats[v]["no programme page"] += 1
                continue
            if p["slug"] not in pages:
                try:
                    html = await api.program_detail_html(p["slug"])
                    pages[p["slug"]] = _extract_react_props_from_html(html) if html else None
                except Exception:
                    pages[p["slug"]] = None
                await asyncio.sleep(0.3)
            props = pages[p["slug"]]
            if not props:
                stats[v]["page unreadable"] += 1
                continue
            found = people_lists(props)
            if found:
                stats[v]["page has people"] += 1
                stats[v]["people on page"] += sum(found.values())
                for path in found:
                    where[v][path] += 1
            else:
                stats[v]["page has no people"] += 1
            for ls in (props.get("sessions") or props.get("clinic_lessons") or []):
                if isinstance(ls, dict) and str(ls.get("id")) == str(p["lesson_id"]):
                    own_fields[v][json.dumps(sorted(ls.keys()))] += 1
    for v in sorted(stats, key=lambda v: -stats[v]["list empty"]):
        print(f"{v}: {dict(stats[v])}")
        for path, n in where[v].most_common(4):
            print(f"    people found at {path} ({n}x)")
        for f, n in own_fields[v].most_common(3):
            if f.startswith("player fields"):
                print(f"    {f}")


if __name__ == "__main__":
    asyncio.run(main())
