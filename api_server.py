"""
api_server.py  —  PickleMatch FastAPI backend

Wraps extract_thejar.py
into a REST API your React frontend can call.

Start:
    pip install fastapi uvicorn
    python api_server.py

Then in your React app, fetch from:
    http://localhost:8000/api/...

For production, run behind nginx or deploy to Railway/Render/Fly.io.
"""

from __future__ import annotations

import asyncio
import httpx
import venue_registry
import json
import re
import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
import sys

from contextlib import asynccontextmanager
from fastapi import FastAPI, Query, HTTPException, Request, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel

# Load .env file if present
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ── Scraper imports ────────────────────────────────────────────────────────
sys.path.insert(0, str(Path(__file__).parent))
import stripe

STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
# The connected-accounts destination signs with its own secret.
WEBHOOK_SECRET_CONNECT = os.environ.get("STRIPE_WEBHOOK_SECRET_CONNECT", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PUBLISHABLE_KEY = os.environ.get("STRIPE_PUBLISHABLE_KEY", "pk_live_51TrY95K2PC6iTJ2oGj2s58hhTGMtSllc8hwCMyfX55jY8oWz8QeEVm4DpVRQDgWt1zI5Lg09kcSbK1cQdnHW0iZk00Pw42nNZn")

if STRIPE_SECRET_KEY:
    stripe.api_key = STRIPE_SECRET_KEY

from extract_thejar import (
    PlayByPointAPI,
    _load_cached_session,
    _extract_react_props_from_html,
)


logger = logging.getLogger("pickleball_api")

# ── In-memory availability cache ────────────────────────────────────────────
_availability_cache: dict = {}  # key -> {"data": ..., "expires": timestamp}
CACHE_TTL = 300  # 5 minutes

def _cache_get(key: str):
    entry = _availability_cache.get(key)
    if entry and datetime.utcnow().timestamp() < entry["expires"]:
        return entry["data"]
    return None

def _cache_set(key: str, data):
    _availability_cache[key] = {
        "data": data,
        "expires": datetime.utcnow().timestamp() + CACHE_TTL,
    }


# Cookies can be refreshed at runtime via POST /api/internal/refresh-cookies
_runtime_cookies: dict = {}
_runtime_user_id: int = 0
_runtime_email: str = ""

def _load_session_with_env_fallback():
    """
    Load PBP session — checks runtime store first, then env var, then local cache.
    """
    global _runtime_cookies, _runtime_user_id, _runtime_email

    # Runtime store (pushed via /api/internal/refresh-cookies)
    if _runtime_cookies:
        return _runtime_cookies, _runtime_user_id, _runtime_email

    # Environment variable
    raw = os.environ.get("PBP_COOKIES_JSON", "")
    if raw:
        try:
            data = json.loads(raw)
            cookies = data.get("cookies", {})
            user_id = data.get("user_id", 0)
            email = data.get("email", "")
            if cookies:
                return cookies, user_id, email
        except Exception as e:
            logger.error(f"Failed to parse PBP_COOKIES_JSON: {e}")

    # Local cache file at /app/.pbp_cookies.json
    try:
        from pathlib import Path
        p = Path('/app/.pbp_cookies.json')
        if p.exists():
            data = json.loads(p.read_text())
            cookies = data.get('cookies', {})
            if cookies:
                return cookies, data.get('user_id', 0), data.get('email', '')
    except Exception:
        pass
    # Fallback to USER_DATA_DIR cache
    cookies, user_id, email = _load_cached_session()
    if cookies:
        return cookies, user_id, email

    return {}, 0, ""

# ── App setup ───────────────────────────────────────────────────────────────
app = FastAPI(
    title="PickleMatch API",
    description="Real-time pickleball court availability aggregator",
    version="1.0.0",
    # No public route list (12 Oct 2026, security review): /docs and
    # /openapi.json published every route, which only helps someone probing.
    docs_url=None, redoc_url=None, openapi_url=None,
)

# ── which websites may call this server from a browser (12 Oct 2026) ──────
# It allowed any website, with credentials, so another site could have its
# visitors' browsers call this server. Now: the site itself, Netlify's
# previews of it, Bolt's editor preview (where the app is built), and local
# testing. Servers and scripts calling it directly send no Origin and are
# not affected. Sign-in travels in the Authorization header, never cookies,
# so credentials are not needed.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=(
        r"https://(www\.)?picklematch\.com\.au"
        r"|https://[a-z0-9-]+(--[a-z0-9-]+)?\.netlify\.app"
        r"|https://([a-z0-9-]+\.)*(webcontainer-api\.io|webcontainer\.io|bolt\.new|stackblitz\.io)"
        r"|http://(localhost|127\.0\.0\.1)(:\d+)?"
    ),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Compress responses (11 Oct 2026, SEO audit). /api/pbp/availability, which
# the homepage and Book load, was going out as 2.2 MB of plain JSON even when
# the browser asked for gzip; compressed it is roughly a tenth of that. Only
# for clients that send Accept-Encoding: gzip, and only above 1 KB, so small
# answers aren't touched. Level 6 is gzip's usual balance of size and CPU.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)

# ── Supabase REST helper ─────────────────────────────────────────────────────
SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://stwohmddmdwttasbyblt.supabase.co")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

def _supabase_headers(extra: dict | None = None) -> dict:
    """C15, 18 Sep 2026: send the Supabase key correctly (apikey for new-style
    keys; Bearer only for legacy eyJ… keys). New-style sb_ keys are rejected on
    Authorization: Bearer, which made _read_from_supabase return [] and blanked
    court hire for the 5-min cache TTL before a lucky retry refilled it."""
    h = {"apikey": SUPABASE_KEY}
    if SUPABASE_KEY.startswith("eyJ"):
        h["Authorization"] = f"Bearer {SUPABASE_KEY}"
    if extra:
        h.update(extra)
    return h

SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", SUPABASE_KEY)


def _service_headers(extra: dict | None = None) -> dict:
    """The service key, sent the way its format needs (C15): apikey always,
    Bearer only for a legacy eyJ… key. 10 Oct 2026: availability_cache is
    closed to the public key (it holds players' full names), so this server
    reads it with the service key."""
    key = SUPABASE_SERVICE_KEY or SUPABASE_KEY
    h = {"apikey": key}
    if key.startswith("eyJ"):
        h["Authorization"] = f"Bearer {key}"
    if extra:
        h.update(extra)
    return h


# ── players' names: full when signed in, "Tom E." otherwise ─────────────────
# 10 Oct 2026. Rosters in availability_cache carry full names. The app showed
# signed-out visitors "Tom E.", but this server sent everyone the full name,
# so anyone could read it from the response. Now the response itself is
# shortened unless the request carries a valid PickleMatch sign-in token
# (Authorization: Bearer, checked with Supabase by _caller_id). A failed check
# counts as signed out. Same rule as prog_short_name in the database and
# shortName in the app.
import hashlib
import time as _time

_signed_in_seen: dict[str, tuple[float, bool]] = {}


async def _signed_in(authorization: Optional[str]) -> bool:
    if not authorization or not authorization.lower().startswith("bearer "):
        return False
    k = hashlib.sha256(authorization.encode("utf-8")).hexdigest()
    now = _time.time()
    hit = _signed_in_seen.get(k)
    if hit and hit[0] > now:
        return hit[1]
    ok = bool(await _caller_id(authorization))
    if len(_signed_in_seen) > 5000:
        _signed_in_seen.clear()
    _signed_in_seen[k] = (now + (300 if ok else 30), ok)
    return ok


def _short_name(n) -> str:
    parts = str(n or "").split()
    if not parts:
        return "Player"
    return parts[0] if len(parts) == 1 else f"{parts[0]} {parts[-1][0].upper()}."


def _public_sessions(sessions):
    """Sessions with roster names shortened. A copy; the input is untouched."""
    out = []
    for s in sessions or []:
        roster = s.get("roster") if isinstance(s, dict) else None
        if isinstance(roster, list) and roster:
            s = {**s, "roster": [{**p, "name": _short_name(p.get("name"))} if isinstance(p, dict) else p
                                 for p in roster]}
        out.append(s)
    return out


def _public_venues(response):
    if not isinstance(response, dict):
        return response
    out = dict(response)
    out["venues"] = [{**v, "sessions": _public_sessions(v.get("sessions"))} if isinstance(v, dict) else v
                     for v in (response.get("venues") or [])]
    return out
# ── ids are checked before they go into a database address (12 Oct 2026) ──
# A user or session id is put into the Supabase address (?id=eq.<id>). Unchecked,
# a value carrying "&" could add filters of its own. Users are standard ids;
# hosted sessions are standard ids or short codes ("k3-x9ab").
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_SESSION_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def _user_id_ok(v) -> str:
    v = str(v or "")
    if not _UUID.match(v):
        raise HTTPException(status_code=400, detail="That isn't a valid account.")
    return v


def _session_id_ok(v) -> str:
    v = str(v or "")
    if not _SESSION_ID.match(v):
        raise HTTPException(status_code=400, detail="That isn't a valid session.")
    return v


_INTENT_ID = re.compile(r"^pi_[A-Za-z0-9]{8,64}$")


def _intent_id_ok(v) -> str:
    v = str(v or "")
    if not _INTENT_ID.match(v):
        raise HTTPException(status_code=400, detail="That isn't a valid payment.")
    return v


PROXY_URL = os.environ.get("PROXY_URL")  # e.g. http://user:pass@p.webshare.io:80


# ── the catalogue read, and the copy that covers a blip ─────────────────────
# F136, 21 Sep 2026: a single failed read made this return [], and the
# availability endpoint answered 200 with no venues in it — the app received a
# valid, empty answer and showed "no sessions" (22:44 on 21 Sep, and twice
# overnight). The catalogue was never the problem; both times it was full.
#
# So a read now RETRIES, and a read that still fails falls back to the last
# answer that worked, kept in memory and on disk so a restart keeps it. Serving
# a few minutes stale is right for a catalogue the scrape only refreshes daily,
# and is certainly better than an empty page.
#
# An empty answer is only ever served when Supabase genuinely returns no rows,
# which is a real state (and one watch_sessions.py on .206 reports).
_LAST_GOOD_PATH = "/app/.availability_snapshot.json"
_last_good: dict[str, list[dict]] = {}


def _remember(platform: str, rows: list[dict]) -> None:
    _last_good[platform] = rows
    # One file for every platform (14 Dec 2026). It held only the last
    # platform written, so once OpenSports rows were read too, each read
    # replaced the PlayByPoint snapshot that keeps Book up when Supabase
    # can't be reached.
    try:
        try:
            with open(_LAST_GOOD_PATH) as f:
                kept = json.load(f) or {}
        except Exception:
            kept = {}
        kept[platform] = rows
        with open(_LAST_GOOD_PATH, "w") as f:
            json.dump(kept, f)
    except Exception:
        pass                                  # a snapshot that cannot be written is not fatal


def _recall(platform: str) -> list[dict]:
    if _last_good.get(platform):
        return _last_good[platform]
    try:
        with open(_LAST_GOOD_PATH) as f:
            rows = (json.load(f) or {}).get(platform) or []
        if rows:
            _last_good[platform] = rows
        return rows
    except Exception:
        return []


async def _read_from_supabase(platform: str, attempts: int = 3) -> list[dict]:
    """Cached availability from Supabase. Retries, then the last good answer."""
    headers = _service_headers()
    url = f"{SUPABASE_URL}/rest/v1/availability_cache?select=data&platform=eq.{platform}"
    why = ""
    for attempt in range(1, attempts + 1):
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                rows = resp.json()
                result = [row["data"] for row in rows if row.get("data")]
                logger.info(f"Supabase {platform}: {len(rows)} raw rows → {len(result)} with data")
                if result:
                    _remember(platform, result)
                return result
            why = f"HTTP {resp.status_code}"
        except Exception as e:
            why = f"{type(e).__name__}: {e}"
        logger.warning(f"Supabase read {platform} attempt {attempt}/{attempts} failed ({why})")
        if attempt < attempts:
            await asyncio.sleep(0.5 * attempt)
    fallback = _recall(platform)
    logger.error(f"Supabase read error after {attempts} attempts ({why}) — "
                 + (f"serving the last good copy ({len(fallback)} venues)" if fallback
                    else "and there is no earlier copy to serve"))
    return fallback

# ── Slug map for saved venues ───────────────────────────────────────────────
# In-memory cache for live court fetches (facility_id+date -> {blocks, expires})
_live_courts_cache: dict[str, dict] = {}



VENUE_SURFACES: dict[int, list[str]] = {
    885: ["pickleball"],
    1557: ["standard_courts", "championship_courts"],
    1379: ["main_courts"],
    # 1783 removed: it held the bare string "Pickle4Real" where a list of
    # surfaces was required. The consumer below iterates this value, so
    # Pickle4Real requested thirteen single-character surfaces -- "P", "i",
    # "c", "k"... -- each answered by PBP with an empty 200 that is
    # indistinguishable from "fully booked". Not replaced with the correct
    # surfaces: patching this map venue-by-venue is the defect class Phase 2
    # removes. With no entry it falls through to discovery like the other 17
    # venues, which is strictly better than iterating a venue name.
}

# ── Venue identity ──────────────────────────────────────────────────────────
#
# Every venue comes from venue_registry, which reads the one list the site
# publishes (frontend public/venues.json). This file keeps no venue list.

def registry_slug(facility_id) -> str | None:
    """
    Slug for a FETCH path -- availability, court blocks, anything that goes
    out to PBP on a venue's behalf.

    Returns None for a facility the registry does not know AND for one that
    is delisted, so callers skip it. Never a default that would address
    another venue.

    Delisted must be excluded here specifically. venue_registry.resolve()
    resolves delisted venues on purpose, so historical favourites and past
    bookings still render a real name -- but resolving for DISPLAY and
    resolving for FETCHING are different questions. Using resolve() for both
    made /api/pbp/venue/1826 serve Pickleball Paradise with a live slug and
    fetch its availability, which is exactly what delisting is meant to
    stop. Use registry_name() when the caller only needs to label a
    historical reference.
    """
    v = venue_registry.resolve(facility_id)
    if isinstance(v, venue_registry.Venue) and v.status == "active":
        return v.slug
    return None


def registry_name(facility_id) -> str:
    """
    Display name for ANY registered facility, including delisted ones, so a
    historical reference reads 'Pickleball Paradise' rather than a bare id.
    Naming a venue is not the same as offering it.
    """
    v = venue_registry.resolve(facility_id)
    return v.name if isinstance(v, venue_registry.Venue) else f"Venue {facility_id}"


def active_slug_map() -> dict[int, str]:
    """{facility_id: slug} for every active venue -- replaces iterating
    PBP_SLUG_MAP, which was missing SportsWell and Pickleball Paradise."""
    return {v.facility_id: v.slug for v in venue_registry.active_venues()}


def bookable_slug(facility_id) -> str:
    """Slug for a booking path. Fails closed."""
    try:
        return venue_registry.get_bookable_venue(facility_id).slug
    except venue_registry.RegistryError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ── Helpers ─────────────────────────────────────────────────────────────────

