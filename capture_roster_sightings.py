#!/usr/bin/env python3
"""
capture_roster_sightings.py  —  M1, 19 Sep 2026

Append-only capture of WHO is on each PlayByPoint session roster, several times
a day, so the model can see joins and — the signal that matters — cancellations.
The nightly scrape only keeps one overwritten snapshot; this keeps history.

Per run:
  1. read the session list + lesson_ids from availability_cache (already there;
     no new PBP catalogue calls),
  2. for each session with a lesson_id, call /api/public/clinics/lesson_players
     (the same endpoint the scrape and the count-refresh already use),
  3. call the Supabase function record_roster_sightings once, with every
     session's roster, which writes only the deltas (joins + departures).

Runs on GitHub Actions (ubuntu runners reach PlayByPoint; repo is public so
minutes are free), using the PBP_COOKIES_JSON + SUPABASE_* secrets — the same
ones the nightly scrape uses. NOT on .117 (Cloudflare-blocked).

The Supabase key goes on the `apikey` header only: new-style sb_ keys are
rejected on Authorization: Bearer (the F73 lesson). Legacy eyJ keys still work
on apikey too, so apikey-only is correct for both.
"""
import asyncio, json, os, re, sys, httpx
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

from extract_thejar import PlayByPointAPI, _extract_react_props_from_html  # noqa: E402
from player_ids import Resolver  # noqa: E402

SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://stwohmddmdwttasbyblt.supabase.co").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY") or os.environ.get("SUPABASE_SERVICE_KEY", "")
PBP_BASE = os.environ.get("PBP_BASE_OVERRIDE") or "https://app.playbypoint.com"
# Only capture rosters for sessions from today out to this many days ahead:
# rosters for long-past sessions never change, and far-future ones are usually
# empty. The band that actually moves is the near future.
DAYS_START = int(os.environ.get("ROSTER_DAYS_START", "0"))
DAYS_AHEAD = int(os.environ.get("ROSTER_DAYS_AHEAD", "21"))
# Waitlists: for sessions that are full at this read, the programme page's
# waitlist_count (the roster endpoint doesn't carry it; waitlist_probe.py,
# 6 Oct). One page per programme per run, at most this many.
WAITLIST_PAGES = int(os.environ.get("ROSTER_WAITLIST_PAGES", "60"))


def supabase_headers() -> dict:
    # apikey only (F73): new-style keys are rejected on Bearer.
    return {"apikey": SUPABASE_KEY, "Content-Type": "application/json"}


def load_cookies():
    raw = os.environ.get("PBP_COOKIES_JSON", "")
    if not raw:
        return {}, 0
    try:
        d = json.loads(raw)
        return d.get("cookies", {}) or {}, d.get("user_id", 0) or 0
    except Exception:
        return {}, 0


async def read_catalogue(client) -> list[dict]:
    """The stored PBP catalogue: one row per venue, each with its sessions."""
    r = await client.get(
        f"{SUPABASE_URL}/rest/v1/availability_cache",
        params={"select": "id,data", "platform": "eq.playbypoint"},
        headers=supabase_headers(),
    )
    if r.status_code != 200:
        print(f"  CATALOGUE READ FAILED: HTTP {r.status_code} {r.text[:200]}")
        return []
    return [(row["id"], row["data"]) for row in r.json() if row.get("data")]


def collect_target_sessions(catalogue: list[dict]) -> list[dict]:
    """Every session with a lesson_id, in the near-future band, deduped by lesson_id."""
    today = datetime.now(timezone.utc).date()
    seen, out = set(), []
    for row_id, venue in catalogue:
        for s in venue.get("sessions", []) or []:
            lid = s.get("lesson_id")
            if not lid or lid in seen:
                continue
            date_str = s.get("date")
            try:
                d = datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else None
            except Exception:
                d = None
            lo = today.fromordinal(today.toordinal() + DAYS_START)
            hi = today.fromordinal(today.toordinal() + DAYS_AHEAD - 1)
            if d is not None and not (lo <= d <= hi):
                continue
            seen.add(lid)
            out.append({"row_id": row_id, "lesson_id": lid, "date": date_str,
                        "capacity": s.get("capacity"),
                        # what the listing says is left (the nightly read's
                        # player_count), for spotting a hidden roster
                        "spots_left": s.get("spots_left"),
                        "start": s.get("start"),
                        "session_type": s.get("type") or s.get("category"),
                        "price": s.get("price"),
                        "status": s.get("status"),
                        "title": s.get("title"),
                        "program_slug": s.get("program_slug"),
                        "skill_level": s.get("skill_level"),
                        "end": s.get("end"),
                        "price_tiers": s.get("price_tiers") or None,
                        "coaches": s.get("coaches") or None})
    return out


