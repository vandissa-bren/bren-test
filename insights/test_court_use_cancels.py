import pandas as pd
import numpy as np

import court_use as CU
import venue_cancels as VC


def _s(fid, start, dur, cap):
    return {"fid": fid, "starts_at": pd.Timestamp(start, tz="Australia/Melbourne").tz_convert("UTC"),
            "dur_h": dur, "capacity": cap}


def test_courts_shared_by_places_across_the_slots():
    f = pd.DataFrame([_s(1, "2026-12-10 18:00", 2, 16), _s(1, "2026-12-10 18:00", 2, 8),
                      _s(1, "2026-12-10 09:00", 1, 12), _s(2, "2026-12-10 18:00", 2, 16)])
    ch = pd.DataFrame([{"fid": 1, "slot_date": "2026-12-10", "slot_start": f"{h:02d}:{m:02d}:00", "programmed": 6}
                       for h in (18, 19) for m in (0, 30)] +
                      [{"fid": 1, "slot_date": "2026-12-10", "slot_start": "09:00:00", "programmed": 0},
                       {"fid": 1, "slot_date": "2026-12-10", "slot_start": "09:30:00", "programmed": 0}])
    c = CU.courts_from_grid(f, ch)
    # 6 courts shared 16:8 -> 4 and 2; the grid shows no courts at 9 AM; venue 2 isn't in the grid
    assert c.tolist()[:2] == [4.0, 2.0] and np.isnan(c[2]) and np.isnan(c[3])


def test_a_lesson_dropped_from_its_page_is_a_venue_cancellation():
    t0, t1 = "2026-12-13T10:00:00Z", "2026-12-18T10:00:00Z"
    rows = [
        # still listed on the latest read
        {"lesson_id": 1, "lesson_date": "2026-12-16", "read_at": t1},
        # gone from the latest read while still upcoming: cancelled
        {"lesson_id": 2, "lesson_date": "2026-12-17", "read_at": t0},
        # marked deleted
        {"lesson_id": 3, "lesson_date": "2026-12-14", "read_at": t1, "deleted_at": "2026-12-14T01:00:00Z"},
        # already played when last seen: not a cancellation
        {"lesson_id": 4, "lesson_date": "2026-12-13", "read_at": t0},
    ] + [{"lesson_id": 10 + i, "lesson_date": "2026-12-15", "read_at": t1} for i in range(8)]
    x = pd.DataFrame([{"program_slug": "p", "venue_id": "pbp-9", "batch_id": "b", "first_read": t0,
                       "session_key": f"pbp-{r['lesson_id']}", **r} for r in rows])
    out = VC.build(x, {9: {"name": "Venue"}})
    assert out["since"] == "2026-12-14"
    # lesson 4 is dated before tracking began, so it isn't counted; lessons count once their day has passed
    assert out["lessons"] == 11 and out["cancelled"] == 2
    assert out["venues"][0]["name"] == "Venue" and out["venues"][0]["pct"] == round(100 * 2 / 11, 1)