def _sec_to_hhmm(sec: int) -> str:
    h = sec // 3600
    m = (sec % 3600) // 60
    return f"{h:02d}:{m:02d}"


def _hhmm_to_sec(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 3600 + int(m) * 60


async def _get_pbp_venues() -> list[dict]:
    """Get all saved PBP venues with slugs resolved."""
    cookies, user_id, _ = _load_session_with_env_fallback()
    if not cookies:
        return []

    venues = []
    try:
        async with PlayByPointAPI(cookies=cookies, club_slug="nplpickleball", proxy=PROXY_URL) as api:
            api._user_id = user_id
            facs = await api.preferred_facilities(user_id)
            seen = set()
            for f in facs:
                fid = f.get("id")
                if not fid or fid in seen:
                    continue
                seen.add(fid)
                slug = registry_slug(fid) or ""
                if not slug:
                    # Try to resolve from API
                    try:
                        data = await api._get_json(f"/api/facilities/{fid}")
                        if isinstance(data, dict):
                            facility = data.get("facility") or data
                            book_url = facility.get("book_url") or ""
                            slug = book_url.rstrip("/").split("/")[-1]
                    except Exception:
                        pass
                venues.append({
                    "id": fid,
                    "name": f.get("name", ""),
                    "slug": slug,
                    "platform": "playbypoint",
                })
    except Exception as e:
        logger.error(f"get_pbp_venues failed: {e}")

    return venues


async def _get_pbp_availability(
    facility_id: int,
    name: str,
    slug: str,
    target_date: date,
    from_sec: int,
    to_sec: int,
) -> dict:
    """Court slots + sessions for one PBP venue."""
    result = {
        "id": facility_id,
        "name": name,
        "slug": slug,
        "platform": "playbypoint",
        "court_blocks": [],
        "sessions": [],
        "error": None,
    }

    if not slug:
        result["error"] = "no_slug"
        return result

    cookies, user_id, _ = _load_session_with_env_fallback()
    if not cookies:
        result["error"] = "no_session"
        return result

    try:
        async with PlayByPointAPI(cookies=cookies, club_slug=slug, proxy=PROXY_URL) as api:
            api._user_id = user_id

            # Reviewed classification, not a name heuristic. Takes the
            # first court surface where a single one is needed; the old code
            # took the first surface merely CONTAINING "pickle", which is a
            # different and wrong test.
            import court_surfaces
            surface = None
            try:
                ct = await api.court_types(facility_id, kind=None)
                res = court_surfaces.resolve_surfaces(facility_id, ct or [])
                if res.unknown:
                    logger.warning(res.diagnostic())
                surface = res.court[0] if res.court else None
            except Exception as e:
                logger.warning("facility %s: surface resolution failed (%s)",
                               facility_id, e)
            if surface is None:
                # No "pickleball" default: PBP answers an unknown surface
                # with an empty 200 that is indistinguishable from a fully
                # booked venue.
                logger.warning("facility %s: no court surface, skipping",
                               facility_id)
                return []

            # Available hours.
            try:
                hours_data = await api.available_hours(
                    facility_id, target_date, surface=surface,
                )
                all_slots = (hours_data or {}).get("available_hours") or [] \
                    if isinstance(hours_data, dict) else (hours_data or [])

                # Build per-court slot map.
                court_slots: dict[str, list[int]] = {}
                # PBP's own shift label per second-offset. The same label
                # prices differently on weekends, so it is suffixed exactly as
                # fetch_court_blocks and live_courts do -- the cache is keyed
                # "{court_id}_{shift}".
                sec_shift_map: dict[int, str] = {}
                _is_weekend = target_date.weekday() >= 5
                for slot in all_slots:
                    if not isinstance(slot, dict) or not slot.get("available"):
                        continue
                    sec = slot.get("seconds_from_midnight")
                    if not isinstance(sec, (int, float)):
                        continue
                    if not (from_sec <= int(sec) < to_sec):
                        continue
                    _shift = slot.get("shift")
                    if _shift:
                        sec_shift_map[int(sec)] = (
                            f"{_shift}_weekend" if _is_weekend else _shift)
                    try:
                        courts = await api.available_courts(
                            facility_id, target_date,
                            int(sec), int(sec) + 1800, surface=surface,
                        )
                        for court in (courts or []):
                            cid = court.get("id") or court.get("name") or "?"
                            cname = court.get("name") or str(cid)
                            key = f"{cid}|{cname}"
                            court_slots.setdefault(key, []).append(int(sec))
                    except Exception:
                        pass

                # Find bookable blocks >=60 min.
                for court_key, secs in court_slots.items():
                    # The id is already in the key. It was computed, used to
                    # key the map and then dropped, so every block from this
                    # builder identified its court by NAME only -- while
                    # live_courts, the builder used for dates 14+ days out,
                    # included court_id. The frontend therefore sent an id for
                    # far dates and fell back to the name for near ones, which
                    # is most real traffic.
                    ccid, cname = court_key.split("|", 1)
                    secs_sorted = sorted(set(secs))
                    run_start = run_end = None
                    run_shift = None
                    for s in secs_sorted:
                        s_shift = sec_shift_map.get(s)
                        if run_start is None:
                            run_start = run_end = s
                            run_shift = s_shift
                        # Merge only while PBP's own shift label holds. A run
                        # spanning a shift boundary would carry one price
                        # across two tariffs.
                        elif s == run_end + 1800 and s_shift == run_shift:
                            run_end = s
                        else:
                            dur = (run_end - run_start) // 60 + 30
                            if dur >= 60:
                                result["court_blocks"].append({
                                    "court": cname,
                                    "court_id": ccid,
                                    "start": _sec_to_hhmm(run_start),
                                    "end": _sec_to_hhmm(run_end + 1800),
                                    "duration_min": dur,
                                    "shift": run_shift,
                                })
                            run_start = run_end = s
                            run_shift = s_shift
                    if run_start is not None:
                        dur = (run_end - run_start) // 60 + 30
                        if dur >= 60:
                            result["court_blocks"].append({
                                "court": cname,
                                "court_id": ccid,
                                "start": _sec_to_hhmm(run_start),
                                "end": _sec_to_hhmm(run_end + 1800),
                                "duration_min": dur,
                                "shift": run_shift,
                            })

                result["court_blocks"].sort(key=lambda x: (x["start"], x["court"]))

                # Price each block from the cached court/shift table, the same
                # way live_courts does.
                #
                # This replaces a stamping heuristic that fetched ONE price --
                # for court_blocks[0], on courts_data[0], over a fixed one-hour
                # window -- and then assigned it to every block at the venue
                # for the whole day. Observed live at The Rally on 2026-08-20:
                # browse showed $43.48/hr at 4pm, 5pm, 7pm, 8pm and 9pm, while
                # the 9pm primetime slot actually costs $60. $43.48 is not any
                # of that venue's cached prices (25 lowtime / 60 day / 60
                # primetime) -- it was simply whatever the first available hour
                # on an arbitrary court happened to cost. As the day advanced
                # the stamped value drifted, so the displayed price changed
                # without any price changing.
                #
                # It was also fetched with a real user_id, so one member's
                # rate could be stamped across every block another user
                # browsed.
                #
                # The invariant now: a block's price may only come from pricing
                # applicable to THAT block. No block inherits a price because
                # another block has one. A block with no cached entry stays
                # unpriced -- an absent price is recoverable, a confidently
                # wrong one is not.
                try:
                    _cache_rows = await _read_from_supabase("playbypoint")
                    _row = next((r for r in _cache_rows
                                 if r.get("id") == facility_id), {})
                    _court_prices = _row.get("court_prices", {}) or {}
                    for b in result["court_blocks"]:
                        cid, shift = b.get("court_id"), b.get("shift")
                        b["price"] = (_court_prices.get(f"{cid}_{shift}")
                                      if cid and shift else None)
                except Exception as e:
                    logger.debug("court price lookup failed for %s: %s", slug, e)
                    for b in result["court_blocks"]:
                        b.setdefault("price", None)

            except Exception as e:
                logger.debug(f"court slots failed for {slug}: {e}")

            # Sessions / programs.
            try:
                programs = await api._get_json(
                    "/api/public/clinics",
                    params={"search": "", "facility_id": facility_id},
                )
                clinic_stubs = (programs if isinstance(programs, list)
                                else (programs or {}).get("clinics") or [])
                today_str = target_date.isoformat()

                for stub in clinic_stubs:
                    program_slug = stub.get("slug") or ""
                    program_name = stub.get("name", "Session")
                    lessons = stub.get("sessions") or stub.get("clinic_lessons") or []

                    # The catalog may not include lesson dates — enrich first.
                    if program_slug and not any(l.get("lesson_date") for l in lessons):
                        try:
                            html = await api.program_detail_html(program_slug)
                            props = _extract_react_props_from_html(html)
                            enriched = (props.get("sessions")
                                        or props.get("clinic_lessons") or [])
                            if enriched:
                                lessons = enriched
                                program_name = props.get("name") or program_name
                        except Exception:
                            pass

                    today_lessons = [l for l in lessons
                                     if l.get("lesson_date") == today_str]

                    if not today_lessons:
                        continue

                    for lesson in today_lessons:
                        hs = lesson.get("hour_start", 0)
                        if not (from_sec <= hs < to_sec):
                            continue
                        capacity = lesson.get("capacity") or stub.get("capacity") or 0
                        player_count = lesson.get("player_count", 0)
                        spots_left = max(0, capacity - player_count) if capacity else None
                        if spots_left == 0:
                            continue
                        he = lesson.get("hour_end", hs + 3600)

                        price = ""
                        ind = lesson.get("individual_prices") or []
                        if ind:
                            amounts = [p.get("price", 0) for p in ind if p.get("price")]
                            if amounts:
                                price = f"${min(amounts):.0f}"
                        if not price:
                            pv = stub.get("price") or stub.get("fee")
                            if pv:
                                price = f"${float(pv):.0f}"

                        result["sessions"].append({
                            "title": program_name,
                            "type": stub.get("category") or "Session",
                            "start": _sec_to_hhmm(hs),
                            "end": _sec_to_hhmm(he),
                            "price": price,
                            "spots_left": spots_left,
                            "capacity": capacity,
                        })
            except Exception as e:
                logger.debug(f"sessions failed for {slug}: {e}")

    except Exception as e:
        result["error"] = str(e)[:80]

    return result


# ── Routes ──────────────────────────────────────────────────────────────────

async def _warm_single_date(target, supabase_data=None):
    """Pre-fill the in-memory cache for one date FROM STORED DATA.

    R0(a), 17 Sep 2026. This used to call PlayByPoint live for every venue
    (_get_pbp_availability): 21 venues x 7 dates every 10 minutes, all from
    this droplet. PlayByPoint's Cloudflare now refuses this droplet's address
    outright -- 403 on every request, public pages included -- so every warm
    produced a week with no courts and cached it, and players saw court hire
    blank for the whole week until the cache expired.

    Stored court blocks (availability_cache.data.by_date) are kept fresh by the
    scheduled court jobs, and the cache-miss path in pbp_availability already
    serves them. The warm now builds exactly that response, so a player gets
    the same courts whether the request hits the cache or misses it.

    Nothing the app shows is lost: the old call also fetched today's live
    sessions, but threw them away. _get_pbp_availability is deliberately left
    in place, unused, so this can be reverted by restoring this function alone.
    """
    date_str = target.isoformat()
    cache_key = f"availability:{date_str}:00:00:23:30:all"
    if _cache_get(cache_key):
        return
    try:
        if supabase_data is None:
            supabase_data = await _read_from_supabase("playbypoint")
        if not supabase_data:
            # A failed or empty read is not an empty catalogue. Caching it
            # would show a blank week for five minutes; leave the cache alone
            # and let the next request try the read itself.
            logger.warning(f"Warm skipped for {date_str}: no stored availability was read")
            return
        court_blocks_by_id = {r.get("id"): (r.get("by_date") or {}).get(date_str, [])
                              for r in supabase_data}
        output = []
        for r in supabase_data:
            vid = r.get("id")
            filtered_sessions = _lift_abouts(r.get("sessions", []))   # as pbp_availability: no descriptions
            output.append({"id": vid, "name": r.get("name"), "slug": r.get("slug"), "platform": "playbypoint", "court_blocks": court_blocks_by_id.get(vid, []), "sessions": filtered_sessions, "error": None})
        output.extend(_opensports_entries(await _read_from_supabase("opensports"), date_str))   # 14 Dec 2026
        response = {"date": date_str, "from": "00:00", "to": "23:30", "venues": output, "total_court_blocks": sum(len(v["court_blocks"]) for v in output), "total_sessions": sum(len(v["sessions"]) for v in output), "source": "live", "cached_count": len(output)}
        _cache_set(cache_key, response)
        logger.info(f"Cache warmed for {date_str}: {response['total_court_blocks']} blocks, {response['total_sessions']} sessions")
    except Exception as e:
        logger.error(f"Warm error for {target}: {e}")


async def _warm_cache():
    from datetime import date as date_type
    await asyncio.sleep(5)
    targets = [date_type.fromordinal(date_type.today().toordinal() + i) for i in range(7)]
    # One stored read per cycle, not one per date: every date is built from the
    # same rows. Read here rather than per date so a cycle is consistent.
    supabase_data = await _read_from_supabase("playbypoint")
    for t in targets:
        await _warm_single_date(t, supabase_data)
        await asyncio.sleep(3)

async def _cache_refresh_loop():
    """Refresh cache: 60 min overnight (10pm-6am), 10 min otherwise. Skips :00-:10 on even hours to avoid cron collision."""
    from datetime import datetime
    import zoneinfo
    mel = zoneinfo.ZoneInfo("Australia/Melbourne")
    while True:
        now = datetime.now(mel)
        if now.minute < 10 and now.hour % 2 == 0:
            await asyncio.sleep(60)
            continue
        interval = 3600 if (now.hour >= 22 or now.hour < 6) else 600
        await asyncio.sleep(interval)
        await _warm_cache()


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(_warm_cache())
    asyncio.create_task(_cache_refresh_loop())


@app.get("/api/health")
async def health():
    return {"status": "ok", "time": datetime.utcnow().isoformat()}


class RefreshCookiesRequest(BaseModel):
    pbp_cookies_json: str
    secret: str = ""


@app.post("/api/internal/refresh-cookies")
async def refresh_cookies(req: RefreshCookiesRequest):
    """Accept fresh PBP cookies pushed from the Windows machine.

    C3 / A1c, 17 Sep 2026: FAILS CLOSED. The request model has always carried
    a `secret`, but nothing checked it, and nginx passes this path through, so
    anyone who found it could replace this server's PlayByPoint session.

    A push is accepted only when INTERNAL_COOKIE_SECRET is set in this
    server's environment AND the request's `secret` matches it. With the
    variable unset -- the state on 17 Sep -- every push is refused, which is
    the intended default: nothing has used this endpoint in 30 days, and the
    only caller in any repository (refresh_cookies_server.py, unscheduled)
    writes /app/.pbp_cookies.json first, which this server already reads.

    The secret is never logged or echoed.
    """
    global _runtime_cookies, _runtime_user_id, _runtime_email
    import hmac
    expected = os.environ.get("INTERNAL_COOKIE_SECRET", "")
    supplied = req.secret or ""
    if not expected or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        logger.warning("refresh-cookies refused: %s",
                       "no INTERNAL_COOKIE_SECRET configured" if not expected else "secret did not match")
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        data = json.loads(req.pbp_cookies_json)
        cookies = data.get("cookies", {})
        user_id = data.get("user_id", 0)
        email = data.get("email", "")
        if not cookies:
            raise HTTPException(status_code=400, detail="No cookies in payload")
        _runtime_cookies = cookies
        _runtime_user_id = user_id
        _runtime_email = email
        logger.info(f"Runtime cookies refreshed for {email} ({len(cookies)} cookies)")
        return {"status": "ok", "email": email, "cookie_count": len(cookies)}
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON")


# ── PlayByPoint ─────────────────────────────────────────────────────────────

async def pbp_venues():
    """List all saved PBP venues from Supabase cache."""
    cached = await _read_from_supabase("playbypoint")
    venues = [
        {"id": r["id"], "name": r["name"], "slug": r["slug"], "platform": "playbypoint"}
        for r in cached if r.get("id")
    ]
    # Fallback to slug map if cache empty
    if not venues:
        venues = [
            {"id": fid, "name": registry_name(fid), "slug": slug, "platform": "playbypoint"}
            for fid, slug in active_slug_map().items()
        ]
    return {"venues": venues, "count": len(venues)}


BOOKING_SERVER_URL = os.environ.get("BOOKING_SERVER_URL", "https://booking.picklematch.com.au")


async def _personalise_prices(response, user_id):
    """
    Overlay `resolved_price` on sessions priced differently for this member.

    Pricing authority stays in booking_server, which owns the resolver and
    the affiliation data. Copying the matching rule here would recreate the
    divergence this work removed, where two endpoints held two versions of
    the same pricing logic and silently drifted apart.

    ONE batched call for the whole page, not one per session: forty cards
    cost a single request. It makes no PBP calls -- everything resolves
    from cached tiers and the member's stored affiliation.

    Enhancement, never a dependency. Any failure returns the response
    untouched, so the sessions page keeps working with public prices if the
    booking server is slow, down, or unreachable. Discovery must not break
    because personalisation did.

    Returns a COPY. The shared cache object is never mutated, so one user's
    price cannot leak into another's response.
    """
    if not user_id or not isinstance(response, dict):
        return response

    venues = response.get("venues") or []
    wanted = []
    for v in venues:
        fid = v.get("id")
        for s in (v.get("sessions") or []):
            if fid and s.get("lesson_id"):
                wanted.append({"lesson_id": s["lesson_id"], "facility_id": fid})
    if not wanted:
        return response

    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.post(
                f"{BOOKING_SERVER_URL}/api/resolve-prices",
                json={"user_id": user_id, "sessions": wanted},
                headers={"X-Internal-Key": SUPABASE_SERVICE_KEY or ""},
            )
        if r.status_code != 200:
            print(f"personalised pricing HTTP {r.status_code}: {r.text[:200]}", flush=True)
            return response
        resolved = (r.json() or {}).get("resolved") or {}
    except Exception as e:
        print(f"personalised pricing unavailable: {e}", flush=True)
        return response

    if not resolved:
        return response

    # Copy only what is modified; the rest is shared by reference.
    out = dict(response)
    new_venues = []
    for v in venues:
        sessions = v.get("sessions") or []
        if not any(str(s.get("lesson_id")) in resolved for s in sessions):
            new_venues.append(v)
            continue
        nv = dict(v)
        nv["sessions"] = [
            {**s, "resolved_price": resolved[str(s.get("lesson_id"))]}
            if str(s.get("lesson_id")) in resolved else s
            for s in sessions
        ]
        new_venues.append(nv)
    out["venues"] = new_venues
    return out


# ── Descriptions, read apart from the session list (6 Nov 2026) ────────────
# Production, Slow 4G: /api/pbp/availability was 188 KB compressed (about 2 MB
# of data) and took 3.1 s. Three quarters of it was descriptions: each
# session carried its programme's description twice (description_html, up to
# 5000 characters, and description), repeated for every night of the
# fortnight. Without them the list is about 60 KB compressed.
#
# Each session now carries `about`, a key made from the description itself,
# so it doesn't change between scrapes and the app can keep what it has read.
# The app reads the one it needs from /api/pbp/abouts when a session's sheet
# opens.
_abouts: dict[str, dict] = {}
_abouts_reread_at = 0.0


def _about_key(html: str, plain: str) -> str:
    return hashlib.sha1(f"{html}\x00{plain}".encode()).hexdigest()[:12]


def _lift_abouts(sessions):
    """Copies of the sessions with descriptions swapped for an `about` key."""
    if len(_abouts) > 5000:   # old descriptions pile up over months; they're read again on demand
        _abouts.clear()
    out = []
    for s in sessions or []:
        if not isinstance(s, dict):
            out.append(s)
            continue
        html = s.get("description_html") or ""
        plain = s.get("description") or ""
        # OpenSports descriptions are markdown (14 Dec 2026). A PBP session has
        # none, so its key is made exactly as before.
        md = s.get("description_md") or ""
        s = {k: v for k, v in s.items() if k not in ("description", "description_html", "description_md")}
        if html or plain or md:
            key = _about_key(html, plain + ("\x00" + md if md else ""))
            _abouts[key] = {"description": plain or None, "description_html": html or None,
                            "description_md": md or None}
            s["about"] = key
        out.append(s)
    return out


def _opensports_entries(rows, date_str: Optional[str] = None):
    """OpenSports groups as venues of the availability list (14 Dec 2026).

    fetch_opensports.py (its own repo) saves one availability_cache row per
    group, `os-<groupId>`, platform 'opensports', with sessions in the PBP
    shape. They join the same list as PlayByPoint's, so Book and the feed show
    both alike; the app keys them to venues.json by id. No court hire.

    A session the scraper marked `duplicate_of` is also listed on PlayByPoint
    (same date, start and price) and is left out: the PBP copy shows
    (Blake, 14 Dec: PBP by default).

    Court hire (14 Dec 2026): a club whose courts are booked on SportLogic
    (fetch_sportlogic.py) keeps them in the row's by_date, as PlayByPoint
    venues do; the requested day's blocks are passed through. No date: none."""
    out = []
    for r in rows or []:
        vid = r.get("id")
        if not isinstance(vid, str) or not vid.startswith("os-"):
            continue
        sessions = [s for s in (r.get("sessions") or [])
                    if isinstance(s, dict) and not s.get("duplicate_of")]
        blocks = (r.get("by_date") or {}).get(date_str, []) if date_str else []
        out.append({"id": vid, "name": r.get("name"), "slug": r.get("slug"),
                    "platform": "opensports", "court_blocks": blocks if isinstance(blocks, list) else [],
                    "sessions": _lift_abouts(sessions), "error": None})
    return out


@app.get("/api/pbp/abouts")
async def pbp_abouts(
    keys: Optional[str] = Query(None, description="Comma-separated about keys (up to 50)"),
):
    """Session descriptions by the `about` key /api/pbp/availability gives."""
    wanted = [k for k in (keys or "").split(",") if re.fullmatch(r"[0-9a-f]{12}", k)][:50]
    global _abouts_reread_at
    if any(k not in _abouts for k in wanted) and _time.time() - _abouts_reread_at > 60:
        # After a restart, or a key from a newer scrape: read them again, at
        # most once a minute (an unknown key mustn't cost a read every time)
        _abouts_reread_at = _time.time()
        for r in await _read_from_supabase("playbypoint"):
            _lift_abouts(r.get("sessions") or [])
        _opensports_entries(await _read_from_supabase("opensports"))
    return {k: _abouts[k] for k in wanted if k in _abouts}


@app.get("/api/pbp/availability")
async def pbp_availability(
    date: Optional[str] = Query(None, description="YYYY-MM-DD, default today"),
    from_time: str = Query("16:00", alias="from"),
    to_time: str = Query("23:00", alias="to"),
    venue_ids: Optional[str] = Query(None, description="Comma-separated IDs, default all saved"),
    # Named pm_user_id, not the obvious alternative:
    # _load_session_with_env_fallback() below rebinds that shorter name to
    # the PBP scraper id, which silently replaced the parameter on the
    # cache-miss path. Personalisation therefore worked on a cache hit and
    # failed on a miss, which is why it appeared intermittent.
    pm_user_id: Optional[str] = Query(None, alias="user_id",
                                      description="PickleMatch user, for personalised pricing"),
    authorization: Optional[str] = Header(None),
):
    """
    Get court blocks + sessions for PBP venues from the Supabase cache.

    Roster names are full only for a signed-in caller (10 Oct 2026; see
    _signed_in).

    NOTE (18 Sep 2026): despite the old wording here, this endpoint does NO
    live PlayByPoint calls. Court data is fetched once by GitHub Actions
    (fetch_court_blocks.py) and the geo droplet, written to availability_cache,
    and this endpoint only READS it. The `"source": "live"` field below is a
    historical label, not a live fetch. .117 is Cloudflare-blocked and cannot
    fetch live anyway; its job here is to read Supabase and apply per-user
    pricing (_personalise_prices), which the anon key cannot do from the app.

    When `user_id` is supplied, sessions where that member's price differs
    gain a `resolved_price`. `price` is never modified, so callers read
    `resolved_price ?? price` and anonymous responses are untouched.

    `user_id` is an identity SELECTOR, not an authenticated claim -- anyone
    could pass another user's id. Acceptable here because the endpoint
    performs no writes and exposes no credentials or payment data; the only
    consequence is seeing which cached price another account would be
    shown. Matching the existing /api/pbp/connect pattern. Hardening API
    identity is a separate change, not one to make inside a pricing fix.
    """
    target_date = (datetime.strptime(date, "%Y-%m-%d").date()
                   if date else datetime.today().date())
    date_str = target_date.isoformat()
    from_sec = _hhmm_to_sec(from_time)
    to_sec = _hhmm_to_sec(to_time)

    # PlayByPoint ids are numbers; OpenSports groups are "os-<groupId>" (14 Dec 2026).
    wanted_ids = [i.strip() for i in venue_ids.split(",") if i.strip()] if venue_ids else None
    ids_filter = {int(i) for i in wanted_ids if i.isdigit()} if wanted_ids is not None else None
    os_filter = {i for i in wanted_ids if re.fullmatch(r"os-\d+", i)} if wanted_ids is not None else None
    cache_key = f"availability:{date_str}:{from_time}:{to_time}:{venue_ids or 'all'}"

    # Check in-memory cache first
    cached_result = _cache_get(cache_key)
    if cached_result:
        # AFTER the cache read, never before: the cache key has no user in
        # it, so personalising anything that gets stored would serve one
        # member's price to everyone.
        result = await _personalise_prices(cached_result, pm_user_id)
        return result if await _signed_in(authorization) else _public_venues(result)

    slug_map = {k: v for k, v in active_slug_map().items() if ids_filter is None or k in ids_filter}

    cookies, user_id, _ = _load_session_with_env_fallback()

    # Read court blocks from Supabase by_date (populated by GitHub Actions)
    court_blocks_by_id = {}

    # Fetch sessions from Supabase cache
    supabase_data = await _read_from_supabase("playbypoint")
    for r in supabase_data:
        vid = r.get("id")
        by_date_data = r.get("by_date", {})
        court_blocks_by_id[vid] = by_date_data.get(date_str, [])
    if ids_filter is not None:
        supabase_data = [r for r in supabase_data if r.get("id") in ids_filter]

    output = []
    # OpenSports groups after PlayByPoint's venues (_opensports_entries).
    os_rows = [] if os_filter == set() else await _read_from_supabase("opensports")
    os_entries = [v for v in _opensports_entries(os_rows, date_str) if os_filter is None or v["id"] in os_filter]
    for r in supabase_data:
        vid = r.get("id")
        all_sessions = r.get("sessions", [])
        # Return all dates' sessions, frontend filters by date. Without their
        # descriptions, which are read by key from /api/pbp/abouts (_lift_abouts).
        filtered_sessions = _lift_abouts(all_sessions)
        output.append({
            "id": vid,
            "name": r.get("name"),
            "slug": r.get("slug"),
            "platform": "playbypoint",
            "court_blocks": court_blocks_by_id.get(vid, []),
            "sessions": filtered_sessions,
            "error": None,
        })
    output.extend(os_entries)

    response = {
        "date": date_str,
        "from": from_time,
        "to": to_time,
        "venues": output,
        "total_court_blocks": sum(len(v["court_blocks"]) for v in output),
        "total_sessions": sum(len(v["sessions"]) for v in output),
        "source": "live",
        "cached_count": len(output),
    }

    _cache_set(cache_key, response)
    # Personalise only the copy being returned. The object handed to
    # _cache_set above stays public.
    result = await _personalise_prices(response, pm_user_id)
    return result if await _signed_in(authorization) else _public_venues(result)


@app.get("/api/pbp/venue/{facility_id}")
async def pbp_single_venue(
    facility_id: int,
    date: Optional[str] = Query(None),
    from_time: str = Query("00:00", alias="from"),
    to_time: str = Query("23:30", alias="to"),
    authorization: Optional[str] = Header(None),
):
    """Get availability for a single PBP venue from Supabase cache. Roster
    names are full only for a signed-in caller (10 Oct 2026)."""
    target_date = (datetime.strptime(date, "%Y-%m-%d").date()
                   if date else datetime.today().date())
    date_str = target_date.isoformat()
    from_sec = _hhmm_to_sec(from_time)
    to_sec = _hhmm_to_sec(to_time)

    cached = await _read_from_supabase("playbypoint")
    for r in cached:
        if r.get("id") == facility_id:
            by_date = r.get("by_date", {})
            all_blocks = by_date.get(date_str, [])
            filtered_blocks = [
                b for b in all_blocks
                if from_sec <= _hhmm_to_sec(b["start"]) < to_sec
            ]
            filtered_sessions = [
                s for s in r.get("sessions", [])
                if s.get("date") == date_str
                and from_sec <= _hhmm_to_sec(s["start"]) < to_sec
            ]
            if not await _signed_in(authorization):
                filtered_sessions = _public_sessions(filtered_sessions)
            return {
                "id": facility_id,
                "name": r.get("name"),
                "slug": r.get("slug"),
                "platform": "playbypoint",
                "court_blocks": filtered_blocks,
                "sessions": filtered_sessions,
                "error": None,
            }

    return {
        "id": facility_id,
        "name": registry_name(facility_id),
        "slug": registry_slug(facility_id) or "",
        "platform": "playbypoint",
        "court_blocks": [],
        "sessions": [],
        "error": "not_in_cache",
    }


# /api/all was removed (12 Oct 2026): it called a function that no longer exists
# and failed on every request; nothing in the app uses it.

# ── PBP Booking ───────────────────────────────────────────────────────────────

# /api/pbp/validate was removed (12 Oct 2026): it took any email and password,
# tried them on PlayByPoint and returned the session cookies, with no sign-in
# and no limit. Nothing has ever called it; connecting an account goes through
# /api/pbp/connect to the booking server, which checks and saves the login.

class CourtBookingRequest(BaseModel):
    user_id: str
    facility_id: int
    date: str           # YYYY-MM-DD
    start_time: str     # HH:MM
    end_time: str       # HH:MM
    court_name: str     # e.g. "Court 1"
    payment_method: str = "card"


def _hhmm_to_sec(hhmm: str) -> int:
    """Convert HH:MM to seconds from midnight."""
    h, m = map(int, hhmm.split(':'))
    return h * 3600 + m * 60


@app.post("/api/pbp/book_court")
async def pbp_book_court(req: CourtBookingRequest, authorization: Optional[str] = Header(None)):
    """
    Book a court hire slot on PBP using stored user session cookies.
    """
    # 10 Oct 2026: the caller must BE this player. This used to trust the
    # user_id in the body, so anyone who knew a player's id could book with
    # their saved PlayByPoint login. The app books through the booking server
    # (authFetch), not here; this keeps the old path from being misused.
    caller = await _caller_id(authorization)
    if not caller or caller != req.user_id:
        raise HTTPException(status_code=401, detail="Please sign in again to book.")
    # Fetch user's stored PBP cookies from Supabase.
    try:
        headers = {
            "apikey": SUPABASE_KEY,
        }
        url = f"{SUPABASE_URL}/rest/v1/pbp_credentials?user_id=eq.{req.user_id}&select=pbp_cookies,pbp_user_id,is_connected"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            rows = resp.json() if resp.status_code == 200 else []
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not fetch credentials: {e}")

    if not rows:
        raise HTTPException(status_code=401, detail="PBP account not connected. Please connect in Profile settings.")

    row = rows[0]
    cookies = row.get("pbp_cookies")
    pbp_user_id = row.get("pbp_user_id")
    if not cookies or not pbp_user_id:
        raise HTTPException(status_code=401, detail="PBP session not yet active. Please run the sync script or wait a few minutes.")

    try:
        slug = bookable_slug(req.facility_id)
        target_date = datetime.strptime(req.date, "%Y-%m-%d").date()
        start_sec = _hhmm_to_sec(req.start_time)
        end_sec = _hhmm_to_sec(req.end_time)

        async with PlayByPointAPI(cookies=cookies, club_slug=slug, proxy=PROXY_URL) as api:
            api._user_id = pbp_user_id

            # Reviewed classification, not a name heuristic.
            import court_surfaces
            ct = await api.court_types(req.facility_id, kind=None)
            res = court_surfaces.resolve_surfaces(req.facility_id, ct or [])
            if res.unknown:
                logger.warning(res.diagnostic())
            if not res.court:
                raise HTTPException(
                    status_code=400,
                    detail=f"no court surfaces at facility {req.facility_id}")
            surface = res.court[0]

            # Get court ID for the requested court name.
            courts = await api.available_courts(
                req.facility_id, target_date,
                start_sec, start_sec + 1800,
                surface=surface,
            )
            court_id = None
            for c in (courts or []):
                if c.get("name", "").lower() == req.court_name.lower():
                    court_id = c.get("id")
                    break

            if not court_id:
                raise HTTPException(
                    status_code=404,
                    detail=f"Court '{req.court_name}' not found or no longer available."
                )

            # Make the real booking — CSRF token fetched live via proxy.
            result = await api.book_court(
                court_id=court_id,
                day=target_date,
                start_seconds=start_sec,
                end_seconds=end_sec,
                user_id=pbp_user_id,
                payment_method=req.payment_method,
                dry_run=False,
            )

            return {
                "success": True,
                "message": "Court booked!",
                "booking": result,
            }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Booking failed: {e}")



    user_id: str
    lesson_id: int
    clinic_id: int
    plan_id: Optional[int] = None
    program_slug: Optional[str] = None


@app.post("/api/pbp/book")
async def pbp_book(req: BookingRequest, authorization: Optional[str] = Header(None)):
    """
    Book a PBP session on behalf of a user using their stored session cookies.
    Requires the user to have connected their PBP account via the profile page.
    """
    # 10 Oct 2026: the caller must BE this player. This used to trust the
    # user_id in the body, so anyone who knew a player's id could book with
    # their saved PlayByPoint login. The app books through the booking server
    # (authFetch), not here; this keeps the old path from being misused.
    caller = await _caller_id(authorization)
    if not caller or caller != req.user_id:
        raise HTTPException(status_code=401, detail="Please sign in again to book.")
    # Fetch user's stored PBP cookies from Supabase.
    try:
        headers = {
            "apikey": SUPABASE_KEY,
        }
        url = f"{SUPABASE_URL}/rest/v1/pbp_credentials?user_id=eq.{req.user_id}&select=pbp_cookies,pbp_user_id,is_connected,session_valid_until"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            rows = resp.json() if resp.status_code == 200 else []
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not fetch user credentials: {e}")

    if not rows:
        raise HTTPException(status_code=401, detail="PBP account not connected. Please connect your account in Profile settings.")

    row = rows[0]
    cookies = row.get("pbp_cookies")
    pbp_user_id = row.get("pbp_user_id")
    if not cookies or not pbp_user_id:
        raise HTTPException(status_code=401, detail="PBP session not yet active. Please run the sync script or wait a few minutes.")

    # Use the stored cookies to make the booking.
    try:
        # Was: req.program_slug or PBP_SLUG_MAP.get(req.clinic_id, "")
        # -- a CLINIC id looked up in a FACILITY map. Clinic ids are
        # six-figure (226121, 179528); facility ids are 597-1883, so that
        # lookup could never match and always yielded "". Behaviour is
        # unchanged; the type confusion is not carried into the registry.
        slug = req.program_slug or ""
        async with PlayByPointAPI(cookies=cookies, club_slug=slug, proxy=PROXY_URL) as api:
            api._user_id = pbp_user_id

            # Get plan_id if not provided.
            plan_id = req.plan_id
            if not plan_id:
                lesson_data = await api._get_json(f"/api/public/clinics/{req.clinic_id}")
                prices = (lesson_data or {}).get("prices") or []
                packages = (lesson_data or {}).get("packages") or []
                all_plans = prices + packages
                # Pick lowest-price non-hidden single-session plan.
                single = [p for p in all_plans if p.get("lessons") == 1 and not p.get("hidden") and p.get("available_for_players")]
                if not single:
                    single = [p for p in all_plans if not p.get("hidden") and p.get("available_for_players")]
                if not single:
                    raise HTTPException(status_code=400, detail="No available booking plan found for this session.")
                plan_id = sorted(single, key=lambda p: p.get("price", 999))[0]["id"]

            # Make the real booking using the HAR-verified method.
            result = await api.book_program(
                clinic_id=req.clinic_id,
                plan_id=plan_id,
                clinic_lesson_ids=[req.lesson_id],
                program_slug=slug,
                payment_method="card",
                dry_run=False,
            )

            return {
                "success": True,
                "message": "Booking confirmed!",
                "booking": result,
            }

    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Booking failed: {e}")
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Booking failed: {e}")


# ── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(
        "api_server:app",
        host="0.0.0.0",
        port=port,
        reload=False,
        log_level="info",
    )


