"""
player_ids.py  --  9 Dec 2026

PlayByPoint stopped sending each player's id on session rosters (around 8 Dec
2026): /api/public/clinics/lesson_players now gives only name, name_initials,
rating, avatar and is_child. Every roster job dropped players without an id,
so nothing was recorded. This puts an id back on each player, in order:

  1. PlayByPoint's id, if it ever comes back.
  2. The id in their avatar address (.../uploads/user/avatar/<id>/...): exact.
     About one player in five has an uploaded picture.
  3. Their name, if exactly one player we saved before (roster_people, filled
     by the roster job while ids were still sent) has it: 92% of players on
     9 Dec.
  4. A name several saved players share: the one whose last DUPR is within
     0.15 of today's, if exactly one is.
  5. Otherwise a stand-in id: a NEGATIVE number made from the name, so the
     same new player gets the same id every run, and can never clash with a
     real PlayByPoint id. Two new players with the same name share one.

The probe of 9 Dec (played_roster_probe.py): of 754 players, 152 had an avatar
id (141 of them agreed with the name match), 697 names matched one saved
player, 48 matched several, 9 were new.

Prints counts only, never names or ids.
"""
from __future__ import annotations

import collections
import re
import zlib

AVATAR_ID = re.compile(r"/uploads/user/avatar/(\d{4,10})/")
RATING_CLOSE = 0.15
# a booking made for someone without an account: not one person
GUEST = re.compile(r"^(guest|visitor|player|tbc|tba)\b|^\+\s*\d", re.I)


def avatar_id(avatar) -> int | None:
    m = AVATAR_ID.search(str(avatar or ""))
    return int(m.group(1)) if m else None


def name_key(name) -> str:
    return " ".join(str(name or "").split()).lower()


def stand_in_id(name) -> int:
    """A stable negative id for a player we can't otherwise place."""
    return -(zlib.crc32(name_key(name).encode("utf-8")) % 2_000_000_000 + 1)


def _num(r):
    try:
        x = float(r)
        return x if 1.0 <= x <= 8.0 else None
    except (TypeError, ValueError):
        return None


class Resolver:
    """people: {name_key: {id, ...}} from roster_people; last_rating: {id: DUPR}
    for ids that share a name."""

    def __init__(self, people: dict | None = None, last_rating: dict | None = None):
        self.people = people or {}
        self.last_rating = last_rating or {}
        self.how = collections.Counter()

    def id_for(self, u: dict) -> int | None:
        if not isinstance(u, dict):
            return None
        raw = u.get("id")
        if raw is not None:
            try:
                self.how["from PlayByPoint"] += 1
                return int(raw)
            except (TypeError, ValueError):
                pass
        a = avatar_id(u.get("avatar"))
        if a:
            self.how["from avatar"] += 1
            return a
        key = name_key(u.get("name"))
        if not key or GUEST.search(key):
            self.how["guest or no name"] += 1
            return None
        ids = self.people.get(key) or set()
        if len(ids) == 1:
            self.how["by name"] += 1
            return next(iter(ids))
        if len(ids) > 1:
            r = _num(u.get("rating"))
            if r is not None:
                close = [i for i in ids if self.last_rating.get(i) is not None
                         and abs(self.last_rating[i] - r) <= RATING_CLOSE]
                if len(close) == 1:
                    self.how["by name and rating"] += 1
                    return close[0]
            self.how["shared name, stand-in"] += 1
        else:
            self.how["new, stand-in"] += 1
        sid = stand_in_id(key)
        # the next roster with this name in this run finds the same player
        if not ids:
            self.people[key] = {sid}
        return sid

    def with_ids(self, users) -> list[dict]:
        """The roster's players, each with "id" set (dropped only if nameless)."""
        out = []
        for u in users or []:
            i = self.id_for(u)
            if i is not None:
                out.append({**u, "id": i})
        return out

    def summary(self) -> str:
        return ", ".join(f"{k} {n}" for k, n in sorted(self.how.items())) or "none"

    @classmethod
    async def load(cls, client, supabase_url: str, key: str) -> "Resolver":
        """Saved names (roster_people) and, for names several players share,
        each one's last DUPR seen on a roster. Never raises: with nothing
        loaded it still places players by avatar or stand-in."""
        h = {"apikey": key}
        people, start, page = collections.defaultdict(set), 0, 1000
        try:
            while True:
                r = await client.get(f"{supabase_url}/rest/v1/roster_people",
                                     params={"select": "pbp_user_id,name"},
                                     headers={**h, "Range-Unit": "items", "Range": f"{start}-{start + page - 1}"})
                if r.status_code not in (200, 206):
                    print(f"Player ids: saved names not read (HTTP {r.status_code})")
                    break
                rows = r.json()
                for x in rows:
                    k = name_key(x.get("name"))
                    if k:
                        people[k].add(int(x["pbp_user_id"]))
                if len(rows) < page:
                    break
                start += page
        except Exception as e:
            print(f"Player ids: saved names not read ({type(e).__name__})")
        shared = sorted({i for ids in people.values() if len(ids) > 1 for i in ids if i > 0})
        last = {}
        try:
            for k in range(0, len(shared), 150):
                chunk = shared[k:k + 150]
                r = await client.get(f"{supabase_url}/rest/v1/roster_sightings",
                                     params={"select": "pbp_user_id,rating_at_time",
                                             "pbp_user_id": f"in.({','.join(map(str, chunk))})",
                                             "rating_at_time": "not.is.null",
                                             "order": "last_seen.desc", "limit": "5000"},
                                     headers=h)
                if r.status_code not in (200, 206):
                    break
                for x in r.json():
                    i = int(x["pbp_user_id"])
                    if i not in last and _num(x.get("rating_at_time")) is not None:
                        last[i] = _num(x["rating_at_time"])
        except Exception:
            pass
        print(f"Player ids: {sum(len(v) for v in people.values())} saved players, "
              f"{len(shared)} share a name, {len(last)} of those with a DUPR")
        return cls(dict(people), last)
