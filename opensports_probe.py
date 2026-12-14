"""
opensports_probe.py -- what does a signed-in OpenSports account add?

Signed out, the OpenSports API gives sessions (listFiltered) and clubs
(groups/listOne), but a session's description (/app/posts/listOne) and who is
going (/app/posts/attendees) answer "Error authenticating user!". The website
sends its login as three headers, Os-Token-Id, Os-Token-Value and Os-User-Id
(14 Dec 2026), read here from OS_TOKEN_ID, OS_TOKEN_VALUE and OS_USER_ID.

For a few upcoming sessions of the clubs Blake approved, this asks both
endpoints signed in and prints the SHAPE of the answers only: status, field
names, description length, how many are going, and which fields a player
carries and how many of them have each one filled in. It never prints a token,
a description or anyone's name, because Actions logs on this repo are public.

    OS_TOKEN_ID=... OS_TOKEN_VALUE=... OS_USER_ID=... python opensports_probe.py

Exit code 0 always: it's a look, not a check.
"""
from __future__ import annotations

import os
import time

import httpx

API = "https://osapi.opensports.ca"
HEADERS = {
    "app-id": "8c5b94f6-fe1f-4651-9d3a-95a396ec3589",
    "buildnumber": "202202",
    "source": "oswebsite",
    "Accept": "*/*",
    "Origin": "https://opensports.net",
    "Referer": "https://opensports.net/",
}
# Pickle Park, Melbourne Bayside, Pickleball Manningham, Stonnington.
GROUPS = [3376, 3459, 3330, 6058]
PER_GROUP = 2


def shape(v):
    if isinstance(v, dict):
        return "{" + ", ".join(sorted(v)) + "}"
    if isinstance(v, list):
        return f"list[{len(v)}]"
    return type(v).__name__


def main() -> None:
    tid, tval, uid = (os.environ.get(k, "").strip() for k in ("OS_TOKEN_ID", "OS_TOKEN_VALUE", "OS_USER_ID"))
    if not (tid and tval and uid):
        print("OS_TOKEN_ID, OS_TOKEN_VALUE and OS_USER_ID must all be set.")
        return
    signed_in = {**HEADERS, "os-token-id": tid, "os-token-value": tval, "os-user-id": uid}
    out = httpx.Client(headers=HEADERS, timeout=30)
    inn = httpx.Client(headers=signed_in, timeout=30)

    posts = []
    for g in GROUPS:
        r = out.get(f"{API}/app/posts/listFiltered", params={"groupID": g, "upcoming": "true", "limit": 20})
        res = (r.json().get("result") or []) if r.status_code == 200 else []
        posts += [(g, p) for p in res[:PER_GROUP]]
        time.sleep(1)
    print(f"{len(posts)} sessions to try")

    for g, p in posts:
        pid, alias = p.get("id"), p.get("aliasID")
        print(f"\n== group {g} post {pid} (registered {p.get('registeredAttendees')}, max {p.get('maxAttendees')})")

        r = inn.get(f"{API}/app/posts/listOne", params={"aliasID": alias})
        j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        res = j.get("result")
        print(f"  listOne: HTTP {r.status_code} response {j.get('response')} {(j.get('message') or '')[:40]}")
        if isinstance(res, dict):
            print(f"    fields: {', '.join(sorted(res))}")
            for k in ("description", "details", "body", "about"):
                if isinstance(res.get(k), str):
                    print(f"    {k}: {len(res[k])} characters")
        time.sleep(1)

        r = inn.get(f"{API}/app/posts/attendees", params={"postID": pid})
        j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        res = j.get("result")
        print(f"  attendees: HTTP {r.status_code} response {j.get('response')} {(j.get('message') or '')[:40]} result {shape(res)}")
        people = res if isinstance(res, list) else next((v for v in (res or {}).values() if isinstance(v, list)), []) if isinstance(res, dict) else []
        if people:
            filled = {}
            for person in people:
                if isinstance(person, dict):
                    for k, v in person.items():
                        if v not in (None, "", [], {}):
                            filled[k] = filled.get(k, 0) + 1
            print(f"    {len(people)} people; fields filled (how many of them): "
                  + ", ".join(f"{k} {n}" for k, n in sorted(filled.items())))
            nested = {k: shape(v) for k, v in (people[0] if isinstance(people[0], dict) else {}).items() if isinstance(v, (dict, list))}
            if nested:
                print(f"    nested in the first: {nested}")
        time.sleep(1)


if __name__ == "__main__":
    main()