# ─── PBP Account Connect ──────────────────────────────────────────────────────

class ConnectRequest(BaseModel):
    user_id: str
    email: str
    password: str


@app.post("/api/pbp/connect")
async def pbp_connect(req: ConnectRequest, authorization: Optional[str] = Header(None)):
    # C9b, 18 Sep 2026: this server (.117) is Cloudflare-blocked and cannot
    # reach PlayByPoint, so account connection is done on the booking server
    # (.206), which is not blocked. We forward the request there and return its
    # response unchanged, so the app -- which still calls this URL -- needs no
    # change. The booking server does the login, stores pbp_credentials, and
    # syncs memberships/rating. See booking_server.py /api/pbp/connect.
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            # F129: pass the player's sign-in token through, so the booking server's
            # guard can confirm the account being linked is the caller's own.
            r = await client.post(
                f"{BOOKING_SERVER_URL}/api/pbp/connect",
                json={"user_id": req.user_id, "email": req.email, "password": req.password},
                headers={"Authorization": authorization} if authorization else None,
            )
    except Exception as e:
        raise HTTPException(status_code=502, detail="Connect service unavailable, please try again.")
    # pass the booking server's status + body straight back to the app
    if r.status_code >= 400:
        detail = "Could not connect account."
        try:
            detail = r.json().get("detail", detail)
        except Exception:
            pass
        raise HTTPException(status_code=r.status_code, detail=detail)
    try:
        return r.json()
    except Exception:
        return {"success": True}

