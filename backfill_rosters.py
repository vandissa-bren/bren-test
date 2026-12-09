#!/usr/bin/env python3
"""
backfill_rosters.py  --  9 Dec 2026, run once

PlayByPoint stopped sending player ids on rosters around 8 Dec 2026, and until
player_ids.py went in (9 Dec) the roster job recorded nobody. This reads the
rosters of the sessions PLAYED in that gap (PlayByPoint still shows them) and
records who was on each when it started, so:

  - players booked before the gap and still on the roster are no longer read
    as cancelled (their last sighting was before the gap);
  - players who booked during the gap are recorded as playing;
  - those who left during the gap still read as cancelled, as they should.

Each roster is recorded as seen AT THE SESSION'S START (observed_at). Players
first seen this way have no true booking time: timing_preview.py treats a
first sighting at or after the start as "booked some time before" (not exact),
so the lead-time figures don't count them as last-minute bookings.

Ratings are not sent: a player's rating on the day was read before the gap
where we have it, and today's rating must not overwrite it (the re-read
compares the two). Rosters PlayByPoint hides (empty while the session counted
bookings) are skipped, as the roster job does.

Env: SUPABASE_URL, SUPABASE_KEY (service), PBP_COOKIES_JSON,
     BACKFILL_FROM (default 2026-12-07), BACKFILL_TO (default yesterday),
     BACKFILL_DRY=1 to read and count without writing.
Prints counts only.
"""
import asyncio
import collections
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

load_dotenv()

from extract_thejar import PlayByPointAPI  # noqa: E402
from player_ids import Resolver  # noqa: E402

SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://stwohmddmdwttasbyblt.supabase.co").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY") or os.environ.get("SUPABASE_SERVICE_KEY", "")
DRY = os.environ.get("BACKFILL_DRY") == "1"
BATCH = 100


def h():
    return {"apikey": SUPABASE_KEY, "Content-Type": "application/json"}


def played(rows, now):
    """PlayByPoint sessions that have started, from insights_export_sessions."""
    out = []
    for s in rows or []:
        k = str(s.get("session_key") or "")
        if not k.startswith("pbp-") or not s.get("starts_at"):
            continue
        try:
            start = datetime.fromisoformat(str(s["starts_at"]).replace("Z", "+00:00"))
        except ValueError:
            continue
        if start < now:
            out.append({"session_key": k, "lesson_id": int(k[4:]), "session_date": s.get("session_date"),
                        "starts_at": start.isoformat(), "capacity": s.get("capacity"),
                        "booked": s.get("spots_at_start") is not None and s.get("capacity") is not None
                                  and s["spots_at_start"] < s["capacity"]})
    return out


async def main():
    if not SUPABASE_KEY:
        print("ERROR: no SUPABASE_KEY")
        sys.exit(2)
    try:
        d = json.loads(os.environ.get("PBP_COOKIES_JSON", "")) or {}
    except Exception:
        d = {}
    cookies = d.get("cookies") or {}
    if not cookies:
        print("ERROR: PBP_COOKIES_JSON is missing or has no cookies")
        sys.exit(2)
    today = datetime.now(ZoneInfo("Australia/Melbourne")).date()
    frm = date.fromisoformat(os.environ.get("BACKFILL_FROM") or "2026-12-07")
    to = date.fromisoformat(os.environ.get("BACKFILL_TO") or (today - timedelta(days=1)).isoformat())
    now = datetime.now(timezone.utc)

    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.post(f"{SUPABASE_URL}/rest/v1/rpc/insights_export_sessions", headers=h(),
                              json={"p_from": str(frm), "p_to": str(to)})
        if r.status_code != 200:
            print(f"Reading sessions failed: HTTP {r.status_code}")
            sys.exit(1)
        targets = played(r.json(), now)
        print(f"Backfill {frm} to {to}: {len(targets)} played sessions" + (" (dry run)" if DRY else ""))
        ids = await Resolver.load(client, SUPABASE_URL, SUPABASE_KEY)

        c, obs = collections.Counter(), []
        async with PlayByPointAPI(cookies=cookies, club_slug="thejar") as api:
            api._user_id = d.get("user_id") or 0
            for t in targets:
                try:
                    rd = await api._get_json("/api/public/clinics/lesson_players",
                                             params={"lesson_id": t["lesson_id"], "rating_provider": "dupr"})
                except Exception:
                    c["read failed"] += 1
                    await asyncio.sleep(0.3)
                    continue
                users = ids.with_ids((rd or {}).get("users", []) if isinstance(rd, dict) else [])
                if not users and t["booked"]:
                    c["hidden, skipped"] += 1
                elif not users:
                    c["empty"] += 1
                else:
                    c["with players"] += 1
                    c["players"] += len(users)
                    obs.append({"session_key": t["session_key"], "lesson_id": t["lesson_id"],
                                "session_date": t["session_date"], "observed_at": t["starts_at"],
                                "players": [{"id": u["id"], "name": u.get("name") or "", "rating": None}
                                            for u in users]})
                await asyncio.sleep(0.3)

        written = 0
        if not DRY:
            for i in range(0, len(obs), BATCH):
                r = await client.post(f"{SUPABASE_URL}/rest/v1/rpc/record_roster_sightings", headers=h(),
                                      json={"p_observations": obs[i:i + BATCH]})
                if r.status_code != 200:
                    print(f"  WRITE FAILED: HTTP {r.status_code}")
                    sys.exit(1)
                written += int(r.json() or 0)

    print(f"Player ids: {ids.summary()}")
    print("BACKFILL SUMMARY  " + "  ".join(f"{k.replace(' ', '_').replace(',', '')}={n}" for k, n in sorted(c.items()))
          + f"  rows_written={written}")


if __name__ == "__main__":
    asyncio.run(main())