def hidden_roster(players: list, t: dict) -> bool:
    """An empty roster read for a session the listing says has bookings
    (places left below capacity). PlayByPoint returns an empty list, not an
    error, when a venue hides who's booked, so this is the only sign."""
    cap, left = t.get("capacity"), t.get("spots_left")
    return (not players and isinstance(cap, int) and isinstance(left, int)
            and 0 <= left < cap)


async def fetch_roster(api, lesson_id, ids=None) -> list[dict] | None:
    """The current roster for one session. None on failure (so the caller can
    tell 'empty' from 'could not read' and NOT record a spurious mass-departure).
    `ids` (player_ids.Resolver) puts each player's id back: PlayByPoint stopped
    sending it around 8 Dec 2026."""
    try:
        rd = await api._get_json(
            "/api/public/clinics/lesson_players",
            params={"lesson_id": lesson_id, "rating_provider": "dupr"},
        )
    except Exception as e:
        print(f"  lesson {lesson_id}: fetch failed ({type(e).__name__})")
        return None
    return [
        {"id": u.get("id"), "name": u.get("name"),
         "initials": u.get("name_initials"), "rating": u.get("rating"),
         # kept for the claimed tournaments' and leagues' lists (take_in_claimed)
         "avatar": u.get("avatar") or "", "is_child": u.get("is_child") is True}
        for u in ((ids or Resolver()).with_ids((rd or {}).get("users", [])))
        if u.get("id") is not None
    ]


async def read_waitlists(api, slugs) -> tuple[dict, int]:
    """Waitlist length per lesson id, from each programme's page. A programme
    whose waitlist is switched off gives None for its sessions (not 0: there
    can't be a queue). Pages that can't be read are skipped and counted."""
    out, failed = {}, 0
    for slug in list(slugs)[:WAITLIST_PAGES]:
        try:
            html = await api.program_detail_html(slug)
            props = _extract_react_props_from_html(html) if html else None
        except Exception:
            props = None
        if not props:
            failed += 1
            continue
        off = props.get("enableWaitlist") is False or props.get("waitlist") is False
        for ls in (props.get("sessions") or props.get("clinic_lessons") or []):
            if not isinstance(ls, dict) or ls.get("id") is None:
                continue
            n = ls.get("waitlist_count")
            out[str(ls["id"])] = None if off or not isinstance(n, int) or n < 0 else n
        await asyncio.sleep(0.3)
    return out, failed


async def _rpc(client, name: str, body: dict):
    r = await client.post(f"{SUPABASE_URL}/rest/v1/rpc/{name}", headers=supabase_headers(), json=body)
    if r.status_code != 200:
        raise RuntimeError(f"{name}: HTTP {r.status_code} {r.text[:160]}")
    return r.json()


def _ingest_users(players: list[dict]) -> list[dict]:
    """A roster as the tournament and league ingests take it."""
    return [{"id": p["id"], "name": p.get("name") or "", "name_initials": p.get("initials") or "",
             "avatar": p.get("avatar") or "", "is_child": p.get("is_child") is True} for p in players]