# ── Live session fetch for extended dates ─────────────────────────────────────
def _extract_tiers(records):
    """
    Shape PBP pricing records for the resolver.

    Field selection only -- no pricing decision is made here. Which tier
    applies to a user is decided solely by the resolver in booking_server,
    and this endpoint deliberately holds no part of that rule.

    Mirrors the scraper's shaping in push_to_supabase.py. The two live in
    separate repositories on separate hosts and cannot share code; keeping
    them consistent is a small, visible cost, and far preferable to a second
    copy of the matching logic.
    """
    out = []
    for r in (records or []):
        if not isinstance(r, dict) or r.get("hidden"):
            continue
        raw = r.get("price")
        if raw is None or isinstance(raw, bool):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        tier = {"price": value, "player_category": r.get("player_category")}
        # lesson_unit must be carried: the resolver uses it to decide whether
        # a programme-level price may be shown as a session price, and
        # excludes anything unlabelled. Omitting it here meant live-scraped
        # programme pricing was silently ineligible.
        for key in ("allowed_affiliations", "lessons", "lesson_unit",
                    "lesson_details", "time_unit",
                    "time_range_start", "time_range_end"):
            if r.get(key) is not None:
                tier[key] = r.get(key)
        out.append(tier)
    return out


async def _personalise_live_sessions(sessions, user_id):
    """
    Overlay `resolved_price` on live-scraped sessions.

    Sends the tiers inline: these sessions were scraped just now and need
    not be in availability_cache, so the resolver could not look them up.

    Same batch endpoint and same frozen resolver as cached discovery, so
    both paths price identically. An enhancement, never a dependency --
    any failure returns the sessions untouched, because "search my member
    venues" must keep working even when personalisation cannot.
    """
    if not user_id or not sessions:
        return sessions

    payload = [{"lesson_id": s["lesson_id"], "facility_id": s["facility_id"],
                "price": s.get("price"), "price_tiers": s.get("price_tiers") or []}
               for s in sessions if s.get("lesson_id") and s.get("facility_id")]
    if not payload:
        return sessions

    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.post(
                f"{BOOKING_SERVER_URL}/api/resolve-prices",
                json={"user_id": user_id, "sessions": payload},
                headers={"X-Internal-Key": SUPABASE_SERVICE_KEY or ""},
            )
        if r.status_code != 200:
            # Logged, not silent: a non-2xx here previously produced exactly
            # the same observable result as "this member has no discount",
            # which made a broken call indistinguishable from correct
            # behaviour.
            print(f"live_sessions personalisation HTTP {r.status_code}: {r.text[:200]}", flush=True)
            return sessions
        resolved = (r.json() or {}).get("resolved") or {}
    except Exception as e:
        print(f"live_sessions personalisation unavailable: {e}", flush=True)
        return sessions

    for s in sessions:
        hit = resolved.get(str(s.get("lesson_id")))
        if hit:
            s["resolved_price"] = hit
    return sessions


@app.get("/api/live_sessions")
async def live_sessions(
    facility_ids: str = Query(...),  # comma-separated facility IDs
    date: str = Query(...),          # YYYY-MM-DD
    # Named pm_user_id, not the obvious alternative: this function once bound
    # that shorter name to the PBP scraper id, which silently overwrote the
    # parameter and sent PBP's numeric id to the pricing service.
    pm_user_id: Optional[str] = Query(None, alias="user_id",
                                      description="PickleMatch user, for personalised pricing"),
    authorization: Optional[str] = Header(None),
):
    """
    "Search my member venues": every session at these venues on one date.
    Roster names are full only for a signed-in caller (10 Oct 2026).

    F130, 20 Sep 2026: this server (.117) is Cloudflare-blocked from PlayByPoint
    (403 on every request), so the fetch that used to live here returned no
    sessions at all. The booking server (.206), which PlayByPoint accepts, now
    does the fetch (/api/live_sessions_raw, live_sessions_206.py) and returns
    sessions in exactly the shape this endpoint always built. Member pricing
    stays here, unchanged. Same move as account linking (C9b).
    """
    target_date = datetime.strptime(date, "%Y-%m-%d").date()
    date_str = target_date.isoformat()

    all_sessions = []
    try:
        async with httpx.AsyncClient(timeout=75.0) as client:
            r = await client.get(
                f"{BOOKING_SERVER_URL}/api/live_sessions_raw",
                params={"facility_ids": facility_ids, "date": date_str},
                headers={"X-Internal-Key": SUPABASE_SERVICE_KEY or ""},
            )
        if r.status_code == 200:
            all_sessions = (r.json() or {}).get("sessions") or []
        else:
            print(f"live_sessions: booking server HTTP {r.status_code}: {r.text[:200]}", flush=True)
    except Exception as e:
        print(f"live_sessions: booking server unavailable: {e}", flush=True)

    all_sessions = await _personalise_live_sessions(all_sessions, pm_user_id)
    if not await _signed_in(authorization):
        all_sessions = _public_sessions(all_sessions)
    return {"sessions": all_sessions, "date": date_str, "fetched_at": datetime.utcnow().isoformat()}

# ── Announcements ─────────────────────────────────────────────────────────────
@app.get("/api/announcements/{facility_id}")
async def get_announcements(facility_id: int):
    """Get announcements for a specific facility."""
    headers = {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
    }
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{SUPABASE_URL}/rest/v1/announcements",
            params={
                "facility_id": f"eq.{facility_id}",
                # Newest first by when it arrived. `announcement_id` is
                # abs(hash(...)) in fetch_announcements_gmail.py, so ordering
                # by it was effectively random. `hidden` is the What's On off
                # switch; the venue page should honour it too.
                "hidden": "eq.false",
                "select": "announcement_id,title,date_str,body_html,body_text,url,fetched_at",
                "order": "fetched_at.desc",
                "limit": "20",
            },
            headers=headers,
        )
    return {"announcements": resp.json() if resp.status_code == 200 else []}

