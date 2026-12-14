"""
test_availability_opensports.py -- OpenSports groups in /api/pbp/availability
(14 Dec 2026).

fetch_opensports.py (its own repo) saves `os-<groupId>` rows, platform
'opensports'. They join the PlayByPoint venues in the one list, without court
blocks, with their markdown descriptions read by key like PBP's, and without
the sessions also listed on PlayByPoint (duplicate_of).

Run: python3 test_availability_opensports.py
"""
import asyncio, json, os, sys, tempfile
import api_server as a

failures = []
def check(label, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + ("" if cond else f"  {detail}"))
    if not cond: failures.append(label)

PBP = [{"id": 101, "name": "Test Hall", "slug": "testhall", "by_date": {},
        "sessions": [{"title": "Social", "date": "2026-12-15", "start": "18:00", "end": "20:00",
                      "lesson_id": 901, "description_html": "<p>Hi</p>", "description": "Hi"}]}]
MD = "# Social play\n\n- Rotate on and off courts"
OS = [{"id": "os-3376", "name": "Pickle Park Caulfield", "slug": "picklepark", "platform": "opensports",
       "sessions": [
           {"title": "Social Play", "date": "2026-12-15", "start": "09:30", "end": "11:30", "post_id": 1,
            "description": "Social play\n\n• Rotate on and off courts", "description_md": MD,
            "url": "https://opensports.net/posts/x", "roster": []},
           {"title": "Also on PBP", "date": "2026-12-15", "start": "18:00", "post_id": 2,
            "duplicate_of": {"venue": "pbp-101", "lesson_id": 901}},
       ]},
      {"id": "os-4680", "name": "Major League Sports", "slug": "majorleaguesports", "platform": "opensports",
       "sessions": [{"title": "Open play", "date": "2026-12-15", "start": "18:40", "post_id": 3}]}]

calls = []
async def fake_read(platform, attempts=3):
    calls.append(platform)
    return json.loads(json.dumps(PBP if platform == "playbypoint" else OS if platform == "opensports" else []))
a._read_from_supabase = fake_read

async def avail(ids=None):
    a._availability_cache.clear()
    return await a.pbp_availability(date="2026-12-15", from_time="00:00", to_time="23:30",
                                     venue_ids=ids, pm_user_id=None, authorization=None)

async def main():
    print("\n-- one list --")
    r = await avail()
    ids = [v["id"] for v in r["venues"]]
    check("PBP venue first, then the two groups", ids == [101, "os-3376", "os-4680"], ids)
    pp = r["venues"][1]
    check("platform opensports", pp["platform"] == "opensports")
    check("no court blocks", pp["court_blocks"] == [])
    check("the PBP duplicate is left out", [s["title"] for s in pp["sessions"]] == ["Social Play"],
          [s["title"] for s in pp["sessions"]])
    s = pp["sessions"][0]
    check("no description in the list", not any(k in s for k in ("description", "description_md", "description_html")))
    check("an about key instead", bool(s.get("about")))
    check("totals count both", r["total_sessions"] == 3, r["total_sessions"])

    print("\n-- descriptions by key --")
    got = (await a.pbp_abouts(keys=s["about"]))[s["about"]]
    check("markdown kept", got.get("description_md") == MD, got)
    check("plain text kept", got.get("description", "").startswith("Social play"))
    pbp_key = r["venues"][0]["sessions"][0]["about"]
    check("a PBP key is made as before", pbp_key == a._about_key("<p>Hi</p>", "Hi"))
    check("PBP description has no markdown", (await a.pbp_abouts(keys=pbp_key))[pbp_key]["description_md"] is None)

    print("\n-- venue_ids --")
    r = await avail("os-4680")
    check("one group asked for: only it", [v["id"] for v in r["venues"]] == ["os-4680"], [v["id"] for v in r["venues"]])
    calls.clear()
    r = await avail("101")
    check("one PBP venue asked for: only it", [v["id"] for v in r["venues"]] == [101])
    check("...and OpenSports isn't read", "opensports" not in calls, calls)
    r = await avail("101,os-3376")
    check("both kinds together", [v["id"] for v in r["venues"]] == [101, "os-3376"])
    r = await avail("rubbish")
    check("an id that is neither: nothing, no error", r["venues"] == [])

    print("\n-- the warm cache builds the same list --")
    a._availability_cache.clear()
    from datetime import date as D
    t = D(2026, 12, 15)
    await a._warm_single_date(t, json.loads(json.dumps(PBP)))
    warm = a._cache_get("availability:2026-12-15:00:00:23:30:all")
    check("warm list has the groups", warm and [v["id"] for v in warm["venues"]] == [101, "os-3376", "os-4680"])

    print("\n-- the disk snapshot keeps every platform --")
    with tempfile.TemporaryDirectory() as d:
        a._LAST_GOOD_PATH = os.path.join(d, "snap.json")
        a._last_good.clear()
        a._remember("playbypoint", PBP)
        a._remember("opensports", OS)
        a._last_good.clear()
        check("PBP still there after OpenSports was written", a._recall("playbypoint") == PBP)
        check("OpenSports there too", a._recall("opensports") == OS)

asyncio.run(main())
print(f"\n{'ALL PASSED' if not failures else f'{len(failures)} FAILED: ' + ', '.join(failures)}")
sys.exit(1 if failures else 0)
