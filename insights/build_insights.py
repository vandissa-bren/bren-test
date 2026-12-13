"""
build_insights.py -- rebuilds the full Insights dataset behind /admin/insights.

Runs once a day (see .github/workflows/build_insights.yml). For each window
(last 7, 28 and 90 days, ending yesterday in Melbourne) it:

  1. exports sessions, rosters and the catalogue from Supabase through three
     service-only functions (insights_export_sessions / _rosters / _catalogue),
  2. runs the same analysis as the Melbourne overview prototype
     (build_overview.py -> venue_report, report_more, timing_preview, network),
  3. keeps the aggregate view only -- venues named, players only as counts,
     no player rows or ties, groups / shared-player links of 5 or more --
  4. stores it in insights_builds (one row per window). Only admins can read it,
     through admin_insights_full().

The window before is exported too and summarised in data["prev"] (compact
sessions and player counts), so the page can show "compared with the period
before" for any filter.

Ratings (from 8 Oct): the rating log and played-roster re-reads are exported
too (optional, 20261028100000) for data["ratings"] (ratings.py). The PM level
(pm_level.py) is fitted once a run, on the longest window, and summarised in
data["pm"] for every window. Version 2 (pm_v2.py, 13 Nov: each player's true
level from DUPR, the rooms they keep playing in, labels and rating changes)
runs beside it in data["pm"]["v2"]; v2's per-player levels are what
record_pm_run stores each night (v1's summary stays for comparison).

Environment: SUPABASE_URL, SUPABASE_SERVICE_KEY (or SUPABASE_KEY).
Optional: INSIGHTS_WINDOWS="7,28,90".

Local run against CSV exports, no Supabase:
    python insights/build_insights.py --csv path/to/csvdir --out out.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

MEL = ZoneInfo("Australia/Melbourne")
MIN_GROUP = 5
# No window, and no "period before", starts earlier than this. Before it the
# fill log's venue and session type are mostly missing (31% filled in the week
# of 14 Sep, 92%+ from 21 Sep), so sessions can't be placed or grouped and
# every per-venue or per-format figure would be undercounted. A window that
# would reach back further is cut to start here, and says so (window.clamped).
DATA_START = date(2026, 9, 21)
COLS = {
    "sessions": ["session_key", "session_date", "start_time", "capacity", "price", "status", "starts_at",
                 "venue_id", "session_type", "first_obs", "last_obs", "n_obs", "n_obs_before", "last_obs_before",
                 "spots_at_start", "first_full_at", "spots_7d", "spots_3d", "spots_1d", "n_prices",
                 "n_start_times", "venue_name", "end_time", "price_tiers", "program_slug", "waitlist_max",
                 "coaches"],   # from 20261021100000; before it, the column is just empty
    "rosters": ["pbp_user_id", "session_key", "lesson_id", "session_date", "first_seen", "last_seen",
                "rating_at_time"],
    "catalogue": ["venue_id", "venue_name", "lesson_id", "title", "type", "category", "skill_level",
                  "program_slug", "date", "start", "end_time", "capacity", "spots_left", "price"],
    # optional: a database without 20261018100000 just has no programme prices
    "programs": ["venue_id", "program_slug", "tiers", "lessons_ahead_max"],
    # optional: each player's first session at each venue, up to the period's end (20261025100000)
    "firsts": ["pbp_user_id", "fid", "first_date", "first_key"],
    # optional: every DUPR change (20261026100000) and the played-roster re-reads (20261027100000)
    "ratelog": ["pbp_user_id", "rating", "prev_rating", "seen_at", "prev_seen_at", "session_key", "source"],
    "ratechecks": ["pbp_user_id", "session_key", "session_date", "days_after", "rating", "observed_at"],
    # optional: every signed-in DUPR doubles reading (pbp_rating_readings: the nightly
    # league read and the monthly read at the venues that hide DUPR, dupr_monthly.py).
    # A row only when the value changed. For the PM level's DUPR history only.
    "pbpreads": ["pbp_user_id", "doubles", "read_at"],
    # optional: court-hire rates (court_rate_states, 20261016110000) and each
    # half-hour slot's PlayByPoint price shift (court_slot_states), read from the
    # tables directly, for the casual hire rate at each session's day and time
    "courtrates": ["facility_id", "court_id", "shift", "price", "member_price", "first_seen", "last_seen"],
    "slotshifts": ["facility_id", "slot_date", "slot_start", "shift"],
    # optional: every fill-log reading with people waiting, for when a session's
    # waitlist first appeared (merged into sessions.csv as waitlist_first_at /
    # waitlist_first; court_free.waitlist_times)
    "waitlists": ["session_key", "observed_at", "waitlist"],
    # optional: courts free / taken / used by the venue's own sessions, per
    # 30-minute slot that has started (ins_court_hire; court_free.py)
    "courthire": ["fid", "slot_date", "slot_start", "n_courts", "taken", "programmed", "hire_taken", "hireable"],
    # optional: what each programme says about itself (programme_details, read daily by
    # capture_programme_details.py; 20270223100000): levels, coaches, formats, seasons
    "progdetails": ["program_slug", "fid", "name", "category", "ntrp_str", "rating_provider", "description"],
    # optional: sessions whose roster the venue hides, and when the first empty
    # read came (roster_hidden_sessions, 20270226100000). From then on a capture
    # run proves nothing about who left (cancellations.classify)
    "hidden": ["session_key", "first_hidden"],
    # optional: every programme lesson as its page lists it (pbp_lessons, 20270301100000):
    # the courts it uses, the venue's own series (batch_id), and whether the venue
    # cancelled it. Read daily by push_to_supabase.py from 9 Dec 2026.
    "lessons": ["session_key", "lesson_id", "program_slug", "venue_id", "lesson_date", "start_time", "end_time",
                "batch_id", "court_ids", "capacity", "player_count", "status", "customized", "pbp_created_at",
                "deleted_at", "enrollment_cancelled_at", "first_read", "read_at"],
}
OPTIONAL = {"programs", "firsts", "ratelog", "ratechecks", "pbpreads", "courtrates", "slotshifts", "waitlists", "courthire",
            "progdetails", "hidden", "lessons"}


def sb():
    url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_KEY", "")
    if not url or not key:
        sys.exit("ERROR: SUPABASE_URL and SUPABASE_SERVICE_KEY are needed")
    h = {"apikey": key, "Content-Type": "application/json"}
    if key.startswith("eyJ"):
        h["Authorization"] = f"Bearer {key}"
    return url, h


def rpc(client, url, h, name, args):
    for attempt in range(3):
        r = client.post(f"{url}/rest/v1/rpc/{name}", headers=h, json=args)
        if r.status_code < 500:
            break
        time.sleep(5 * (attempt + 1))
    if r.status_code >= 300:
        raise RuntimeError(f"{name}: HTTP {r.status_code} {r.text[:300]}")
    return r.json() or []


def table(client, url, h, name, params, page=1000):
    """All rows of a table read straight through the REST API, a page at a time.

    PostgREST caps every response at its max-rows setting (1,000 on Supabase by
    default), whatever Range asks for, so a short page doesn't mean the end.
    We step by the rows actually returned and stop only on an empty page or
    when Content-Range says we've reached the total."""
    rows, off = [], 0
    while True:
        r = client.get(f"{url}/rest/v1/{name}", headers={**h, "Range-Unit": "items", "Range": f"{off}-{off + page - 1}"},
                       params=params)
        if r.status_code >= 300:
            raise RuntimeError(f"{name}: HTTP {r.status_code}")
        got = r.json() or []
        if not got:
            return rows
        rows += got
        off += len(got)
        cr = r.headers.get("Content-Range", "")          # e.g. "0-999/4521" or "0-999/*"
        total = cr.rsplit("/", 1)[-1] if "/" in cr else "*"
        if total.isdigit() and off >= int(total):
            return rows