@app.get("/api/live_courts")
async def live_courts(
    facility_id: int = Query(...),
    date: str = Query(...),  # YYYY-MM-DD
):
    """Fetch court blocks live from PBP for a specific venue and date."""
    from datetime import date as date_type
    import asyncio
    try:
        target_date = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Use a date like 2026-11-02.")
    # Only the dates this is for (12 Oct 2026). The app asks here for days 14+
    # ahead, beyond the nightly cache; each request goes to PlayByPoint as the
    # scraper's account, so dates it never needs (past, near, years out) are
    # refused instead of fetched. 12 days, not 14, leaves room for time zones.
    ahead = (target_date - datetime.utcnow().date()).days
    if ahead < 12 or ahead > 180:
        raise HTTPException(status_code=400, detail="Live court lookups are for 14 to 180 days ahead.")
    slug = registry_slug(facility_id)
    if not slug:
        return {"court_blocks": [], "date": date, "error": "Unknown facility"}

    # Check in-memory cache (30 min TTL)
    import time
    cache_key = f"{facility_id}:{date}"
    cached = _live_courts_cache.get(cache_key)
    if cached and cached["expires"] > time.time():
        return {"court_blocks": cached["blocks"], "date": date, "facility_id": facility_id, "fetched_at": cached["fetched_at"], "cached": True}

    try:
        with open("/app/.pbp_cookies.json") as f:
            cookie_data = json.load(f)
        cookies = cookie_data.get("cookies", {})
        user_id = cookie_data.get("user_id", 0)
    except Exception:
        cookies = {}
        user_id = 0
    try:
        async with PlayByPointAPI(cookies=cookies, club_slug=slug, proxy=PROXY_URL) as api:
            api._user_id = user_id
            # Get surface type
            # Reviewed classification, not VENUE_SURFACES (3 of 21 venues,
            # one entry malformed) nor the "pickle" name heuristic. Both are
            # gone. Unfiltered on purpose: kind=reservation hides
            # members_only and training_court.
            import court_surfaces
            try:
                ct = await api.court_types(facility_id, kind=None)
                res = court_surfaces.resolve_surfaces(facility_id, ct or [])
                if res.unknown:
                    logger.warning(res.diagnostic())
                surfaces = res.court
            except Exception as e:
                logger.warning("facility %s: surface resolution failed (%s)",
                               facility_id, e)
                surfaces = []
            if not surfaces:
                # No fallback to "pickleball". Most venues do not have that
                # surface, and PBP answers an unknown surface with an empty
                # 200 that reads as "fully booked" -- the failure this whole
                # layer exists to remove. Return nothing, visibly.
                return {"court_blocks": [], "date": date,
                        "facility_id": facility_id,
                        "error": "no_court_surfaces"}
            court_slots: dict = {}
            sec_shift_map: dict = {}
            for surface in surfaces:
                try:
                    hours_data = await api.available_hours(facility_id, target_date, surface=surface)
                    all_slots = (hours_data or {}).get("available_hours", []) if isinstance(hours_data, dict) else []
                    valid_secs = []
                    for s in all_slots:
                        if not (isinstance(s, dict) and s.get("available")
                                and isinstance(s.get("seconds_from_midnight"), (int, float))):
                            continue
                        sec = int(s["seconds_from_midnight"])
                        valid_secs.append(sec)
                        # PBP tells us the real shift directly -- no need to guess from time of day.
                        # Same shift label can mean a different real price on weekends
                        # (e.g. a weekend special), so tag with weekday/weekend to avoid
                        # weekday and weekend prices colliding under one cache key.
                        real_shift = s.get("shift")
                        if real_shift:
                            if target_date.weekday() >= 5:
                                real_shift = f"{real_shift}_weekend"
                            sec_shift_map[sec] = real_shift
                    for sec in valid_secs:
                        try:
                            courts = await api.available_courts(facility_id, target_date, sec, sec + 1800, surface=surface)
                            for court in (courts or []):
                                cid = court.get("id") or court.get("name") or "?"
                                cname = court.get("name") or str(cid)
                                key = f"{cid}|{cname}"
                                court_slots.setdefault(key, []).append(sec)
                            await asyncio.sleep(0.3)
                        except Exception:
                            pass
                except Exception:
                    pass
            # Convert to blocks -- split at real shift boundaries (a run of
            # slots is only merged while PBP's own shift label stays the same,
            # so a 3pm-5pm run spanning lowtime->primetime becomes two blocks
            # instead of being priced under a single wrong guessed shift).
            def sec_to_hhmm(sec):
                return f"{int(sec)//3600:02d}:{(int(sec)%3600)//60:02d}"
            blocks = []
            for court_key, secs in court_slots.items():
                parts = court_key.split("|", 1)
                court_id = parts[0]
                cname = parts[1] if len(parts) > 1 else court_key
                secs_sorted = sorted(set(secs))
                run_start = run_end = None
                run_shift = None
                for s in secs_sorted:
                    s_shift = sec_shift_map.get(s)
                    if run_start is None:
                        run_start = run_end = s
                        run_shift = s_shift
                    elif s == run_end + 1800 and s_shift == run_shift:
                        run_end = s
                    else:
                        dur = (run_end - run_start) // 60 + 30
                        if dur >= 60:
                            blocks.append({"court": cname, "court_id": court_id, "start": sec_to_hhmm(run_start), "end": sec_to_hhmm(run_end + 1800), "duration_min": dur, "price": None, "shift": run_shift})
                        run_start = run_end = s
                        run_shift = s_shift
                if run_start is not None:
                    dur = (run_end - run_start) // 60 + 30
                    if dur >= 60:
                        blocks.append({"court": cname, "court_id": court_id, "start": sec_to_hhmm(run_start), "end": sec_to_hhmm(run_end + 1800), "duration_min": dur, "price": None, "shift": run_shift})
            # Get prices from cache -- keyed by court_id + REAL PBP shift, same
            # scheme fetch_court_blocks.py now uses.
            try:
                supabase_data = await _read_from_supabase("playbypoint")
                cached = next((r for r in supabase_data if r.get("id") == facility_id), {})
                court_prices = cached.get("court_prices", {})
                for block in blocks:
                    cid = block["court_id"]
                    shift = block.get("shift")
                    block["price"] = court_prices.get(f"{cid}_{shift}") if shift else None
            except Exception:
                pass
            import time as _time
            _live_courts_cache[f"{facility_id}:{date}"] = {"blocks": blocks, "expires": _time.time() + 1800, "fetched_at": datetime.utcnow().isoformat()}
            return {"court_blocks": blocks, "date": date, "facility_id": facility_id, "fetched_at": datetime.utcnow().isoformat()}
    except Exception as e:
        return {"court_blocks": [], "date": date, "error": str(e)[:200]}

# ── Stripe ────────────────────────────────────────────────────────────────────

# ══ WHO IS CALLING, AND WHEN IS MELBOURNE ═══════════════════════════════════
# The payment routes trusted their body: the payer, the host and the amount
# all came from the phone, and capture/cancel had no caller at all. From the
# live-session audit (5 Oct 2026). Each route now asks Supabase whose sign-in
# came with the request, and reads everything about the session from the
# session itself.

try:
    from zoneinfo import ZoneInfo
    _MELB = ZoneInfo("Australia/Melbourne")
except Exception:  # no tz database on the host
    _MELB = None


def _melbourne_now() -> datetime:
    """Melbourne wall-clock time, naive, to compare with a session's date and
    start time. The container's own clock is UTC on Railway, which is what put
    expire_holds about eleven hours late.

    Without a tz database, Victoria's rule is applied directly: daylight time
    from 2am on the first Sunday in October to 3am on the first Sunday in
    April."""
    from datetime import timezone as _tz
    utc = datetime.now(_tz.utc)
    if _MELB is not None:
        return utc.astimezone(_MELB).replace(tzinfo=None)
    std = (utc + timedelta(hours=10)).replace(tzinfo=None)

    def first_sunday(year: int, month: int) -> datetime:
        d = datetime(year, month, 1)
        return d + timedelta(days=(6 - d.weekday()) % 7)

    y = std.year
    dst_on = first_sunday(y, 10) + timedelta(hours=2)
    dst_off = first_sunday(y, 4) + timedelta(hours=2)   # 3am daylight = 2am standard
    in_dst = std >= dst_on or std < dst_off
    return std + timedelta(hours=1) if in_dst else std


def _session_starts(sess: dict) -> Optional[datetime]:
    d, t = sess.get("date"), (sess.get("start_time") or "")
    if not d or not t:
        return None
    try:
        return datetime.fromisoformat(f"{d}T{t[:5]}:00")
    except ValueError:
        return None


def _session_started(sess: dict) -> bool:
    starts = _session_starts(sess)
    return starts is not None and _melbourne_now() >= starts


def _price_cents(price) -> int:
    """'$18', '18.50', 'Free' -> cents. The same reading the app makes."""
    if not price or str(price).strip().lower() == "free":
        return 0
    digits = "".join(ch for ch in str(price) if ch.isdigit() or ch == ".")
    try:
        return int(round(float(digits) * 100))
    except ValueError:
        return 0


def _svc_headers() -> dict:
    return {"apikey": SUPABASE_SERVICE_KEY, "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}"}


async def _caller_id(authorization: Optional[str]) -> Optional[str]:
    """The signed-in user behind this request, or None. Supabase checks the
    token; nothing here decodes it."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{SUPABASE_URL}/auth/v1/user",
                headers={"apikey": SUPABASE_SERVICE_KEY, "Authorization": authorization},
            )
        if r.status_code != 200:
            return None
        return (r.json() or {}).get("id")
    except Exception:
        return None


async def _session_row(session_id: str) -> dict:
    session_id = _session_id_ok(session_id)
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/created_sessions?id=eq.{session_id}"
            "&select=id,user_id,title,price,is_official,require_approval,lifecycle,date,start_time,max_spots",
            headers=_svc_headers(),
        )
    rows = r.json() if r.status_code == 200 else []
    if not rows:
        raise HTTPException(status_code=404, detail="Session not found")
    return rows[0]


async def _stripe_account_for(sess: dict) -> Optional[str]:
    """None for an official session (the platform's own account); otherwise
    the host's connected account, which every direct charge lives on."""
    if sess.get("is_official"):
        return None
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{sess.get('user_id')}"
            "&select=stripe_account_id,stripe_onboarded",
            headers=_svc_headers(),
        )
    prof = (r.json() or [{}])[0] if r.status_code == 200 and r.json() else {}
    if not prof.get("stripe_account_id"):
        raise HTTPException(status_code=400, detail="Host has not completed Stripe setup")
    return prof["stripe_account_id"]


async def _approved_count(session_id: str) -> int:
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/session_participants?session_id=eq.{session_id}"
            "&status=eq.approved&select=id",
            headers={**_svc_headers(), "Prefer": "count=exact", "Range": "0-0"},
        )
    rng = r.headers.get("content-range", "")
    try:
        return int(rng.split("/")[-1])
    except ValueError:
        return len(r.json() or [])


def _admission_refusal(sess: dict) -> Optional[str]:
    if sess.get("lifecycle") and sess.get("lifecycle") != "scheduled":
        return "This session was cancelled."
    if _session_started(sess):
        return "This session has already started."
    return None


class StripeConnectRequest(BaseModel):
    user_id: str
    return_url: str = "https://picklematch.com.au/profile"
    refresh_url: str = "https://picklematch.com.au/profile"

class PaymentIntentRequest(BaseModel):
    user_id: str
    session_id: str
    # IGNORED. Older clients send the host and the amount; both are now read
    # from the session, so a phone can't choose who is paid or how much.
    host_user_id: Optional[str] = None
    amount: Optional[int] = None  # in cents
    currency: str = "aud"
    description: str = "PickleMatch session"
    # WHAT THE PAYMENT IS FOR, not how to take it. The server derives
    # capture_method from this and the session's own settings; a client that
    # could name the capture method could decide not to be charged.
    # Defaults to "join" so an older client keeps its existing behaviour.
    purpose: str = "join"

class CaptureRequest(BaseModel):
    session_id: str
    payment_intent_id: str


class ApproveRequest(BaseModel):
    session_id: str
    user_id: str

@app.get("/api/stripe/config")
async def stripe_config():
    """Return publishable key for frontend."""
    return {"publishable_key": STRIPE_PUBLISHABLE_KEY}

