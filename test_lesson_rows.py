from push_to_supabase import _lesson_rows


def test_every_lesson_with_its_courts_series_and_cancellation():
    lessons = [
        {"id": 11, "lesson_date": "2026-12-10", "hour_start": 64800, "hour_end": 72000, "batch_id": 7,
         "draft_court_ids": [3, 1, 3], "capacity": 16, "player_count": 12, "status": "open",
         "created_at": "2026-11-01T00:00:00Z", "customized": True},
        {"id": 12, "lesson_date": "2026-12-03", "batch_id": 7, "deleted_at": "2026-12-01T02:00:00Z"},
        {"id": 13, "lesson_date": "2027-09-01"},            # too far ahead
        {"lesson_date": "2026-12-10"},                       # no id
        {"id": 14, "lesson_date": "2026-12-11", "draft_court_ids": ["x", None, True]},
    ]
    rows = {r["lesson_id"]: r for r in _lesson_rows("social", 1883, lessons, "2026-12-09")}
    assert set(rows) == {11, 12, 14}
    a = rows[11]
    assert a["court_ids"] == [1, 3] and a["batch_id"] == "7" and a["start_time"] == "18:00:00"
    assert a["venue_id"] == "pbp-1883" and a["customized"] is True and a["deleted_at"] is None
    assert rows[12]["deleted_at"] == "2026-12-01T02:00:00Z"
    assert rows[14]["court_ids"] is None