def export_span(client, url, h, kind, a, b):
    """One export call for a..b; on a statement timeout (the database is busy:
    28 Nov, the 28-day catalogue export timed out once and that window wasn't
    published), the span is split in two and each half asked for, down to a
    single day."""
    try:
        return rpc(client, url, h, f"insights_export_{kind}", {"p_from": str(a), "p_to": str(b)})
    except RuntimeError as e:
        if "57014" not in str(e) and "statement timeout" not in str(e):
            raise
        if a >= b:
            time.sleep(10)
            return rpc(client, url, h, f"insights_export_{kind}", {"p_from": str(a), "p_to": str(b)})
        mid = a + timedelta(days=(b - a).days // 2)
        print(f"  {kind} {a}..{b}: timed out; asking for it in two halves")
        return export_span(client, url, h, kind, a, mid) + export_span(client, url, h, kind, mid + timedelta(days=1), b)


def export(client, url, h, frm, to, d: Path, chunk_days: int = 14, skip=(), courthire=None):
    """The exports for sessions dated frm..to, fetched a fortnight at a time
    so no single call runs long.

    skip: kinds not to fetch (the period before needs no court or waitlist
    detail). courthire: a dict shared across the run's windows; the longest
    window (built first) fetches court hire once and the shorter ones take
    their days from it rather than asking the server again."""
    import pandas as pd
    counts = {}
    for kind, cols in COLS.items():
        if kind in skip:
            continue
        rows, a = [], frm
        try:
            if kind == "programs":
                rows = rpc(client, url, h, "insights_export_programs", {"p_from": str(frm), "p_to": str(to)})
            elif kind == "firsts":
                rows = rpc(client, url, h, "insights_export_firsts", {"p_to": str(to)})
            elif kind == "ratelog":
                rows = rpc(client, url, h, "insights_export_ratelog", {})
            elif kind == "pbpreads":
                rows = table(client, url, h, "pbp_rating_readings", {
                    "select": ",".join(cols), "provider": "eq.dupr", "doubles": "not.is.null", "order": "id"})
            elif kind == "courtrates":
                rows = table(client, url, h, "court_rate_states", {
                    "select": ",".join(cols), "last_seen": f"gte.{frm}", "order": "id"})
            elif kind == "hidden":
                rows = table(client, url, h, "roster_hidden_sessions", {
                    "select": ",".join(cols), "first_hidden": f"gte.{frm - timedelta(days=22)}", "order": "session_key"})
            elif kind == "progdetails":
                rows = table(client, url, h, "programme_details", {"select": ",".join(cols), "order": "program_slug"})
            elif kind == "slotshifts":
                rows = table(client, url, h, "court_slot_states", {
                    "select": ",".join(cols), "and": f"(slot_date.gte.{frm},slot_date.lte.{to})",
                    "shift": "not.is.null", "order": "id"})
            elif kind == "waitlists":
                rows = table(client, url, h, "inventory_snapshots", {
                    "select": ",".join(cols), "session_source": "eq.pbp", "waitlist": "gt.0",
                    "and": f"(session_date.gte.{frm},session_date.lte.{to})", "order": "id"})
            elif kind == "courthire":
                import court_free
                cache = courthire if courthire is not None else {}
                got = cache.get("got")
                if got is None or not (cache["frm"] <= frm and to <= cache["to"]):
                    got = court_free.fetch(client, url, h, frm, to)
                    cache.update(got=got, frm=frm, to=to)
                rows = [x for x in got["rows"] if str(frm) <= str(x.get("slot_date", ""))[:10] <= str(to)]
                # ok: every week the run asked for was read (for a window sliced from a
                # longer one, that's the longer fetch's answer); weeksRead: weeks
                # with any slot in this window
                weeks_seen = {date.fromisoformat(str(x["slot_date"])[:10]).isocalendar()[:2] for x in rows}
                meta = {"ok": got["ok"], "weeksRead": len(weeks_seen)}
                (d / "courthire_meta.json").write_text(json.dumps(meta))
            else:
                while a <= to:
                    b = min(to, a + timedelta(days=chunk_days - 1))
                    rows += export_span(client, url, h, kind, a, b)
                    a = b + timedelta(days=1)
        except Exception as e:
            if kind not in OPTIONAL:
                raise
            print(f"  {kind}: not available ({str(e)[:80]}); carrying on without")
            rows = []
        df = pd.DataFrame(rows, columns=cols)
        # JSON values (price records) go to the CSV as JSON, not Python reprs
        for col in df.columns:
            if df[col].map(lambda v: isinstance(v, (list, dict))).any():
                df[col] = df[col].map(lambda v: json.dumps(v) if isinstance(v, (list, dict)) else v)
        key = {"sessions": ["session_key"], "rosters": ["pbp_user_id", "session_key"], "catalogue": ["lesson_id"],
               "programs": ["venue_id", "program_slug"], "firsts": ["pbp_user_id", "fid"],
               "ratelog": ["pbp_user_id", "seen_at", "rating"],
               "ratechecks": ["pbp_user_id", "session_key", "days_after"],
               "pbpreads": ["pbp_user_id", "read_at"],
               "courtrates": ["facility_id", "court_id", "shift", "first_seen"],
               "slotshifts": ["facility_id", "slot_date", "slot_start", "shift"],
               "waitlists": ["session_key", "observed_at"],
               "courthire": ["fid", "slot_date", "slot_start"],
               "progdetails": ["program_slug"], "hidden": ["session_key"], "lessons": ["lesson_id"]}[kind]
        df = df.drop_duplicates(key)
        df.to_csv(d / f"{kind}.csv", index=False)
        counts[kind] = len(df)
    if "waitlists" not in skip:
        add_waitlist_times(d)
    return counts


def add_waitlist_times(d: Path):
    """sessions.csv gains waitlist_first_at and waitlist_first (empty when
    waitlists.csv is missing or the session never had a queue)."""
    import pandas as pd
    import court_free
    sp, wp = d / "sessions.csv", d / "waitlists.csv"
    if not sp.exists():
        return
    s = pd.read_csv(sp)
    w = pd.read_csv(wp) if wp.exists() else None
    court_free.waitlist_times(s, w).to_csv(sp, index=False)


def window(days: int, to: date) -> dict:
    """A window of `days` ending `to`, cut so it starts no earlier than
    DATA_START. covered: the days it actually spans (what any per-week figure
    divides by). prev: the period before, the same length, or None when that
    would start before DATA_START (a shorter one wouldn't compare like for like;
    the page shows no comparison without it)."""
    asked = to - timedelta(days=days - 1)
    frm = max(asked, DATA_START)
    covered = max(0, (to - frm).days + 1)
    p_frm, p_to = frm - timedelta(days=covered), frm - timedelta(days=1)
    return {"days": days, "from": frm, "to": to, "covered": covered, "asked": asked,
            "clamped": frm != asked, "prev": (p_frm, p_to) if p_frm >= DATA_START else None}


def build(data_dir: Path, work_dir: Path, covered: int | None = None):
    """Run the prototype's analysis over the CSVs in data_dir. covered: the
    days the window spans, for per-week figures (else the sessions' own span)."""
    import importlib
    # a --csv folder straight from an export has the waitlist readings but not
    # yet the two columns export() merges into sessions.csv
    try:
        import pandas as pd
        sp, wp = Path(data_dir) / "sessions.csv", Path(data_dir) / "waitlists.csv"
        if sp.exists() and wp.exists() and "waitlist_first_at" not in pd.read_csv(sp, nrows=0).columns:
            add_waitlist_times(Path(data_dir))
    except Exception as e:
        print(f"  waitlist times: skipped ({type(e).__name__})")
    os.environ["INSIGHTS_DATA"] = str(data_dir)
    os.environ["INSIGHTS_WORK"] = str(work_dir)
    import venue_report as R
    R.DATA, R.WORK = data_dir, work_dir
    import report_more as M
    import build_overview as B
    importlib.reload(M)
    importlib.reload(B)
    B.COVERED_DAYS = covered
    M.main()                      # market-wide only; writes report_more.json, which build_overview reads
    d, net = B.main()
    # courts free for the whole hour, per venue x weekday x hour (court_free.py)
    try:
        import pandas as pd
        import court_free
        cp = Path(data_dir) / "courthire.csv"
        d["courtFree"] = court_free.summarise(pd.read_csv(cp) if cp.exists() else None)
        mp = Path(data_dir) / "courthire_meta.json"
        meta = json.loads(mp.read_text()) if mp.exists() else {"ok": cp.exists(), "weeksRead": None}
        d["courtFree"].update(ok=bool(meta.get("ok")) and bool(d["courtFree"]["rows"]),
                              weeksRead=meta.get("weeksRead"))
    except Exception as e:
        print(f"  courtFree: skipped ({type(e).__name__})")
        d["courtFree"] = {"cols": [], "rows": [], "ok": False, "weeksRead": 0}
    import views as VW
    VW.hire_takings(d)
    import figures as FG
    FG.where_finish(d)            # where to run a new session needs the courts free (figures.py)
    return d, net


def carry_over(d: dict, days: int, covered, figures, digest):
    """The seven figures and "what changed" are worked out once, on the first
    window that builds (the longest asked for, unless it was skipped or
    failed), and every later window shows that window's. Each carries the
    source window's length as asked (fromWindow) and the days it really
    covers (fromCovered), so the page never says "90 days" for 49. Returns the
    (figures, digest) to carry into the next window."""
    if figures is None:
        if d.get("figures") is not None:
            d["figures"] = dict(d["figures"], fromWindow=days, fromCovered=covered)
            figures = d["figures"]
    elif figures:
        d["figures"] = dict(figures)              # keeps the source's fromWindow / fromCovered
    dg = d.get("digest") or {}
    if digest is None and dg.get("from"):
        d["digest"] = dict(dg, fromWindow=days, fromCovered=covered)
        digest = d["digest"]
    elif digest:
        d["digest"] = dict(digest)
    return figures, digest


def _figures_for(fg: dict, ids: set) -> dict:
    """The seven figures, tracked venues only."""
    import copy
    fg = copy.deepcopy(fg)
    keep = lambda dct: {k: v for k, v in (dct or {}).items() if int(k) in ids}
    for k in ("needCourt", "cutOrMove"):
        if isinstance(fg.get(k), dict):
            fg[k]["city"] = [r for r in fg[k].get("city", []) if r["v"] in ids]
            fg[k]["venues"] = keep(fg[k].get("venues"))
    for k in ("retention", "sameFaces", "refilled", "leaning", "where"):
        if isinstance(fg.get(k), dict) and "venues" in fg[k]:
            fg[k]["venues"] = keep(fg[k]["venues"])
    q = fg.get("quiet")
    if isinstance(q, dict):
        q["venues"] = keep(q.get("venues"))
        for vv in q["venues"].values():
            vv["to"] = [t for t in vv.get("to", []) if t[0] in ids]
    sw = fg.get("switching")
    if isinstance(sw, dict):
        sw["venues"] = keep(sw.get("venues"))
        sw["flows"] = [f for f in sw.get("flows", []) if f[0] in ids and f[1] in ids]
        for vv in sw["venues"].values():
            vv["to"] = [t for t in vv.get("to", []) if t[0] in ids]
            vv["from"] = [t for t in vv.get("from", []) if t[0] in ids]
    for key in ("prices", "groups", "paths", "health"):
        if isinstance(fg.get(key), dict) and isinstance(fg[key].get("venues"), dict):
            fg[key]["venues"] = keep(fg[key]["venues"])
    pg = fg.get("pages")
    if isinstance(pg, dict):
        pg["venues"] = keep(pg.get("venues"))
        for vv in pg["venues"].values():
            vv["travel"] = [t for t in vv.get("travel", []) if t["v"] in ids]
    return fg


def shareable(d: dict, net: dict) -> dict:
    """The aggregate view: tracked venues only; no player rows or ties; anything
    that counts a group of players needs 5 or more of them."""
    d = dict(d)
    d["venues"] = [v for v in d["venues"] if v.get("tracked")]
    ids = {v["id"] for v in d["venues"]}
    d["sessions"] = [s for s in d["sessions"] if s["v"] in ids]
    sh = d.get("shares") or {}
    if sh:
        d["shares"] = dict(sh, rows=[r for r in sh.get("rows", []) if r[0] in ids and r[1] in ids and r[2] >= MIN_GROUP],
                           base={k: n for k, n in sh.get("base", {}).items() if int(k) in ids})
    # the co-play network: only the weekly sessions, sessions that share
    # regulars, and a few counts for Staff. Player-level groups, ties, layouts
    # and the "partners" figures stay inside the build (play circle, later).
    net = dict(net)
    keep_city = ("events", "eventCap", "rosterSessions", "sessions", "bookings")
    series = [{k: v for k, v in x.items() if k not in ("cm", "also")} for x in net.get("series", [])]
    shared = net.get("shared") or {"city": [], "venues": {}}
    shared = {"city": [p for p in shared["city"] if p["va"] in ids and p["vb"] in ids and p["shared"] >= MIN_GROUP],
              "venues": {k: [p for p in lst if p["va"] in ids and p["vb"] in ids and p["shared"] >= MIN_GROUP]
                         for k, lst in shared["venues"].items() if int(k) in ids}}
    d["net"] = {"city": {k: v for k, v in net.get("city", {}).items() if k in keep_city},
                "series": series, "shared": shared}
    for k in ("digest", "scorecard"):
        if d.get(k) and isinstance(d[k].get("venues"), dict):
            d[k] = dict(d[k], venues={vk: vv for vk, vv in d[k]["venues"].items() if int(vk) in ids})
    d.pop("_where", None)
    if d.get("figures"):
        d["figures"] = _figures_for(d["figures"], ids)
    if d.get("courtFree"):
        cf = d["courtFree"]
        d["courtFree"] = dict(cf, rows=[r for r in cf.get("rows", []) if r[0] in ids])
    d["levelFit"] = [r for r in d.get("levelFit", []) if r["v"] in ids]
    d["levelClass"] = [r for r in d.get("levelClass", []) if r["v"] is None or r["v"] in ids]
    d["levelMix"] = [r for r in d.get("levelMix", []) if r["v"] in ids and r["players"] >= MIN_GROUP]
    if d.get("newret"):
        d["newret"] = dict(d["newret"], venues={k: v for k, v in d["newret"]["venues"].items() if int(k) in ids})
    if d.get("ratings"):
        d["ratings"] = dict(d["ratings"], venues={k: v for k, v in d["ratings"]["venues"].items() if int(k) in ids},
                            programmes=[x for x in d["ratings"]["programmes"] if x["v"] in ids])
    if d.get("pm"):
        d["pm"] = dict(d["pm"], venues={k: v for k, v in d["pm"].get("venues", {}).items() if int(k) in ids})
        if d["pm"].get("v2"):
            v2 = d["pm"]["v2"]
            d["pm"]["v2"] = dict(v2, venues={k: v for k, v in v2.get("venues", {}).items() if int(k) in ids},
                                 rooms=[r for r in v2.get("rooms", []) if r["v"] in ids])
    if d.get("prev"):
        p = dict(d["prev"])
        p["sessions"] = [x for x in p["sessions"] if x[0] in ids]
        p["venuePlayers"] = {k: n for k, n in p.get("venuePlayers", {}).items() if int(k) in ids}
        d["prev"] = p
    # last: every player count and player-based rate must be 5+ (privacy.py)
    import privacy
    return privacy.enforce(d)


def dupr_log(ratelog, reads):
    """The roster rating log plus the signed-in DUPR readings, in the log's
    shape (pbp_user_id, seen_at, rating), for pm_v2's DUPR history."""
    import pandas as pd
    if reads is None or not len(reads):
        return ratelog
    r = reads.rename(columns={"read_at": "seen_at", "doubles": "rating"})[["pbp_user_id", "seen_at", "rating"]]
    if ratelog is None or not len(ratelog):
        return r
    return pd.concat([ratelog, r], ignore_index=True)


# each player's PM level page (pm_player.build), filled by pm_run
PLAYERS: dict = {"rows": [], "series": {}}


def store_session_prices(client, url, h, chunk=2000):
    """Each session's per-session price (venue_report.session_prices: a season
    split into its weeks, or blank) to ins_session_prices (record_session_prices,
    migration 20270222100000), so the live Insights reads count a $250 league
    as its weekly share, never $250 a night. Sessions with no listed price are
    skipped. Prints counts only."""
    import build_overview as B
    s = (B.LAST or {}).get("s")
    if s is None or s.empty or "price_basis" not in s:
        return 0
    s = s[s["price_basis"].notna()]
    rows = [{"k": str(k), "p": None if p != p else round(float(p), 2), "m": None if m != m else round(float(m), 2), "b": b}
            for k, p, m, b in zip(s["session_key"], s["price_n"], s["mprice_n"], s["price_basis"])]
    n = 0
    for i in range(0, len(rows), chunk):
        res = rpc(client, url, h, "record_session_prices", {"p_rows": rows[i:i + chunk]})
        n += res if isinstance(res, int) else 0
    return n


def store_pm_players(client, url, h, run_id, chunk=400):
    """Each player's page to pm_players / pm_series (record_pm_players,
    migration 20270216100000), in chunks; the last call drops the previous
    night's rows. Prints counts only."""
    rows, series = PLAYERS["rows"], PLAYERS["series"]
    if not rows or run_id is None:
        return None
    n = 0
    for k in range(0, len(rows), chunk):
        last = k + chunk >= len(rows)
        res = rpc(client, url, h, "record_pm_players", {
            "p_run_id": run_id, "p_players": clean(rows[k:k + chunk]),
            "p_series": clean(series) if last else {}, "p_final": last})
        n += (res or {}).get("players", 0) if isinstance(res, dict) else 0
    return n


def pm_run(frm, to):
    """The PM level: fitted once a day on the longest window. v1 (pm_level.py)
    and v2 (pm_v2.py) both run; v2 sits in summary["v2"]. Returns (summary for
    the build, v2's summary and per-player levels for record_pm_run)."""
    import build_overview as B
    import pm_level as PM
    import venue_report as R
    if not B.LAST:
        return None, None, []
    t0 = time.time()
    summary, _ = PM.fit_and_test(B.LAST["m"], B.LAST["s"], frm, to)
    if summary:
        summary["seconds"] = round(time.time() - t0)
    v2, levels = None, []
    try:
        import pm_v2 as V2
        det = {}
        v2, levels = V2.fit(B.LAST["m"], B.LAST["s"], dupr_log(R.RATELOG, R.PBPREADS), frm, to, detail=det)
        if v2 and det:
            # each player's page for staff (Look up a player): stored by
            # store_pm_players after record_pm_run, never in the insights file
            try:
                import pm_player as PP
                t1 = time.time()
                PLAYERS["rows"], PLAYERS["series"] = PP.build(det, B.LAST.get("vmap", {}), B.LAST["m"],
                                                              R.RATELOG, R.PBPREADS)
                print(f"PM level players: {len(PLAYERS['rows'])} pages in {round(time.time() - t1)}s")
            except Exception as e:
                print(f"PM level players: skipped ({type(e).__name__})")
    except Exception as e:                       # v2 never stops the build
        print(f"PM level v2: skipped ({type(e).__name__}: {e})")
    if summary is not None and v2:
        summary["v2"] = v2
    elif v2:
        summary = {"version": "v1", "status": "not fitted", "v2": v2}
    return summary, v2, levels


def clean(o):
    """NaN/inf -> None so the JSON is valid for Postgres."""
    if isinstance(o, float):
        return None if o != o or o in (float("inf"), float("-inf")) else o
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    return o


PM_DAYS = int(os.environ.get("PM_WINDOW_DAYS") or 365)   # the PM level's own window (the fade does the rest)


def fit_pm(client, url, h, frm, to):
    """Fit the PM level on the data build_overview last loaded (B.LAST), store
    its levels and player pages, and return its summary (False if it failed)."""
    pm = None
    try:
        pm, v2, levels = pm_run(frm, to)
        if v2 and levels:
            # v2's levels are the ones kept each night (the history
            # progression and graduation will read)
            res = rpc(client, url, h, "record_pm_run", {
                "p_run": clean({"version": v2["version"], "from": str(frm), "to": str(to),
                                "settings": v2["settings"], "tests": v2["tests"],
                                "summary": {k: v for k, v in v2.items()
                                            if k not in ("tests", "venues", "rooms", "settings")}}),
                "p_levels": levels})
            pm["runId"] = res.get("run_id") if isinstance(res, dict) else None
            try:
                print(f"PM level players stored: {store_pm_players(client, url, h, pm['runId'])}")
            except Exception as e:
                print(f"PM level players: not stored ({type(e).__name__})")
            print(f"PM level v2: {v2['players']} players, tests {v2['tests']}, "
                  f"{v2.get('seconds')}s, stored {res}")
        if pm and pm.get("tests") is not None:
            print(f"PM level v1: {pm.get('players')} players, tests {pm['tests']}")
    except Exception as e:
        print(f"PM level: skipped ({type(e).__name__}: {e})")
        pm = False
    return pm


def pm_window(client, url, h, to, longest_from):
    """The PM level on up to PM_DAYS of data, when that reaches further back
    than the longest Insights window; None when it doesn't (then it's fitted on
    the longest window as before, at no extra cost). Old sessions fade with
    the 8-week half-life rather than dropping off at 90 days."""
    w = window(PM_DAYS, to)
    if w["covered"] <= 0 or w["from"] >= longest_from:
        return None
    t0 = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        data_dir, work_dir = Path(tmp) / "data", Path(tmp) / "work"
        data_dir.mkdir()
        work_dir.mkdir()
        n = export(client, url, h, w["from"], to, data_dir, skip=("courthire", "waitlists", "slotshifts"))
        if not n["sessions"]:
            return None
        build(data_dir, work_dir, w["covered"])
        pm = fit_pm(client, url, h, w["from"], to)
    print(f"PM level window {PM_DAYS}d ({w['from']} to {to}) in {time.time() - t0:.0f}s")
    return pm


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", help="build from CSV exports in this folder instead of Supabase")
    ap.add_argument("--out", help="write the result here instead of storing it")
    ap.add_argument("--csv-prev", help="with --csv: CSV exports of the period before, for data['prev']")
    a = ap.parse_args()

    if a.csv:
        with tempfile.TemporaryDirectory() as w:
            d, net = build(Path(a.csv), Path(w))
            pm, _, _ = pm_run(d["city"]["from"], d["city"]["to"])
            if pm:
                d["pm"] = pm
            if a.csv_prev:
                import build_overview as B
                d["prev"] = B.prev_summary(Path(a.csv_prev))
            import views as VW
            VW.scorecard_changes(d)
        out = clean(dict(shareable(d, net), window={"days": None, "builtAt": datetime.now(timezone.utc).isoformat()}))
        Path(a.out or "insights.json").write_text(json.dumps(out, separators=(",", ":"), default=str))
        print(f"{len(out['venues'])} venues, {len(out['sessions'])} sessions -> {a.out or 'insights.json'}")
        return 0

    import httpx
    url, h = sb()
    windows = sorted({int(x) for x in os.environ.get("INSIGHTS_WINDOWS", "7,28,90").split(",") if x.strip()}, reverse=True)
    pm = None                      # the PM level, fitted on the longest window, shown with every window
    prices_stored = False          # per-session prices, stored once from the longest window
    to = datetime.now(MEL).date() - timedelta(days=1)
    ok = 0
    courthire = {}                 # court hire, fetched once for the longest window (export())
    figures = None                 # the seven figures are "as of now": every window shows the longest's
    digest = None                  # "what changed" is the same last 7 days vs the 4 weeks before for
                                   # every window; windows too short to hold 5 weeks use the longest's
    with httpx.Client(timeout=300) as client:
        if windows:
            try:
                got = pm_window(client, url, h, to, window(windows[0], to)["from"])
                if got is not None:
                    pm = got
            except Exception as e:
                print(f"PM level window: skipped ({type(e).__name__}: {e})")
        for days in windows:
            w = window(days, to)
            frm = w["from"]
            if w["covered"] <= 0:
                print(f"{days}d: ends before {DATA_START}; skipped")
                continue
            t0 = time.time()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    data_dir, work_dir = Path(tmp) / "data", Path(tmp) / "work"
                    data_dir.mkdir()
                    work_dir.mkdir()
                    n = export(client, url, h, frm, to, data_dir, courthire=courthire)
                    if not n["sessions"]:
                        print(f"{days}d: no sessions between {frm} and {to}; skipped")
                        continue
                    d, net = build(data_dir, work_dir, w["covered"])
                    if not prices_stored:
                        prices_stored = True
                        try:
                            print(f"Session prices stored: {store_session_prices(client, url, h)}")
                        except Exception as e:
                            print(f"Session prices: not stored ({type(e).__name__})")
                    if pm is None:
                        pm = fit_pm(client, url, h, frm, to)
                    if pm:
                        d["pm"] = pm
                    # the period before, the same length (as covered), never before
                    # DATA_START: when it would be, there is no "prev" and the page
                    # shows no comparison
                    prev_dir = Path(tmp) / "prev"
                    prev_dir.mkdir()
                    if w["prev"] is None:
                        print(f"{days}d: previous period would start before {DATA_START}; omitted")
                    else:
                        try:
                            p_frm, p_to = w["prev"]
                            pn = export(client, url, h, p_frm, p_to, prev_dir, skip=("courthire", "waitlists", "pbpreads"))
                            if pn["sessions"]:
                                import build_overview as B
                                d["prev"] = dict(B.prev_summary(prev_dir), asked=[str(p_frm), str(p_to)])
                        except Exception as e:
                            print(f"{days}d: previous period skipped ({type(e).__name__}: {e})")
                    import views as VW
                    VW.scorecard_changes(d)
                    figures, digest = carry_over(d, days, w["covered"], figures, digest)
                # days: the window asked for (the page's period and the row key);
                # from/to/covered: what it actually spans after the DATA_START cut
                out = clean(dict(shareable(d, net), window={
                    "days": days, "from": str(frm), "to": str(to), "covered": w["covered"],
                    "clamped": w["clamped"], "askedFrom": str(w["asked"]), "dataStart": str(DATA_START),
                    "builtAt": datetime.now(timezone.utc).isoformat(), "exported": n}))
                body = json.dumps({"days": days, "built_at": out["window"]["builtAt"], "data": out},
                                  separators=(",", ":"), default=str)
                # storing a big build can hit the statement timeout while something
                # else is busy: up to two more tries, 20 s apart (28 Nov 2026)
                for attempt in range(3):
                    r = client.post(f"{url}/rest/v1/insights_builds?on_conflict=days",
                                    headers={**h, "Prefer": "resolution=merge-duplicates,return=minimal"},
                                    content=body)
                    if r.status_code < 300 or "57014" not in r.text or attempt == 2:
                        break
                    print(f"{days}d: storing {len(body) // 1024} KB timed out; trying again in 20 s")
                    time.sleep(20)
                if r.status_code >= 300:
                    raise RuntimeError(f"store ({len(body) // 1024} KB): HTTP {r.status_code} {r.text[:300]}")
                ok += 1
                print(f"{days}d ({frm} to {to}): {n} -> {len(out['venues'])} venues, "
                      f"{len(out['sessions'])} sessions, {len(body) // 1024} KB in {time.time() - t0:.0f}s")
            except Exception as e:
                import traceback
                print(f"{days}d: FAILED {type(e).__name__}: {e}")
                # where it failed: file, line and function only (no data), so a
                # public log never carries a name or an id
                for fr in traceback.extract_tb(e.__traceback__)[-6:]:
                    print(f"    at {Path(fr.filename).name}:{fr.lineno} in {fr.name}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