@app.post("/api/stripe/connect")
async def stripe_connect(req: StripeConnectRequest, authorization: Optional[str] = Header(None)):
    """Create or retrieve a Stripe Connect account for a host and return onboarding link."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured")
    # 10 Oct 2026: only for the signed-in host themselves. This used to trust
    # the user_id in the body, so anyone could open (and complete) Stripe
    # onboarding for another host's account, bank details included.
    caller = await _caller_id(authorization)
    if not caller or caller != req.user_id:
        raise HTTPException(status_code=401, detail="Please sign in again to connect Stripe.")
    svc_headers = {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
    }
    # Check if user already has a Stripe account
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{req.user_id}&select=stripe_account_id,stripe_onboarded",
            headers=svc_headers,
        )
        profile = r.json()[0] if r.json() else {}
        account_id = profile.get("stripe_account_id")

    # Create new Express account if needed
    if not account_id:
        account = stripe.Account.create(
            type="express",
            country="AU",
            capabilities={
                "card_payments": {"requested": True},
                "transfers": {"requested": True},
            },
        )
        account_id = account.id
        # Save to Supabase
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.patch(
                f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{req.user_id}",
                headers=svc_headers,
                json={"stripe_account_id": account_id, "stripe_onboarded": False},
            )

    # Create account link for onboarding
    account_link = stripe.AccountLink.create(
        account=account_id,
        refresh_url=req.refresh_url,
        return_url=req.return_url,
        type="account_onboarding",
    )
    return {"url": account_link.url, "account_id": account_id}

@app.get("/api/stripe/status/{user_id}")
async def stripe_status(user_id: str):
    """Check if host has completed Stripe onboarding."""
    if not STRIPE_SECRET_KEY:
        return {"onboarded": False}
    user_id = _user_id_ok(user_id)
    svc_headers = {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{user_id}&select=stripe_account_id,stripe_onboarded",
            headers=svc_headers,
        )
        profile = r.json()[0] if r.json() else {}
        account_id = profile.get("stripe_account_id")
        if not account_id:
            return {"onboarded": False}

    # Verify with Stripe
    try:
        account = stripe.Account.retrieve(account_id)
        onboarded = account.charges_enabled and account.payouts_enabled
        if onboarded and not profile.get("stripe_onboarded"):
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.patch(
                    f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{user_id}",
                    headers={"apikey": SUPABASE_SERVICE_KEY, "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}", "Content-Type": "application/json"},
                    json={"stripe_onboarded": True},
                )
        # No account id in the answer (10 Oct 2026): this endpoint is public
        # (a join page asks whether a host takes payments) and only
        # `onboarded` is read.
        return {"onboarded": onboarded}
    except Exception:
        return {"onboarded": False}

@app.post("/api/stripe/payment_intent")
async def create_payment_intent(req: PaymentIntentRequest, authorization: Optional[str] = Header(None)):
    """Create a PaymentIntent for a player joining, requesting or queueing.

    ══ THE SESSION DECIDES, NOT THE PHONE ═══════════════════════════════════
    The payer must be the signed-in caller. The amount is the session's price
    and the money goes to the session's host. Nothing is created for a session
    that has started, been cancelled, or (for a straight join) filled: the
    database refuses those bookings, and by then the card had been charged.
    Every intent is recorded in `payment_intents_issued`, which is what the
    database checks a booking's payment against.
    """
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured")
    caller = await _caller_id(authorization)
    if not caller or caller != req.user_id:
        raise HTTPException(status_code=401, detail="Please sign in again to pay.")

    sess = await _session_row(req.session_id)
    refusal = _admission_refusal(sess)
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)
    amount = _price_cents(sess.get("price"))
    if amount <= 0:
        raise HTTPException(status_code=400, detail="This session is free.")

    # ══ HOLD OR CHARGE ═══════════════════════════════════════════════════
    # AUTHORISE NOW, CAPTURE LATER wherever the place is not yet the player's:
    #
    #     join, approval off      automatic
    #     join, approval on       manual — captured when the host approves
    #     request                 manual — the player is outside the session's
    #                             DUPR range, so the database makes it a
    #                             request even with approval off
    #     waitlist, either way    manual — captured when a place opens
    purpose = (req.purpose or "join").strip().lower()
    if purpose not in ("join", "waitlist", "request"):
        purpose = "join"
    requires_approval = bool(sess.get("require_approval"))
    capture_method = "manual" if (requires_approval or purpose in ("waitlist", "request")) else "automatic"

    if purpose == "join" and not requires_approval and sess.get("max_spots") is not None:
        if await _approved_count(req.session_id) >= int(sess["max_spots"]):
            raise HTTPException(status_code=409, detail="This session is full.")

    account_id = await _stripe_account_for(sess)
    metadata = {"session_id": req.session_id, "player_user_id": caller, "host_user_id": sess.get("user_id")}
    kwargs = dict(amount=amount, currency=req.currency, description=req.description,
                  metadata=metadata, capture_method=capture_method)
    if account_id:
        kwargs["stripe_account"] = account_id
    intent = stripe.PaymentIntent.create(**kwargs)

    # RECORDED, OR NOT OFFERED. A booking can only carry an intent the database
    # can find here; an unrecorded one would be refused after the player paid.
    async with httpx.AsyncClient(timeout=10.0) as client:
        w = await client.post(
            f"{SUPABASE_URL}/rest/v1/payment_intents_issued",
            headers={**_svc_headers(), "Content-Type": "application/json", "Prefer": "return=minimal"},
            json={"intent_id": intent.id, "session_id": req.session_id, "user_id": caller,
                  "amount_cents": amount, "capture_method": capture_method, "purpose": purpose},
        )
    if w.status_code >= 300:
        try:
            if account_id:
                stripe.PaymentIntent.cancel(intent.id, stripe_account=account_id)
            else:
                stripe.PaymentIntent.cancel(intent.id)
        except stripe.error.StripeError:
            pass
        logging.error("payment_intents_issued write failed: %s", w.text[:200])
        raise HTTPException(status_code=500, detail="Couldn't start the payment. Please try again.")

    return {
        "client_secret": intent.client_secret,
        "payment_intent_id": intent.id,
        "account_id": account_id,
        # The caller cannot tell a hold from a capture, and it writes
        # `paid` from this result. Told, rather than left to guess.
        "capture_method": capture_method,
    }

class TournamentIntentRequest(BaseModel):
    division_id: str
    # enter | accept (a partner invite, by token) | spot (a waitlist offer)
    purpose: str = "enter"
    token: Optional[str] = None
    # what the entry will be, so every refusal comes before the charge
    gender: Optional[str] = None
    with_partner: bool = False


class TournamentConfirmRequest(BaseModel):
    payment_intent_id: str


_REFUSAL_WORDS = {
    "sign_in": "Please sign in again to pay.",
    "not_open": "Entries aren't open for this division.",
    "closed": "Entries have closed.",
    "own_tournament": "You're running this tournament.",
    "already_in": "You're already in this division.",
    "invited": "You've been invited to this division. Answer the invite instead.",
    "early_access": "Entries are open to the host's group first.",
    "outside_level": "Your DUPR is outside this division's level.",
    "full": "This division is full.",
    "invite_gone": "That invite isn't open any more.",
    "no_offer": "That spot isn't being offered to you any more.",
    "not_found": "That division doesn't exist.",
    "not_for_you": "That invite is for someone else.",
    "gender_needed": "Say whether you play as a woman or a man.",
    "bad_gender": "Say whether you play as a woman or a man.",
    "partner_needed": "This tournament needs you to enter with a partner.",
    "mixed_needs_both": "A mixed pair is a woman and a man.",
}


@app.post("/api/tournament/payment_intent")
async def create_tournament_intent(req: TournamentIntentRequest, authorization: Optional[str] = Header(None)):
    """The entry fee for a host's tournament (20261221100000_host_tournaments.sql).

    THE DATABASE DECIDES, as for sessions: tournament_entry_quote says whether
    this person may enter now, the fee, and whose account it goes to. The
    PaymentIntent is a direct charge on the host's connected account, taken at
    once (a place is the player's as soon as they enter), and recorded in
    payment_intents_issued with session_id 'tournament:<division>'. Entering
    (tournament_enter / tournament_invite_answer / tournament_take_spot)
    checks that record. Refunds go through the refunds ledger, which
    settle_refunds.py pays: nothing here refunds."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured")
    caller = await _caller_id(authorization)
    if not caller:
        raise HTTPException(status_code=401, detail="Please sign in again to pay.")
    division = _user_id_ok(req.division_id)   # a uuid
    purpose = (req.purpose or "enter").strip().lower()
    if purpose not in ("enter", "accept", "spot"):
        purpose = "enter"
    token = (req.token or "")[:40] or None

    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            f"{SUPABASE_URL}/rest/v1/rpc/tournament_entry_quote",
            headers={**_svc_headers(), "Content-Type": "application/json"},
            json={"p_division": division, "p_user": caller, "p_purpose": purpose, "p_token": token,
                  "p_gender": (req.gender or None) if (req.gender or "") in ("w", "m") else None,
                  "p_with_partner": bool(req.with_partner)},
        )
    if r.status_code >= 300:
        raise HTTPException(status_code=502, detail="Couldn't check the entry. Try again in a moment.")
    quote = r.json() or {}
    refusal = quote.get("refusal")
    if refusal:
        raise HTTPException(status_code=409, detail=_REFUSAL_WORDS.get(refusal, "You can't enter right now."))
    amount = int(quote.get("fee_cents") or 0)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="This tournament is free.")

    account_id = await _stripe_account_for({"user_id": quote.get("host_id")})
    metadata = {"tournament_division_id": division, "player_user_id": caller,
                "host_user_id": quote.get("host_id"), "purpose": purpose}
    kwargs = dict(amount=amount, currency="aud", description=(quote.get("description") or "PickleMatch tournament")[:200],
                  metadata=metadata, capture_method="automatic")
    if account_id:
        kwargs["stripe_account"] = account_id
    intent = stripe.PaymentIntent.create(**kwargs)

    async with httpx.AsyncClient(timeout=10.0) as client:
        w = await client.post(
            f"{SUPABASE_URL}/rest/v1/payment_intents_issued",
            headers={**_svc_headers(), "Content-Type": "application/json", "Prefer": "return=minimal"},
            json={"intent_id": intent.id, "session_id": f"tournament:{division}", "user_id": caller,
                  "amount_cents": amount, "capture_method": "automatic", "purpose": f"tournament_{purpose}",
                  "host_id": quote.get("host_id")},
        )
    if w.status_code >= 300:
        try:
            if account_id:
                stripe.PaymentIntent.cancel(intent.id, stripe_account=account_id)
            else:
                stripe.PaymentIntent.cancel(intent.id)
        except stripe.error.StripeError:
            pass
        logging.error("payment_intents_issued write failed (tournament): %s", w.text[:200])
        raise HTTPException(status_code=500, detail="Couldn't start the payment. Please try again.")

    return {"client_secret": intent.client_secret, "payment_intent_id": intent.id,
            "account_id": account_id, "capture_method": "automatic", "amount": amount}


@app.post("/api/tournament/payment_confirm")
async def confirm_tournament_payment(req: TournamentConfirmRequest, authorization: Optional[str] = Header(None)):
    """After the card goes through, before entering: is the money really taken?

    The app calls this once Stripe has confirmed the payment, then enters
    (tournament_enter / tournament_invite_answer / tournament_take_spot with
    the intent). Entering only accepts an intent stamped here, so an intent
    that was made but never paid can't buy a place. Asked of Stripe on the
    host's account, never taken from the app's word.

    Stamped and then refused, or stamped and never used: the database puts
    the full amount in the refunds ledger (20261221100000_host_tournaments.sql).
    """
    return await _confirm_entry_payment(req.payment_intent_id, authorization, "tournament:")


async def _confirm_entry_payment(payment_intent_id: str, authorization: Optional[str], prefix: str):
    """Stamp succeeded_at on an entry payment once Stripe says it's taken.
    `prefix` is the payment's kind in payment_intents_issued.session_id:
    'tournament:' or 'league:'. Shared by tournaments and leagues."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured")
    caller = await _caller_id(authorization)
    if not caller:
        raise HTTPException(status_code=401, detail="Please sign in again.")
    intent_id = (payment_intent_id or "").strip()
    if not re.fullmatch(r"pi_[A-Za-z0-9]{8,64}", intent_id):
        raise HTTPException(status_code=400, detail="That isn't a payment reference.")

    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/payment_intents_issued?intent_id=eq.{intent_id}"
            f"&select=intent_id,session_id,user_id,amount_cents,host_id,succeeded_at",
            headers=_svc_headers(),
        )
    rows = r.json() if r.status_code == 200 else []
    row = rows[0] if rows else None
    if not row or row.get("user_id") != caller or not str(row.get("session_id", "")).startswith(prefix):
        raise HTTPException(status_code=404, detail="That payment isn't yours.")
    if row.get("succeeded_at"):
        return {"ok": True}

    account_id = await _stripe_account_for({"user_id": row.get("host_id")}) if row.get("host_id") else None
    try:
        intent = (stripe.PaymentIntent.retrieve(intent_id, stripe_account=account_id) if account_id
                  else stripe.PaymentIntent.retrieve(intent_id))
    except stripe.error.StripeError:
        raise HTTPException(status_code=502, detail="Couldn't check the payment with Stripe. Try again in a moment.")
    if intent.status != "succeeded" or int(intent.amount_received or 0) < int(row.get("amount_cents") or 0):
        raise HTTPException(status_code=402, detail="The payment hasn't gone through, so you're not entered.")

    async with httpx.AsyncClient(timeout=10.0) as client:
        w = await client.patch(
            f"{SUPABASE_URL}/rest/v1/payment_intents_issued?intent_id=eq.{intent_id}&succeeded_at=is.null",
            headers={**_svc_headers(), "Content-Type": "application/json", "Prefer": "return=minimal"},
            json={"succeeded_at": datetime.utcnow().isoformat() + "Z"},
        )
    if w.status_code >= 300:
        logging.error("payment_intents_issued confirm failed (%s): %s", prefix, w.text[:200])
        raise HTTPException(status_code=500, detail="Couldn't record the payment. Try again in a moment.")
    return {"ok": True}


class LeagueIntentRequest(BaseModel):
    division_id: str
    # enter | accept (an invite, by token) | spot (a place offered)
    purpose: str = "enter"
    token: Optional[str] = None
    # what the entry will be, so every refusal comes before the charge
    gender: Optional[str] = None
    mode: Optional[str] = None        # alone | partner | whole | part
    partners: int = 0                 # people invited by name or link with the entry
    pays: Optional[str] = None        # season | night


_LEAGUE_REFUSAL_WORDS = {
    **_REFUSAL_WORDS,
    "own_league": "You're running this league.",
    "no_offer": "That place isn't being offered to you any more.",
    "team_name_needed": "Give your team a name.",
    "team_full": "That team is full.",
    "bad_mode": "Pick how you're entering.",
    "partner_needed": "Pick your partner, or send them a link.",
}


@app.post("/api/league/payment_intent")
async def create_league_intent(req: LeagueIntentRequest, authorization: Optional[str] = Header(None)):
    """The season fee for a host's league (20270105100000_host_league_season_fee.sql).

    As tournaments: league_entry_quote says whether this person may enter
    now, the fee and the host. The PaymentIntent is a direct charge on the
    host's connected account, recorded in payment_intents_issued with
    session_id 'league:<division>'. Entering (league_enter /
    league_invite_answer / league_take_spot) only accepts it once
    /api/league/payment_confirm has stamped it. Paying each week is a saved
    card (phase 3c), not this."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured")
    caller = await _caller_id(authorization)
    if not caller:
        raise HTTPException(status_code=401, detail="Please sign in again to pay.")
    division = _user_id_ok(req.division_id)   # a uuid
    purpose = (req.purpose or "enter").strip().lower()
    if purpose not in ("enter", "accept", "spot"):
        purpose = "enter"
    token = (req.token or "")[:40] or None
    mode = (req.mode or "alone").strip().lower()[:10]
    pays = "night" if (req.pays or "") == "night" else "season"

    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            f"{SUPABASE_URL}/rest/v1/rpc/league_entry_quote",
            headers={**_svc_headers(), "Content-Type": "application/json"},
            json={"p_division": division, "p_user": caller, "p_purpose": purpose, "p_token": token,
                  "p_gender": (req.gender or None) if (req.gender or "") in ("w", "m") else None,
                  "p_mode": mode, "p_partners": max(0, min(int(req.partners or 0), 6)), "p_pays": pays},
        )
    if r.status_code >= 300:
        raise HTTPException(status_code=502, detail="Couldn't check the entry. Try again in a moment.")
    quote = r.json() or {}
    refusal = quote.get("refusal")
    if refusal:
        raise HTTPException(status_code=409, detail=_LEAGUE_REFUSAL_WORDS.get(refusal, "You can't enter right now."))
    amount = int(quote.get("fee_cents") or 0)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="This league is free.")

    account_id = await _stripe_account_for({"user_id": quote.get("host_id")})
    metadata = {"league_division_id": division, "player_user_id": caller,
                "host_user_id": quote.get("host_id"), "purpose": purpose}
    kwargs = dict(amount=amount, currency="aud", description=(quote.get("description") or "PickleMatch league")[:200],
                  metadata=metadata, capture_method="automatic")
    if account_id:
        kwargs["stripe_account"] = account_id
    intent = stripe.PaymentIntent.create(**kwargs)

    async with httpx.AsyncClient(timeout=10.0) as client:
        w = await client.post(
            f"{SUPABASE_URL}/rest/v1/payment_intents_issued",
            headers={**_svc_headers(), "Content-Type": "application/json", "Prefer": "return=minimal"},
            json={"intent_id": intent.id, "session_id": f"league:{division}", "user_id": caller,
                  "amount_cents": amount, "capture_method": "automatic", "purpose": f"league_{purpose}",
                  "host_id": quote.get("host_id")},
        )
    if w.status_code >= 300:
        try:
            if account_id:
                stripe.PaymentIntent.cancel(intent.id, stripe_account=account_id)
            else:
                stripe.PaymentIntent.cancel(intent.id)
        except stripe.error.StripeError:
            pass
        logging.error("payment_intents_issued write failed (league): %s", w.text[:200])
        raise HTTPException(status_code=500, detail="Couldn't start the payment. Please try again.")

    return {"client_secret": intent.client_secret, "payment_intent_id": intent.id,
            "account_id": account_id, "capture_method": "automatic", "amount": amount}