async def take_in_claimed(client, read: dict) -> None:
    """Claimed tournament and league divisions take in the lists just read
    (30 Oct 2026). Owner: "to pair players i have to click update from
    playbypoint ... i dont want to have to click it everytime". The lists were
    only taken in once a night (league_rosters.py), so a division set up
    during the day sat empty until a coordinator pressed the button. This
    run already reads every session in the next three weeks, hourly for
    today and tomorrow, so it hands those lists on as well.

    `read` is {lesson_id: players} for the sessions read OK this run. A
    tournament division is only updated when ALL its sessions were read (the
    ingest counts anyone not on the lists sent as gone). A league division
    takes the nights that were read; its other nights keep what they had.
    Never raises: the capture itself has already been saved."""
    t_done = t_added = l_done = l_added = 0
    try:
        for div in await _rpc(client, "tournament_rosters_to_read", {}) or []:
            lessons = [str(l.get("lesson_id")) for l in div.get("lessons") or []]
            if not lessons or any(l not in read for l in lessons):
                continue
            try:
                res = await _rpc(client, "tournament_roster_ingest", {
                    "p_division": div["division_id"],
                    "p_reads": [{"lesson_id": l, "users": _ingest_users(read[l])} for l in lessons]})
                t_done += 1
                t_added += res.get("added", 0)
            except Exception as e:
                print(f"  tournament {div.get('program_slug')}: not taken in ({e})")
    except Exception as e:
        print(f"  claimed tournaments skipped: {e}")
    try:
        for div in await _rpc(client, "league_rosters_to_read", {}) or []:
            nights = [n for n in div.get("nights") or [] if str(n.get("lesson_id")) in read]
            if not nights:
                continue
            try:
                res = await _rpc(client, "league_roster_ingest", {
                    "p_division": div["division_id"],
                    "p_reads": [{"night_no": n.get("night_no"), "lesson_id": n.get("lesson_id"),
                                 "night_date": n.get("night_date"),
                                 "users": _ingest_users(read[str(n.get("lesson_id"))])} for n in nights]})
                l_done += 1
                l_added += res.get("added", 0)
            except Exception as e:
                print(f"  league {div.get('program_slug')}: not taken in ({e})")
    except Exception as e:
        print(f"  claimed leagues skipped: {e}")
    print(f"Claimed lists: {t_done} tournament divisions ({t_added} new players), "
          f"{l_done} league divisions ({l_added} new players)")


