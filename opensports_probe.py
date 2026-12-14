"""
opensports_probe.py -- what does a signed-in OpenSports account add?

Signed out, the OpenSports API gives sessions (listFiltered) and clubs
(groups/listOne), but a session's description (/app/posts/listOne) and who is
going (/app/posts/attendees) answer "Error authenticating user!". The website
sends its login as three headers, Os-Token-Id, Os-Token-Value and Os-User-Id
(14 Dec 2026), read here from OS_TOKEN_ID, OS_TOKEN_VALUE and OS_USER_ID.

First run (14 Dec): signed in, listOne gives the description; attendees is
refused (organisers only). listOne also carries `going` and `waitlist`.

For a few upcoming sessions of the clubs Blake approved, this asks listOne
signed in and prints the SHAPE of the answer only: description length, the
fields of `going`, `waitlist`, `reviews` and `scores` and how many entries
have each filled in, and the session's fees, taxes, discounts and memberships
(venue settings). It never prints a token, a description or anyone's name,
because Actions logs on this repo are public.

    OS_TOKEN_ID=... OS_TOKEN_VALUE=... OS_USER_ID=... python opensports_probe.py

Exit code 0 always: it's a look, not a check.
"""
from __future__ import annotations

import json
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
        # The API's messages can start with the account's first name: drop it.
        msg = (j.get("message") or "").split(",", 1)[-1].strip()[:60]
        print(f"  listOne: HTTP {r.status_code} response {j.get('response')} {msg}")
        if isinstance(res, dict):
            if isinstance(res.get("description"), str):
                print(f"    description: {len(res['description'])} characters")
            print(f"    hideAttendees {res.get('hideAttendees')}, registeredAttendees {res.get('registeredAttendees')}")
            # Who is going: field names, and how many people have each filled in.
            for k in ("going", "waitlist", "reviews", "scores"):
                v = res.get(k)
                print(f"    {k}: {shape(v)}")
                people = v if isinstance(v, list) else next((x for x in (v or {}).values() if isinstance(x, list)), []) if isinstance(v, dict) else []
                if people and isinstance(people[0], dict):
                    filled = {}
                    for person in people:
                        for kk, vv in (person.items() if isinstance(person, dict) else []):
                            if vv not in (None, "", [], {}):
                                filled[kk] = filled.get(kk, 0) + 1
                    print(f"      {len(people)} entries; filled (how many): "
                          + ", ".join(f"{kk} {n}" for kk, n in sorted(filled.items())))
                    nested = {kk: shape(vv) for kk, vv in people[0].items() if isinstance(vv, (dict, list))}
                    if nested:
                        print(f"      nested in the first: {nested}")
            # Prices: fees and taxes are the venue's settings, not anyone's data.
            for k in ("fees", "taxes", "discounts", "memberships"):
                v = res.get(k)
                print(f"    {k}: {json.dumps(v, default=str)[:400]}")
            print(f"    data: {shape(res.get('data'))}  place: {shape(res.get('place'))}")
        time.sleep(1)


if __name__ == "__main__":
    main()
