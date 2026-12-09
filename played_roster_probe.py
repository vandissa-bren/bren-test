#!/usr/bin/env python3
"""
played_roster_probe.py  --  9 Dec 2026

The re-read of played rosters read nothing on 8 and 9 Dec: every roster came
back EMPTY (not refused), while the roster job still reads upcoming sessions.
An expired sign-in would be refused (401/403), not empty, so this checks
whether PlayByPoint has stopped showing who played once a session is over.

It reads, with the same sign-in and the same call as both jobs:
  upcoming   sessions today and tomorrow we already have players for
  yesterday  sessions played yesterday we had players for
  last week  sessions played 7 days ago we had players for
and prints, per group, how many came back with players, empty or refused, and
the SHAPE of an empty answer (its field names), in case PlayByPoint now says
why, and (9 Dec, second run) the field names of a player and how many come
without an id: both jobs drop players with no id. Counts and field names only: never ids, names or ratings. Always exits 0.

Env: SUPABASE_URL, SUPABASE_KEY (service), PBP_COOKIES_JSON, PROBE_N (default 15).
"""
import asyncio
import collections
import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

load_dotenv()

from extract_thejar import PlayByPointAPI  # noqa: E402

SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://stwohmddmdwttasbyblt.supabase.co").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY") or os.environ.get("SUPABASE_SERVICE_KEY", "")
N = int(os.environ.get("PROBE_N", "15"))


def shape(v, depth=0):
    """Field names and value types only."""
    if isinstance(v, dict):
        return {k: shape(x, depth + 1) for k, x in v.items()} if depth < 2 else "{…}"
    if isinstance(v, list):
        return [shape(v[0], depth + 1)] if v else []
    return type(v).__name__


async def sessions_on(client, dates):
    """Up to N sessions on these dates that we have player sightings for."""
    r = await client.get(f"{SUPABASE_URL}/rest/v1/roster_sightings",
                         params={"select": "session_key,lesson_id", "session_date": f"in.({','.join(dates)})",
                                 "lesson_id": "not.is.null", "limit": "5000"},
                         headers={"apikey": SUPABASE_KEY})
    if r.status_code not in (200, 206):
        print(f"  reading roster_sightings: HTTP {r.status_code}")
        return []
    seen = collections.Counter(x["lesson_id"] for x in r.json())
    # the sessions with the most players we saw: the likeliest to show some
    return [lid for lid, _ in seen.most_common(N)]


def avatar_shape(a):
    """An avatar URL with every run of digits replaced by its length, e.g.
    https://host/uploads/user/avatar/{7}/{32}.jpg -- no values."""
    if not a:
        return "(none)"
    a = re.sub(r"\?.*$", "", str(a))
    # the file name can carry a person's name: keep only its extension
    a = re.sub(r"/[^/]*?(\.[A-Za-z0-9]{2,5})?$", lambda m: "/{file}" + (m.group(1) or ""), a)
    a = re.sub(r"[0-9a-f]{20,}", lambda m: "{hex%d}" % len(m.group()), a)
    return re.sub(r"\d+", lambda m: "{%d}" % len(m.group()), a)


async def known_people(client):
    """name (lower) -> set of player ids, from roster_people (names we saved
    with their ids before PlayByPoint dropped the ids)."""
    out, start, page = collections.defaultdict(set), 0, 1000
    while True:
        r = await client.get(f"{SUPABASE_URL}/rest/v1/roster_people",
                             params={"select": "pbp_user_id,name"},
                             headers={"apikey": SUPABASE_KEY, "Range-Unit": "items",
                                      "Range": f"{start}-{start + page - 1}"})
        if r.status_code not in (200, 206):
            print(f"  reading roster_people: HTTP {r.status_code}")
            return out
        rows = r.json()
        for x in rows:
            if x.get("name"):
                out[x["name"].strip().lower()].add(int(x["pbp_user_id"]))
        if len(rows) < page:
            return out
        start += page


async def main():
    try:
        d = json.loads(os.environ.get("PBP_COOKIES_JSON", "")) or {}
    except Exception:
        d = {}
    cookies, user_id = d.get("cookies") or {}, d.get("user_id") or 0
    if not cookies or not SUPABASE_KEY:
        print("Missing PBP_COOKIES_JSON or SUPABASE_KEY")
        return
    today = datetime.now(ZoneInfo("Australia/Melbourne")).date()
    iso = lambda k: (today + timedelta(days=k)).isoformat()
    groups = {"upcoming (today, tomorrow)": [iso(0), iso(1)], "played yesterday": [iso(-1)],
              "played 7 days ago": [iso(-7)]}
    async with httpx.AsyncClient(timeout=30.0) as client:
        picked = {g: await sessions_on(client, ds) for g, ds in groups.items()}
        people = await known_people(client)
    print(f"Names we saved with ids before: {sum(len(v) for v in people.values())} players, {len(people)} names")
    ident = collections.Counter()          # how each roster player could be identified
    av_shapes = collections.Counter()
    async with PlayByPointAPI(cookies=cookies, club_slug="thejar") as api:
        api._user_id = user_id
        for g, lids in picked.items():
            c, shapes, ushape = collections.Counter(), collections.Counter(), collections.Counter()
            for lid in lids:
                try:
                    rd = await api._get_json("/api/public/clinics/lesson_players",
                                             params={"lesson_id": lid, "rating_provider": "dupr"})
                    users = (rd or {}).get("users", []) if isinstance(rd, dict) else []
                    if users:
                        c["with players"] += 1
                        with_id = sum(1 for u in users if isinstance(u, dict) and u.get("id") is not None)
                        c["players with an id"] += with_id
                        c["players without an id"] += len(users) - with_id
                        for u in users[:3]:
                            ushape[json.dumps(sorted(u.keys()) if isinstance(u, dict) else type(u).__name__)] += 1
                        for u in users:
                            if not isinstance(u, dict):
                                continue
                            av = str(u.get("avatar") or "")
                            av_shapes[avatar_shape(av)] += 1
                            ids = people.get(str(u.get("name") or "").strip().lower(), set())
                            ident["name matches 1 saved player" if len(ids) == 1 else
                                  "name matches 2+ saved players" if ids else "name not saved before"] += 1
                            if len(ids) == 1 and str(next(iter(ids))) in av:
                                ident["...and the avatar contains that player's id"] += 1
                            if u.get("is_child"):
                                ident["junior"] += 1
                    else:
                        c["empty"] += 1
                        shapes[json.dumps(shape(rd), sort_keys=True)] += 1
                except Exception as e:
                    m = re.search(r"\b(\d{3}) ", str(e)[:40])
                    c[f"refused HTTP {m.group(1)}" if m else f"refused {type(e).__name__}"] += 1
                await asyncio.sleep(0.4)
            print(f"{g}: {len(lids)} sessions read -> {dict(c)}")
            for s, n in shapes.most_common(3):
                print(f"    empty answer shape ({n}x): {s}")
            for s, n in ushape.most_common(3):
                print(f"    a player's fields ({n}x): {s}")
    print("How roster players could be identified now:")
    for k, n in sorted(ident.items()):
        print(f"    {k}: {n}")
    print("Avatar address shapes (digits as {length}):")
    for a, n in av_shapes.most_common(6):
        print(f"    {n}x  {a}")


if __name__ == "__main__":
    asyncio.run(main())