async def main():
    if not SUPABASE_KEY:
        print("ERROR: no SUPABASE_KEY / SUPABASE_SERVICE_KEY in the environment")
        sys.exit(2)
    cookies, user_id = load_cookies()
    kw = {"app_base_url": PBP_BASE} if os.environ.get("PBP_BASE_OVERRIDE") else {}

    async with httpx.AsyncClient(timeout=30.0) as client:
        catalogue = await read_catalogue(client)
        if not catalogue:
            print("No catalogue rows; nothing to capture.")
            sys.exit(1)
        targets = collect_target_sessions(catalogue)
        ids = await Resolver.load(client, SUPABASE_URL, SUPABASE_KEY)
        print(f"Roster capture: {len(targets)} sessions, day window {DAYS_START}..{DAYS_AHEAD-1}")

        run_at = datetime.now(timezone.utc).isoformat()
        observations, spot_updates, inv_observations, failures, empty, withppl = [], [], [], 0, 0, 0
        hidden, hidden_venues = 0, set()
        by_venue = {}                             # venue -> [hidden, with players], for the log
        read_ok = {}                              # lesson_id -> players, for take_in_claimed
        # One shared client session for all lesson_players calls.
        async with PlayByPointAPI(cookies=cookies, club_slug="thejar", **kw) as api:
            api._user_id = user_id
            for t in targets:
                players = await fetch_roster(api, t["lesson_id"], ids)
                if players is None:
                    failures += 1
                    continue                      # could-not-read: send nothing for it
                if hidden_roster(players, t):
                    # The roster came back empty but the listing counts
                    # bookings: the venue hides who's booked (seen from 16 Nov
                    # at Dink & Drive Box Hill and Port Melbourne, Knox City).
                    # Sending it would record everyone as cancelled and the
                    # session as empty, so it's left as the listing has it.
                    hidden += 1
                    hidden_venues.add(t["row_id"])
                    by_venue.setdefault(t["row_id"], [0, 0])[0] += 1
                    continue
                read_ok[str(t["lesson_id"])] = players
                if players:
                    by_venue.setdefault(t["row_id"], [0, 0])[1] += 1
                    withppl += 1
                else:
                    empty += 1
                observations.append({
                    "session_key": f"pbp-{t['lesson_id']}",
                    "lesson_id": t["lesson_id"],
                    "session_date": t.get("date"),
                    "observed_at": run_at,
                    "players": players,           # [] here = genuinely empty (read OK)
                    # the session's facts, stored with its roster so the history
                    # survives the session leaving the catalogue (F114)
                    "venue_id": t["row_id"],
                    "start_time": t.get("start"),
                    "session_type": t.get("session_type"),
                    "title": t.get("title"),
                    "program_slug": t.get("program_slug"),
                    "skill_level": t.get("skill_level"),
                    "price": t.get("price"),
                    "capacity": t.get("capacity"),
                })
                # Count write-back: spots_left = capacity - roster size, when we
                # know the capacity. This is the (previously dead) count refresh,
                # served by the same fetch. Only sessions we READ contribute; a
                # failed fetch never touches spots.
                cap = t.get("capacity")
                if cap is not None:
                    left = max(0, int(cap) - len(players))
                    spot_updates.append({
                        "id": t["row_id"],
                        "lesson_id": t["lesson_id"],
                        "spots_left": left,
                        "status": "Full" if left == 0 else "Available",
                        "observed_at": run_at,
                    })
                    # inventory_snapshots observation — the durable demand-curve
                    # history, now with venue + type so it can later be sliced by
                    # venue / type / day / price band (analytics groundwork).
                    inv_observations.append({
                        "session_key": f"pbp-{t['lesson_id']}",
                        "spots_left": left,
                        "capacity": int(cap),
                        "session_date": t.get("date"),
                        "start_time": t.get("start"),
                        "price": t.get("price"),
                        "status": "Full" if left == 0 else "Available",
                        "venue_id": t["row_id"],
                        "session_type": t.get("session_type"),
                        # The fill log keeps what the listing says about the
                        # session, so insights can read it after the listing
                        # is gone (20261010120000, 20261016100000).
                        "title": t.get("title"),
                        "skill_level": t.get("skill_level"),
                        "program_slug": t.get("program_slug"),
                        "end_time": t.get("end"),
                        "price_tiers": t.get("price_tiers"),
                        "coaches": t.get("coaches"),
                    })
                await asyncio.sleep(0.3)

            # Waitlists for the sessions that are full right now (only full
            # sessions have one). Sent with the fill-log reading as "waitlist";
            # the fill log keeps it from 20261018100000.
            full_keys = {o["session_key"] for o in inv_observations if o["spots_left"] == 0}
            full = {str(t["lesson_id"]): t.get("program_slug") for t in targets
                    if f"pbp-{t['lesson_id']}" in full_keys}
            slugs = {s for s in full.values() if s}
            waits, wfail = (await read_waitlists(api, slugs)) if slugs and not os.environ.get("SKIP_WAITLIST") else ({}, 0)
            for o in inv_observations:
                lid = o["session_key"][4:]
                if lid in full and lid in waits:
                    o["waitlist"] = waits[lid]
            print(f"Waitlists: {len(full)} full sessions, {len(slugs)} programme pages "
                  f"({wfail} unreadable), {sum(1 for o in inv_observations if (o.get('waitlist') or 0) > 0)} with people waiting")

        # Send everything we read (including genuine empties -> departures) in
        # one RPC call. Sessions we could NOT read are omitted, so a fetch
        # failure never fabricates a mass departure.
        written = 0
        if observations:
            r = await client.post(
                f"{SUPABASE_URL}/rest/v1/rpc/record_roster_sightings",
                headers=supabase_headers(),
                json={"p_observations": observations},
            )
            if r.status_code == 200:
                try:
                    written = int(r.json())
                except Exception:
                    written = -1
            else:
                print(f"  RPC FAILED: HTTP {r.status_code} {r.text[:200]}")
                sys.exit(1)

        # Names for staff (PM level > Look up a player, 20270216100000):
        # each roster player's name and initials, juniors none. Never stops
        # the capture; prints counts only.
        if observations and not os.environ.get("SKIP_PEOPLE"):
            people = {}
            for o in observations:
                for p in o.get("players") or []:
                    if p.get("id") is not None and p["id"] > 0:    # never a stand-in id
                        people[p["id"]] = {"id": p["id"], "name": p.get("name") or "", "initials": p.get("initials") or "",
                                           "is_child": p.get("is_child") is True}
            try:
                rows = list(people.values())
                saved = 0
                for k in range(0, len(rows), 2000):
                    saved += int(await _rpc(client, "roster_people_seen", {"p_people": rows[k:k + 2000]}) or 0)
                print(f"Roster names: {saved} players")
            except Exception as e:
                status = re.search(r"HTTP (\d{3})", str(e))
                print(f"Roster names: not saved ({type(e).__name__}{' HTTP ' + status.group(1) if status else ''})")

        # Claimed tournaments and leagues take in these lists now, rather
        # than waiting for the nightly read.
        if read_ok and not os.environ.get("SKIP_CLAIMED"):
            await take_in_claimed(client, read_ok)

        # Count write-back through the session-level merge (M2), so only the
        # named sessions' spots change -- never a whole-array overwrite (F30).
        spots_written = 0
        if spot_updates and not os.environ.get("SKIP_SPOTS"):
            r = await client.post(
                f"{SUPABASE_URL}/rest/v1/rpc/merge_session_spots",
                headers=supabase_headers(),
                json={"p_updates": spot_updates},
            )
            if r.status_code == 200:
                try:
                    spots_written = int(r.json())
                except Exception:
                    spots_written = -1
            else:
                print(f"  SPOTS RPC FAILED: HTTP {r.status_code} {r.text[:200]}")

        # inventory_snapshots: the durable demand-curve history (server-side,
        # complete every run — not browsing-dependent like the client write).
        inv_written = 0
        if inv_observations and not os.environ.get("SKIP_INVENTORY"):
            r = await client.post(
                f"{SUPABASE_URL}/rest/v1/rpc/record_inventory_snapshot",
                headers=supabase_headers(),
                json={"p_observations": inv_observations, "p_source": "pbp"},
            )
            if r.status_code == 200:
                try:
                    inv_written = int(r.json())
                except Exception:
                    inv_written = -1
            else:
                print(f"  INVENTORY RPC FAILED: HTTP {r.status_code} {r.text[:160]}")

        # Roster history upkeep (F114): fill any session facts still missing, and
        # roll sightings older than 12 months into per-player counts. Idempotent,
        # and does nothing when nothing is due. A failure here never fails the run.
        upkeep = None
        if not os.environ.get("SKIP_UPKEEP"):
            r = await client.post(
                f"{SUPABASE_URL}/rest/v1/rpc/maintain_roster_history",
                headers=supabase_headers(),
                json={},
            )
            if r.status_code == 200:
                upkeep = r.json()
            else:
                print(f"  UPKEEP RPC FAILED: HTTP {r.status_code} {r.text[:160]}")

        print(f"Player ids: {ids.summary()}")
        if hidden:
            print(f"Rosters hidden: {hidden} sessions at {len(hidden_venues)} venues came back empty "
                  f"while their listing counts bookings; left as listed")
            # which venues, and whether they hide every roster or only some
            # (sessions with bookings: hidden / shown with players)
            for v, (hid, shown) in sorted(by_venue.items(), key=lambda kv: -kv[1][0]):
                if hid:
                    print(f"    {v}: {hid} hidden, {shown} shown")
        print("=" * 56)
        print(f"CAPTURE SUMMARY  sessions={len(targets)}  read_ok={withppl + empty + hidden}  "
              f"with_players={withppl}  empty={empty}  hidden={hidden}  read_failed={failures}  "
              f"rows_written={written}  spots_updated={spots_written}  inv_snapshots={inv_written}  "
              f"upkeep={upkeep}")
        # Loud only if we read NOTHING at all (session dead / blocked).
        if targets and (withppl + empty + hidden) == 0:
            print("READ NOTHING FROM PLAYBYPOINT — session may be expired or blocked")
            sys.exit(1)
        # No players anywhere (9 Dec 2026): the roster call is public, so a
        # lapsed sign-in is not refused, and when PlayByPoint changed what a
        # roster sends (dropped ids, 8 Dec) every roster also read as empty.
        # Both look like every venue hiding its roster at once; real hiding
        # is a few venues.
        if withppl == 0 and hidden >= 10:
            print(f"NO PLAYERS IN ANY ROSTER ({hidden} sessions at {len(hidden_venues)} venues 'hidden') — "
                  "either the PlayByPoint sign-in has lapsed (refresh PBP_COOKIES_JSON) or PlayByPoint "
                  "has changed what a roster sends again (run Played Roster Probe)")
            sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