@app.post("/api/league/payment_confirm")
async def confirm_league_payment(req: TournamentConfirmRequest, authorization: Optional[str] = Header(None)):
    """As /api/tournament/payment_confirm, for a league's season fee."""
    return await _confirm_entry_payment(req.payment_intent_id, authorization, "league:")


class LeagueCardRequest(BaseModel):
    division_id: str
    purpose: str = "enter"            # enter | accept | spot
    token: Optional[str] = None
    gender: Optional[str] = None
    mode: Optional[str] = None
    partners: int = 0


class LeagueCardConfirmRequest(BaseModel):
    setup_intent_id: str


class LeagueSubIntentRequest(BaseModel):
    ask_id: str
    # PaySheet sends these too; unused here
    division_id: Optional[str] = None
    purpose: Optional[str] = None


class LeagueWeekIntentRequest(BaseModel):
    charge_id: str
    # PaySheet sends these too; unused here
    division_id: Optional[str] = None
    purpose: Optional[str] = None


async def _league_customer(host_id: str, user_id: str, account_id: Optional[str]) -> str:
    """The player's Stripe Customer on the host's account, made the first
    time they save a card there (league_stripe_customers)."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/league_stripe_customers?host_id=eq.{host_id}&user_id=eq.{user_id}&select=customer_id",
            headers=_svc_headers(),
        )
    rows = r.json() if r.status_code == 200 else []
    if rows:
        return rows[0]["customer_id"]
    kw = dict(metadata={"player_user_id": user_id, "host_user_id": host_id})
    if account_id:
        kw["stripe_account"] = account_id
    customer = stripe.Customer.create(**kw)
    async with httpx.AsyncClient(timeout=10.0) as client:
        w = await client.post(
            f"{SUPABASE_URL}/rest/v1/league_stripe_customers",
            headers={**_svc_headers(), "Content-Type": "application/json", "Prefer": "resolution=ignore-duplicates,return=minimal"},
            json={"host_id": host_id, "user_id": user_id, "customer_id": customer.id},
        )
    if w.status_code >= 300:
        logging.error("league_stripe_customers write failed: %s", w.text[:200])
    return customer.id


@app.post("/api/league/card/setup")
async def create_league_card_setup(req: LeagueCardRequest, authorization: Optional[str] = Header(None)):
    """Paying a host's league each week (20270106100000_host_league_weekly.sql).

    The card is saved by Stripe, not PickleMatch: a SetupIntent for
    off-session use, on the host's connected account, to the player's
    Customer there. Recorded in league_cards; entering accepts it only once
    /api/league/card/confirm has stamped it. charge_league_weeks.py charges
    it the day before each week."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured")
    caller = await _caller_id(authorization)
    if not caller:
        raise HTTPException(status_code=401, detail="Please sign in again to save your card.")
    division = _user_id_ok(req.division_id)
    purpose = (req.purpose or "enter").strip().lower()
    if purpose not in ("enter", "accept", "spot"):
        purpose = "enter"

    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            f"{SUPABASE_URL}/rest/v1/rpc/league_entry_quote",
            headers={**_svc_headers(), "Content-Type": "application/json"},
            json={"p_division": division, "p_user": caller, "p_purpose": purpose, "p_token": (req.token or "")[:40] or None,
                  "p_gender": (req.gender or None) if (req.gender or "") in ("w", "m") else None,
                  "p_mode": (req.mode or "alone").strip().lower()[:10],
                  "p_partners": max(0, min(int(req.partners or 0), 6)), "p_pays": "night"},
        )
    if r.status_code >= 300:
        raise HTTPException(status_code=502, detail="Couldn't check the entry. Try again in a moment.")
    quote = r.json() or {}
    if quote.get("refusal"):
        raise HTTPException(status_code=409, detail=_LEAGUE_REFUSAL_WORDS.get(quote["refusal"], "You can't enter right now."))
    if quote.get("pays") != "night" or int(quote.get("fee_cents") or 0) <= 0:
        raise HTTPException(status_code=400, detail="This league isn't paid by the week.")

    host_id = quote.get("host_id")
    account_id = await _stripe_account_for({"user_id": host_id})
    customer_id = await _league_customer(host_id, caller, account_id)
    kw = dict(customer=customer_id, usage="off_session", payment_method_types=["card"],
              description=(quote.get("description") or "PickleMatch league")[:200],
              metadata={"league_division_id": division, "player_user_id": caller, "host_user_id": host_id, "purpose": purpose})
    if account_id:
        kw["stripe_account"] = account_id
    setup = stripe.SetupIntent.create(**kw)

    async with httpx.AsyncClient(timeout=10.0) as client:
        w = await client.post(
            f"{SUPABASE_URL}/rest/v1/league_cards",
            headers={**_svc_headers(), "Content-Type": "application/json", "Prefer": "return=minimal"},
            json={"setup_intent_id": setup.id, "division_id": division, "user_id": caller, "host_id": host_id, "customer_id": customer_id},
        )
    if w.status_code >= 300:
        try:
            if account_id:
                stripe.SetupIntent.cancel(setup.id, stripe_account=account_id)
            else:
                stripe.SetupIntent.cancel(setup.id)
        except stripe.error.StripeError:
            pass
        logging.error("league_cards write failed: %s", w.text[:200])
        raise HTTPException(status_code=500, detail="Couldn't start saving your card. Please try again.")
    return {"client_secret": setup.client_secret, "setup_intent_id": setup.id, "account_id": account_id,
            "amount": int(quote.get("fee_cents") or 0)}


@app.post("/api/league/card/confirm")
async def confirm_league_card(req: LeagueCardConfirmRequest, authorization: Optional[str] = Header(None)):
    """After Stripe saves the card, before entering: is it really saved?
    Asked of Stripe on the host's account; stamps succeeded_at and the
    payment method in league_cards."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured")
    caller = await _caller_id(authorization)
    if not caller:
        raise HTTPException(status_code=401, detail="Please sign in again.")
    setup_id = (req.setup_intent_id or "").strip()
    if not re.fullmatch(r"seti_[A-Za-z0-9]{8,64}", setup_id):
        raise HTTPException(status_code=400, detail="That isn't a card reference.")
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/league_cards?setup_intent_id=eq.{setup_id}&select=user_id,host_id,succeeded_at",
            headers=_svc_headers(),
        )
    rows = r.json() if r.status_code == 200 else []
    row = rows[0] if rows else None
    if not row or row.get("user_id") != caller:
        raise HTTPException(status_code=404, detail="That card isn't yours.")
    if row.get("succeeded_at"):
        return {"ok": True}
    account_id = await _stripe_account_for({"user_id": row.get("host_id")})
    try:
        setup = (stripe.SetupIntent.retrieve(setup_id, stripe_account=account_id) if account_id
                 else stripe.SetupIntent.retrieve(setup_id))
    except stripe.error.StripeError:
        raise HTTPException(status_code=502, detail="Couldn't check your card with Stripe. Try again in a moment.")
    if setup.status != "succeeded" or not setup.payment_method:
        raise HTTPException(status_code=402, detail="Your card wasn't saved, so you're not entered.")
    pm = setup.payment_method if isinstance(setup.payment_method, str) else setup.payment_method.id
    async with httpx.AsyncClient(timeout=10.0) as client:
        w = await client.patch(
            f"{SUPABASE_URL}/rest/v1/league_cards?setup_intent_id=eq.{setup_id}&succeeded_at=is.null",
            headers={**_svc_headers(), "Content-Type": "application/json", "Prefer": "return=minimal"},
            json={"succeeded_at": datetime.utcnow().isoformat() + "Z", "payment_method_id": pm},
        )
    if w.status_code >= 300:
        logging.error("league_cards confirm failed: %s", w.text[:200])
        raise HTTPException(status_code=500, detail="Couldn't record your card. Try again in a moment.")
    return {"ok": True}


@app.post("/api/league/week/payment_intent")
async def create_league_week_intent(req: LeagueWeekIntentRequest, authorization: Optional[str] = Header(None)):
    """A week the saved card didn't pay (league_week_charges 'owed'), paid
    in the app. As the season fee: league_week_quote, a direct charge on the
    host's account, recorded as 'leagueweek:<charge>'; league_week_pay
    accepts it once /api/league/week/payment_confirm has stamped it."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured")
    caller = await _caller_id(authorization)
    if not caller:
        raise HTTPException(status_code=401, detail="Please sign in again to pay.")
    charge = _user_id_ok(req.charge_id)
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            f"{SUPABASE_URL}/rest/v1/rpc/league_week_quote",
            headers={**_svc_headers(), "Content-Type": "application/json"},
            json={"p_charge": charge, "p_user": caller},
        )
    if r.status_code >= 300:
        raise HTTPException(status_code=502, detail="Couldn't check the week. Try again in a moment.")
    quote = r.json() or {}
    if quote.get("refusal"):
        raise HTTPException(status_code=409, detail="That week is already paid." if quote["refusal"] == "not_owed" else "That week isn't yours to pay.")
    amount = int(quote.get("fee_cents") or 0)
    host_id = quote.get("host_id")
    account_id = await _stripe_account_for({"user_id": host_id})
    # nothing to charge, or the host can't take payments: never a charge on the platform (5 Nov 2026)
    if amount <= 0:
        raise HTTPException(status_code=409, detail="There's nothing to pay for this week.")
    if not account_id:
        raise HTTPException(status_code=409, detail="The host can't take payments right now. Try again later.")
    kw = dict(amount=amount, currency="aud", description=(quote.get("description") or "PickleMatch league")[:200],
              metadata={"league_week_charge_id": charge, "player_user_id": caller, "host_user_id": host_id, "purpose": "week"},
              capture_method="automatic")
    if account_id:
        kw["stripe_account"] = account_id
    try:
        intent = stripe.PaymentIntent.create(**kw)
    except stripe.error.StripeError:
        raise HTTPException(status_code=502, detail="Couldn't reach the payment server. Try again in a moment.")
    async with httpx.AsyncClient(timeout=10.0) as client:
        w = await client.post(
            f"{SUPABASE_URL}/rest/v1/payment_intents_issued",
            headers={**_svc_headers(), "Content-Type": "application/json", "Prefer": "return=minimal"},
            json={"intent_id": intent.id, "session_id": f"leagueweek:{charge}", "user_id": caller,
                  "amount_cents": amount, "capture_method": "automatic", "purpose": "league_week", "host_id": host_id},
        )
    if w.status_code >= 300:
        try:
            if account_id:
                stripe.PaymentIntent.cancel(intent.id, stripe_account=account_id)
            else:
                stripe.PaymentIntent.cancel(intent.id)
        except stripe.error.StripeError:
            pass
        logging.error("payment_intents_issued write failed (league week): %s", w.text[:200])
        raise HTTPException(status_code=500, detail="Couldn't start the payment. Please try again.")
    return {"client_secret": intent.client_secret, "payment_intent_id": intent.id,
            "account_id": account_id, "capture_method": "automatic", "amount": amount}


@app.post("/api/league/week/payment_confirm")
async def confirm_league_week_payment(req: TournamentConfirmRequest, authorization: Optional[str] = Header(None)):
    """As /api/league/payment_confirm, for a week paid in the app."""
    return await _confirm_entry_payment(req.payment_intent_id, authorization, "leagueweek:")


@app.post("/api/league/sub/payment_intent")
async def create_league_sub_intent(req: LeagueSubIntentRequest, authorization: Optional[str] = Header(None)):
    """A sub saying yes to a week (phase 5a, 20270114100000_league_subs.sql):
    league_sub_quote prices it, a direct charge on the host's account,
    recorded as 'leaguesub:<ask>'; league_sub_answer accepts it once
    /api/league/sub/payment_confirm has stamped it."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured")
    caller = await _caller_id(authorization)
    if not caller:
        raise HTTPException(status_code=401, detail="Please sign in again to pay.")
    ask = _user_id_ok(req.ask_id)
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            f"{SUPABASE_URL}/rest/v1/rpc/league_sub_quote",
            headers={**_svc_headers(), "Content-Type": "application/json"},
            json={"p_ask": ask, "p_user": caller},
        )
    if r.status_code >= 300:
        raise HTTPException(status_code=502, detail="Couldn't check the week. Try again in a moment.")
    quote = r.json() or {}
    if quote.get("refusal"):
        raise HTTPException(status_code=409, detail={
            "ask_gone": "You're not needed to sub this week any more.",
            "free": "There's nothing to pay for this week.",
            "paid_already": "You've already paid for this week. Tap Yes again to sub.",
        }.get(quote["refusal"], "That ask isn't yours to answer."))
    amount = int(quote.get("fee_cents") or 0)
    host_id = quote.get("host_id")
    account_id = await _stripe_account_for({"user_id": host_id})
    # nothing to charge, or the host can't take payments: never a charge on the platform (5 Nov 2026)
    if amount <= 0:
        raise HTTPException(status_code=409, detail="There's nothing to pay for this week.")
    if not account_id:
        raise HTTPException(status_code=409, detail="The host can't take payments right now. Try again later.")
    kw = dict(amount=amount, currency="aud", description=(quote.get("description") or "PickleMatch league sub")[:200],
              metadata={"league_sub_ask_id": ask, "player_user_id": caller, "host_user_id": host_id, "purpose": "sub"},
              capture_method="automatic")
    if account_id:
        kw["stripe_account"] = account_id
    try:
        intent = stripe.PaymentIntent.create(**kw)
    except stripe.error.StripeError:
        raise HTTPException(status_code=502, detail="Couldn't reach the payment server. Try again in a moment.")
    async with httpx.AsyncClient(timeout=10.0) as client:
        w = await client.post(
            f"{SUPABASE_URL}/rest/v1/payment_intents_issued",
            headers={**_svc_headers(), "Content-Type": "application/json", "Prefer": "return=minimal"},
            json={"intent_id": intent.id, "session_id": f"leaguesub:{ask}", "user_id": caller,
                  "amount_cents": amount, "capture_method": "automatic", "purpose": "league_sub", "host_id": host_id},
        )
    if w.status_code >= 300:
        try:
            if account_id:
                stripe.PaymentIntent.cancel(intent.id, stripe_account=account_id)
            else:
                stripe.PaymentIntent.cancel(intent.id)
        except stripe.error.StripeError:
            pass
        logging.error("payment_intents_issued write failed (league sub): %s", w.text[:200])
        raise HTTPException(status_code=500, detail="Couldn't start the payment. Please try again.")
    return {"client_secret": intent.client_secret, "payment_intent_id": intent.id,
            "account_id": account_id, "capture_method": "automatic", "amount": amount}


@app.post("/api/league/sub/payment_confirm")
async def confirm_league_sub_payment(req: TournamentConfirmRequest, authorization: Optional[str] = Header(None)):
    """As /api/league/payment_confirm, for a sub's week."""
    return await _confirm_entry_payment(req.payment_intent_id, authorization, "leaguesub:")


