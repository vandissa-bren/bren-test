"""guide.py (28 Nov 2026): the new venue guide's figures on a small market."""
import os, sys
from datetime import date
import numpy as np
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
import guide as GD

SITE = {"id": 9, "name": "New Club", "lat": -37.7329, "lng": 144.8568, "courts": 5}
A = {"id": 1, "name": "Runway", "lat": -37.700, "lng": 144.880, "courts": 8}      # ~4 km
B = {"id": 2, "name": "Real Dill", "lat": -37.778, "lng": 144.780, "courts": 4}   # ~8 km
FAR = {"id": 3, "name": "Far Away", "lat": -37.80, "lng": 145.30, "courts": 6}    # ~40 km


def _market():
    rows, k = [], 0
    for fid, title, hm, fill, fg, lvl in [(1, "Advanced social", "18:00", 0.95, "Social & open play", "advanced"),
                                          (1, "Learn to play", "10:00", 0.15, "Learn to play", "beginner"),
                                          (2, "Intermediate social", "18:00", 0.92, "Social & open play", "intermediate"),
                                          (3, "Far social", "18:00", 0.99, "Social & open play", "intermediate")]:
        for w in range(10):
            d = pd.Timestamp("2026-09-22") + pd.Timedelta(weeks=w)
            k += 1
            rows.append({"session_key": f"s{k}", "fid": fid, "title": title, "lvl": lvl, "fgroup": fg,
                         "starts_at": pd.Timestamp(f"{d.date()} {hm}", tz="Australia/Melbourne").tz_convert("UTC"),
                         "capacity": 16, "fill": fill, "sold_out": fill >= 0.95, "so_h": 48.0, "price_hr": 12.5,
                         "dur_h": 2.0, "courts": 4, "hire_rate": 45.0, "waitlist_max": 2 if fill > 0.9 else 0})
    f = pd.DataFrame(rows)
    okv = []
    for p in range(40):
        venue = 1 if p < 20 else 2
        for s in f[f["fid"] == venue]["session_key"].head(3 + p % 3):
            okv.append({"pbp_user_id": p, "session_key": s, "fid": venue, "rating": 3.6 if p % 2 else 3.0})
        if p < 6:   # Real Dill players who also play at Runway
            pass
    for p in range(20, 27):
        for s in f[f["fid"] == 1]["session_key"].head(2):
            okv.append({"pbp_user_id": p, "session_key": s, "fid": 1, "rating": 3.0})
    okv = pd.DataFrame(okv)
    firsts = okv.drop_duplicates(["pbp_user_id", "fid"]).assign(first_date="2026-11-10", first_key=lambda d: d["session_key"])
    return f, okv, firsts


def test_guide_for_a_new_venue():
    f, okv, firsts = _market()
    vmap = {9: SITE, 1: A, 2: B, 3: FAR}
    g = GD.build(f, okv, firsts, vmap, date(2026, 11, 30), {"venues": {}})["venues"]["9"]
    names = [c["name"] for c in g["competitors"]]
    assert names == ["Runway", "Real Dill"]                  # nearest first; the far venue is out of range
    assert 5 <= g["range"] <= 15
    assert g["competitors"][0]["status"] in ("Full", "Busy", "Room")
    assert g["players"]["home"] == 40
    assert any(t["from"] == "Real Dill" and t["to"] == "Runway" and t["players"] == 7 for t in g["players"]["travel"])
    full = g["full"]
    assert [r["dow"] for r in full] == sorted(r["dow"] for r in full)     # Monday to Sunday
    assert all(r["fill"] >= 90 for r in full) and not any(r["venue"] == "Far Away" for r in full)
    w = g["week"]
    assert w["courts"] == 5 and w["sessions"]
    s = w["sessions"][0]
    assert s["courts"] <= 4 and s["price"] == 25 and s["hours"] == 2.0      # weeknight evening keeps a court for hire


def test_a_venue_with_nothing_nearby_gets_no_guide():
    f, okv, firsts = _market()
    vmap = {3: FAR, 1: A}
    out = GD.build(f[f["fid"] == 1], okv, firsts, vmap, date(2026, 11, 30), {"venues": {}})["venues"]
    assert "3" not in out


def test_the_example_week_never_needs_more_courts_than_the_venue_has():
    import guide as G
    rows = []
    k = 0
    for title, hm, fg, lvl in [("Intermediate social", "18:00", "Social & open play", "intermediate"),
                               ("Advanced social", "19:30", "Social & open play", "advanced"),
                               ("Youth league", "12:30", "League & ladder", "no level stated")]:
        for w in range(6):
            d = pd.Timestamp("2026-10-02") + pd.Timedelta(weeks=w)      # Fridays
            k += 1
            rows.append({"session_key": f"w{k}", "fid": 1, "title": title, "lvl": lvl, "fgroup": fg,
                         "starts_at": pd.Timestamp(f"{d.date()} {hm}", tz="Australia/Melbourne").tz_convert("UTC"),
                         "capacity": 20, "fill": 1.0, "sold_out": True, "so_h": 48.0, "price_hr": 12.5,
                         "dur_h": 2.0, "courts": 4, "hire_rate": 45.0, "waitlist_max": 1})
    x = G.FG._series(pd.DataFrame(rows))
    x["_part"] = x["_h"].map(G._part)
    x["kind"] = [G.kind_of(a, b) for a, b in zip(x["fgroup"], x["lvl"])]
    w = G.example_week(x, SITE, {1: A, 9: SITE})
    assert not any("league" in s["kind"].lower() for s in w["sessions"])
    # 6 PM and 7:30 PM overlap: together they fit in 5 courts
    assert sum(s["courts"] for s in w["sessions"]) <= 5


def test_player_groups_follow_the_sessions_they_book():
    f, okv, firsts = _market()
    g = GD.build(f, okv, firsts, {9: SITE, 1: A, 2: B, 3: FAR}, date(2026, 11, 30), {"venues": {}})["venues"]["9"]
    segs = {s["level"]: s for s in g["players"]["segments"]}
    # Runway's regulars book its advanced social and learn-to-play; Real Dill's its intermediate night
    assert set(segs) <= {"beginner", "intermediate", "advanced", "no level stated"}
    assert segs["intermediate"]["playsAt"][0] == "Real Dill"
    assert sum(s["players"] for s in segs.values()) == g["players"]["home"]


def test_players_who_travel_out_of_range_shape_the_week():
    f, okv, firsts = _market()
    far = f[f["fid"] == 3]["session_key"].head(2)     # fewer than at home, so home stays near
    extra = [{"pbp_user_id": p, "session_key": s, "fid": 3, "rating": 3.0} for p in range(10) for s in far]
    okv = pd.concat([okv, pd.DataFrame(extra)], ignore_index=True)
    g = GD.build(f, okv, firsts, {9: SITE, 1: A, 2: B, 3: FAR}, date(2026, 11, 30), {"venues": {}})["venues"]["9"]
    away = g["elsewhere"]
    assert away and away[0]["venue"] == "Far Away" and away[0]["players"] == 10
    reasons = [b["type"] for s in g["week"]["sessions"] for b in s["because"]]
    assert "elsewhere" in reasons
    assert {r["level"] for r in g["levelGap"]} == {"beginner", "intermediate", "advanced"}