async def _connected_account_for_session(session_id: str, svc_headers: dict) -> str:
    """The host's Stripe account for a session.

    The host column on `created_sessions` is `user_id`. `process_refund` reads
    `created_by`, which is neither selected nor a real column, so it resolves
    to empty and refunds run against the PLATFORM account instead of the
    host's — which is why they fail.
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/created_sessions?id=eq.{session_id}&select=user_id",
            headers=svc_headers,
        )
        row = r.json()[0] if r.json() else {}
        host_id = row.get("user_id")
        if not host_id:
            raise HTTPException(status_code=404, detail="Session not found")
        r2 = await client.get(
            f"{SUPABASE_URL}/rest/v1/profiles?id=eq.{host_id}&select=stripe_account_id",
            headers=svc_headers,
        )
        prof = r2.json()[0] if r2.json() else {}
        account_id = prof.get("stripe_account_id")
        if not account_id:
            raise HTTPException(status_code=400, detail="Host has no Stripe account")
        return account_id


async def _require_host(authorization: Optional[str], sess: dict) -> str:
    caller = await _caller_id(authorization)
    if not caller:
        raise HTTPException(status_code=401, detail="Please sign in again.")
    if caller != sess.get("user_id"):
        raise HTTPException(status_code=403, detail="Only the host can do that.")
    return caller


async def _participant(session_id: str, user_id: str) -> Optional[dict]:
    session_id, user_id = _session_id_ok(session_id), _user_id_ok(user_id)
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/session_participants?session_id=eq.{session_id}"
            f"&user_id=eq.{user_id}&select=id,status,paid,payment_intent_id",
            headers=_svc_headers(),
        )
    rows = r.json() if r.status_code == 200 else []
    return rows[0] if rows else None


async def _record_capture(intent) -> None:
    # WRITTEN HERE, because nothing else writes it. The webhook listens on the
    # PLATFORM account while every payment is a direct charge on the host's
    # connected one, so `payment_intent.succeeded` never arrives.
    amount = intent.amount_received / 100
    async with httpx.AsyncClient(timeout=10.0) as client:
        await client.patch(
            f"{SUPABASE_URL}/rest/v1/session_participants?payment_intent_id=eq.{intent.id}",
            headers={**_svc_headers(), "Content-Type": "application/json"},
            json={"paid": True, "paid_at": datetime.utcnow().isoformat(), "amount_paid": amount},
        )


@app.post("/api/host/approve")
async def approve_request(req: ApproveRequest, authorization: Optional[str] = Header(None)):
    """A host approves a request: check, take the hold, then admit.

    ══ CHECK BEFORE TAKING THE MONEY ════════════════════════════════════════
    The app used to capture and then ask the database to approve, which it
    refuses once the session has started, been cancelled or filled — so the
    player paid for a place they didn't get. `approval_blocker` asks the
    database the same question first, as the host, without writing.

    ══ AND IF THE ANSWER CHANGES IN BETWEEN ═════════════════════════════════
    The approval is written as the host, so the database applies its own
    rules again. If it refuses after the capture, the full amount goes into
    the refund ledger and `settle_refunds.py` pays it back.
    """
    sess = await _session_row(req.session_id)
    await _require_host(authorization, sess)
    as_host = {"apikey": SUPABASE_SERVICE_KEY, "Authorization": authorization,
               "Content-Type": "application/json"}

    async with httpx.AsyncClient(timeout=10.0) as client:
        b = await client.post(f"{SUPABASE_URL}/rest/v1/rpc/approval_blocker", headers=as_host,
                              json={"p_session_id": req.session_id, "p_user_id": req.user_id})
    if b.status_code >= 300:
        raise HTTPException(status_code=502, detail="Couldn't check the request. Try again in a moment.")
    blocker = b.json()
    if blocker:
        raise HTTPException(status_code=409, detail=f"{blocker}.".replace("..", "."))

    row = await _participant(req.session_id, req.user_id)
    if not row:
        raise HTTPException(status_code=409, detail="That request no longer exists.")

    captured = False
    intent_id = row.get("payment_intent_id")
    if intent_id and not row.get("paid"):
        account_id = await _stripe_account_for(sess)
        try:
            intent = (stripe.PaymentIntent.capture(intent_id, stripe_account=account_id)
                      if account_id else stripe.PaymentIntent.capture(intent_id))
            await _record_capture(intent)
            captured = True
        except stripe.error.StripeError as e:
            # ALREADY CAPTURED IS A SUCCESS: a payment taken at request time, or
            # a retry after a half-finished approval.
            if not re.search(r"already been captured|already captured", str(e), re.I):
                raise HTTPException(status_code=400, detail=str(e)
                                    or "Their payment could not be taken, so they have not been approved.")

    async with httpx.AsyncClient(timeout=10.0) as client:
        u = await client.patch(
            f"{SUPABASE_URL}/rest/v1/session_participants?session_id=eq.{req.session_id}"
            f"&user_id=eq.{req.user_id}&status=eq.pending",
            headers={**as_host, "Prefer": "return=representation"},
            json={"status": "approved"},
        )
    ok = u.status_code < 300 and bool(u.json())
    if not ok:
        detail = "That request could not be approved."
        try:
            detail = (u.json() or {}).get("message") or detail
        except Exception:
            pass
        if captured:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(f"{SUPABASE_URL}/rest/v1/rpc/refund_unapproved_capture",
                                  headers={**_svc_headers(), "Content-Type": "application/json"},
                                  json={"p_session_id": req.session_id, "p_user_id": req.user_id})
            detail = f"{detail.rstrip('.')}. Their payment will be refunded."
        raise HTTPException(status_code=409, detail=detail)
    return {"approved": True}


@app.post("/api/stripe/capture")
async def capture_payment(req: CaptureRequest, authorization: Optional[str] = Header(None)):
    """Take a held payment. Kept for older clients: host only, the intent must
    belong to a pending request on this session, and only while it could still
    be approved. New clients use /api/host/approve, which also admits."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured")
    _intent_id_ok(req.payment_intent_id)
    sess = await _session_row(req.session_id)
    await _require_host(authorization, sess)
    refusal = _admission_refusal(sess)
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/session_participants?session_id=eq.{req.session_id}"
            f"&payment_intent_id=eq.{req.payment_intent_id}&status=eq.pending&select=id",
            headers=_svc_headers(),
        )
    if r.status_code != 200 or not r.json():
        raise HTTPException(status_code=409, detail="That payment isn't for a request on this session.")
    account_id = await _stripe_account_for(sess)
    try:
        intent = (stripe.PaymentIntent.capture(req.payment_intent_id, stripe_account=account_id)
                  if account_id else stripe.PaymentIntent.capture(req.payment_intent_id))
    except stripe.error.StripeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await _record_capture(intent)
    return {"captured": True, "amount": intent.amount_received / 100, "status": intent.status}


@app.post("/api/stripe/cancel")
async def cancel_payment(req: CaptureRequest, authorization: Optional[str] = Header(None)):
    """Release a hold without taking anything — when a host declines.

    Host only, and only an intent that belongs to a request or queue place on
    this session that hasn't been paid: anyone with a payment reference could
    release someone else's hold before."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured")
    _intent_id_ok(req.payment_intent_id)
    sess = await _session_row(req.session_id)
    await _require_host(authorization, sess)
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/session_participants?session_id=eq.{req.session_id}"
            f"&payment_intent_id=eq.{req.payment_intent_id}&select=id,status,paid",
            headers=_svc_headers(),
        )
    rows = r.json() if r.status_code == 200 else []
    if not rows or rows[0].get("paid") or rows[0].get("status") not in ("pending", "waitlist", "rejected"):
        raise HTTPException(status_code=409, detail="That hold isn't one you can release.")
    account_id = await _stripe_account_for(sess)
    try:
        intent = (stripe.PaymentIntent.cancel(req.payment_intent_id, stripe_account=account_id)
                  if account_id else stripe.PaymentIntent.cancel(req.payment_intent_id))
    except stripe.error.StripeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"cancelled": True, "status": intent.status}
# ══ /api/stripe/refund REMOVED — 15 Aug 2026 ═══════════════════════════
# Unreachable, never functional, and a way for a second refund path to come
# back. It resolved the host account through `created_by` — neither selected
# nor a real column — so every call ran against the platform account rather
# than the host's connected one and failed. Its only caller, a Refund button
# on the legacy join page, sent three fields the model did not accept and so
# failed validation before reaching Stripe.
#
# Refunds are now an obligation the DATABASE records the moment a paid place
# is lost, settled by `settle_refunds.py` against the host's connected
# account. One path, one ledger, and `refunds.payment_intent_id` is unique so
# a charge cannot be refunded twice.
#
# Repairing this endpoint would have reintroduced exactly that: a manual
# refund the ledger cannot see, alongside a worker settling the same debt.

@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    """What Stripe tells us that we did not ask about.

    Everything else in this file is a question we put to Stripe. This is the
    reverse, and it is the only way to learn things nobody can poll for: a
    player disputing a charge, a refund failing at the bank, a payment coming
    apart after the fact.

    IT NO LONGER WRITES `paid`. `/api/stripe/capture` does that synchronously,
    at the moment the money actually moves. This used to write the same three
    fields on `payment_intent.succeeded` — which under authorise-then-capture
    fires at capture, so the same fact had two authors and one of them arrived
    seconds or minutes late. A late write lands on a row whose situation may
    have changed since, and `refund_due_on_lost_place` fires on `paid IS TRUE`.

    So the branch became a RECONCILIATION: Stripe says the money moved, and if
    the row disagrees that is worth knowing rather than worth overwriting.

    CONNECTED ACCOUNTS. Payments are direct charges on the host's account, so
    these events arrive with `event.account` set. The signature is verified the
    same way; the account id is carried through for logging because a payment
    problem belongs to a particular host.
    """
    from fastapi import Request
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature")
    # ══ TWO DESTINATIONS, TWO SECRETS ═══════════════════════════════════
    # Stripe splits events by source: the platform account sends onboarding
    # and official-session payments, connected accounts send every host's own
    # payments, refunds and disputes. A destination's source is fixed when it
    # is created, so there must be two — and Stripe signs each with its own
    # secret.
    #
    # Verified against either. With one secret, half the events fail signature
    # verification and are rejected — silently from our side, and looking
    # exactly like a webhook that is not being delivered at all, which is the
    # fault this whole endpoint spent a month exhibiting.
    secrets = [x for x in (STRIPE_WEBHOOK_SECRET, WEBHOOK_SECRET_CONNECT) if x]
    event = None
    last_error = None
    for secret in secrets:
        try:
            event = stripe.Webhook.construct_event(payload, sig_header, secret)
            break
        except Exception as e:
            last_error = e
    if event is None:
        raise HTTPException(status_code=400, detail=str(last_error or "no webhook secret configured"))

    svc_headers = {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
    }
    kind = event["type"]
    # `construct_event` returns a StripeObject, not a dict: subscripting works,
    # `.get` does not. Present only on connected-account events, so it must be
    # read defensively rather than indexed.
    acct = event["account"] if "account" in event else None
    obj = event["data"]["object"]

    async def notify(user_id: str, ntype: str, message: str, link=None):
        """The same notifications table Host OS reads."""
        if not user_id:
            return
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(
                f"{SUPABASE_URL}/rest/v1/notifications",
                headers=svc_headers,
                json={"user_id": user_id, "type": ntype,
                      "message": message, "link": link},
            )

    async def participant_by_intent(intent_id: str):
        if not intent_id:
            return None
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{SUPABASE_URL}/rest/v1/session_participants"
                f"?payment_intent_id=eq.{intent_id}"
                "&select=id,session_id,user_id,full_name,paid,status",
                headers=svc_headers,
            )
            rows = r.json() if r.status_code == 200 else []
            return rows[0] if rows else None

    async def host_of(session_id: str):
        if not session_id:
            return None, None
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{SUPABASE_URL}/rest/v1/created_sessions?id=eq.{session_id}"
                "&select=user_id,title",
                headers=svc_headers,
            )
            rows = r.json() if r.status_code == 200 else []
            if not rows:
                return None, None
            return rows[0].get("user_id"), rows[0].get("title")

    # ── the money moved, and the row should already say so ────────────────
    if kind == "payment_intent.succeeded":
        p = await participant_by_intent(obj["id"])
        if p and not p.get("paid"):
            # Not corrected here. Capture writes `paid`, and a row that
            # disagrees means capture succeeded at Stripe and failed to record
            # it — a real inconsistency that wants a person, not a silent
            # patch that would hide how often it happens.
            print(f"[webhook] RECONCILE {obj['id']} acct={acct} — Stripe says "
                  f"succeeded, participant {p['id']} says paid=false", flush=True)

    # ── a player has taken their money back ───────────────────────────────
    elif kind == "charge.dispute.created":
        intent_id = obj["payment_intent"] if "payment_intent" in obj else None
        p = await participant_by_intent(intent_id)
        if p:
            host_id, title = await host_of(p["session_id"])
            who = p.get("full_name") or "A player"
            # THE HOST DECIDES. A dispute is a payment event, not a ruling on
            # whether someone plays — they may be someone the host knows, and
            # a dispute can be a mistake. So the place is left alone and the
            # host is told.
            await notify(
                host_id, "payment_disputed",
                f"{who} has disputed their payment for "
                f"{title or 'a session'}. Stripe has taken the money back from "
                f"your account. They still hold their place — remove them if "
                f"you want to.",
            )
            print(f"[webhook] DISPUTE {intent_id} acct={acct} "
                  f"participant={p['id']} session={p['session_id']}", flush=True)
        else:
            print(f"[webhook] DISPUTE {intent_id} acct={acct} — no participant "
                  f"row matches this charge", flush=True)

    # ── a refund landed; the ledger should already know ───────────────────
    elif kind == "charge.refunded":
        intent_id = obj["payment_intent"] if "payment_intent" in obj else None
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{SUPABASE_URL}/rest/v1/refunds"
                f"?payment_intent_id=eq.{intent_id}&select=id,status",
                headers=svc_headers,
            )
            rows = r.json() if r.status_code == 200 else []
        if not rows:
            # A refund issued outside the ledger — from the Stripe dashboard,
            # most likely. Worth seeing: the ledger is meant to be the only
            # path, and this is how you learn it is not.
            print(f"[webhook] REFUND OUTSIDE LEDGER {intent_id} acct={acct}",
                  flush=True)
        elif rows[0]["status"] != "refunded":
            print(f"[webhook] RECONCILE refund {intent_id} acct={acct} — Stripe "
                  f"refunded, ledger says {rows[0]['status']}", flush=True)

    # ── a payment came apart ──────────────────────────────────────────────
    elif kind == "payment_intent.payment_failed":
        p = await participant_by_intent(obj["id"])
        lpe = obj["last_payment_error"] if "last_payment_error" in obj else None
        err = (lpe["message"] if lpe and "message" in lpe else "")
        print(f"[webhook] PAYMENT FAILED {obj['id']} acct={acct} "
              f"participant={p['id'] if p else 'none'} — {err}", flush=True)

    # ── onboarding finished, without anyone asking ────────────────────────
    elif kind == "account.updated":
        account = obj
        if account["charges_enabled"] and account["payouts_enabled"]:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.patch(
                    f"{SUPABASE_URL}/rest/v1/profiles?stripe_account_id=eq.{account['id']}",
                    headers=svc_headers,
                    json={"stripe_onboarded": True},
                )

    return {"received": True}
