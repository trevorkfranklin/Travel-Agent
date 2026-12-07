#!/usr/bin/env python3
"""Daily fast-flights price check: every (route, weekend) pair, checkpointed."""
import json
import os
import subprocess
import sys
import time
import random
import statistics
from datetime import date, timedelta

REPO = "/home/user/Travel-Agent"
PH_PATH = os.path.join(REPO, "state", "price_history.json")
SUMMARY_PATH = os.path.join(REPO, "scripts", "run_summary.json")
TODAY = date(2026, 12, 7)
CHECKPOINT_EVERY = 40
CONSEC_FAIL_STOP = 25  # circuit breaker: consecutive hard failures
MAX_PAIRS = int(os.environ.get("MAX_PAIRS", "100000"))
DEAL_THRESHOLD_PCT = 20

# All Sat/Sun weekends in the 3-month lookahead, Friday-departure/Sunday-return trip.
WEEKENDS = []
d = TODAY
end = date(2027, 3, 2)
while d <= end:
    if d.weekday() == 5:  # Saturday
        fri = d - timedelta(days=1)
        sun = d + timedelta(days=1)
        WEEKENDS.append((fri.isoformat(), sun.isoformat()))
    d += timedelta(days=1)

# Re-verified fresh from the raw Finn and Fallon event list (literal date-range
# overlap against each Sat/Sun, not an inferred RRULE, and not carried forward
# from any prior run's list) on 2026-12-06, per AGENT_PROMPT.md step 2-4's
# "always re-derive, don't trust a prior run's list" guidance. Of the 13 raw
# Sat/Sun weekends in the Dec2026-Mar2027 window, the literal Finn and Fallon
# multi-day "Kids" event spans found this run block: Dec19/20, Dec26/27 (both
# covered by one 11-day Dec18-28 winter-break span), Jan16/17 (Jan15-17 span),
# Jan30/31 (Jan29-31 span), Feb6/7 (Feb5-7 span), and Feb20/21 (Feb19-21 span)
# -- 6 blocked, 6 available (Dec11/13 weekend's cutoff is tomorrow so still
# bookable; Mar6/7 is also kids-blocked by a Mar5-7 span but falls right at the
# edge of the 3-month window so excluded from the pair scope either way).
# CORRECTION vs the 2026-12-05 run's note: that run claimed NO Finn and Fallon
# event overlapped Feb20/21 and treated it as available. A direct re-fetch of
# that calendar for the 2027-02-15..2027-02-25 range today found event id
# "0k9o1jrr6s28hk1ahaac6f157k_20270219" (updated 2026-04-23, not newly added --
# this was always there) with start=2027-02-19/end=2027-02-22, i.e. a literal
# Fri-Sat-Sun span covering Feb19/20/21. That 2026-12-05 claim was simply wrong
# (likely an oversight reading the raw event list). Feb20/21 is blocked this
# run and should stay blocked going forward unless the event itself changes --
# future runs: trust fresh literal re-derivation over any prior run's note,
# this one included.
# This also checked all other calendars on the account (Holidays, Texas A&M
# football/basketball, 9/80 Schedule, Wertheimer Middle School, Jazz-10UG,
# Patriots-10U) for any "Kids"-titled event; none found outside Finn and Fallon.
AVAILABLE_WEEKENDS = [
    ("2026-12-11", "2026-12-13"),
    ("2027-01-01", "2027-01-03"),
    ("2027-01-08", "2027-01-10"),
    ("2027-01-22", "2027-01-24"),
    ("2027-02-12", "2027-02-14"),
    ("2027-02-26", "2027-02-28"),
]

# "Other event" conflicts per weekend (not exclusionary, just flagged in the email).
# Re-verified 2026-12-06 against the Texas A&M men's basketball calendar, the
# Holidays in United States calendar, and the primary calendar directly.
CONFLICTS = {
    ("2026-12-11", "2026-12-13"): "Already booked: Cancun trip (Haven Riviera Cancun, Thu 12/10-Mon 12/14); Texas A&M basketball vs Florida State (Sat 12/12)",
    ("2027-01-01", "2027-01-03"): "Texas A&M basketball vs Auburn (Sat 1/2); New Year's Day (Fri 1/1, departure day)",
    ("2027-01-08", "2027-01-10"): "Texas A&M basketball @ South Carolina (Sat 1/9)",
    ("2027-01-22", "2027-01-24"): "Tillie's Birthday! (Sat 1/23); Texas A&M basketball @ Ole Miss (Sat 1/23)",
    ("2027-02-12", "2027-02-14"): "Texas A&M basketball vs Georgia (Sat 2/13); Valentine's Day (Sun 2/14)",
    ("2027-02-26", "2027-02-28"): "Texas A&M basketball @ LSU (Sat 2/27)",
}

KNOWN_PARSER_INDEXERROR_ROUTES = {"IAH-SJD"}  # seen failing consistently 2026-10-30


def load_ph():
    with open(PH_PATH) as f:
        return json.load(f)


def save_ph(d):
    tmp = PH_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=2)
    os.replace(tmp, PH_PATH)


def git_checkpoint(msg):
    subprocess.run(["git", "add", "state/price_history.json"], cwd=REPO, check=True)
    r = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=REPO)
    if r.returncode == 0:
        return  # nothing to commit
    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=REPO, check=True)
    for attempt in range(4):
        r = subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=REPO)
        if r.returncode == 0:
            return
        time.sleep(3 * (attempt + 1))
    print("WARNING: push failed after retries", file=sys.stderr)


def build_pairs(ph):
    routes = ph["routes"]
    pairs = []
    for route_key in routes.keys():
        for depart, ret in AVAILABLE_WEEKENDS:
            pairs.append((route_key, depart, ret))
    # priority: never-checked first, then oldest-last-checked
    def sort_key(p):
        route_key, depart, ret = p
        obs = routes[route_key].get("observations", [])
        matching = [o for o in obs if o["depart_date"] == depart and o["return_date"] == ret]
        if not matching:
            return (0, "")
        last_date = max(o["date"] for o in matching)
        return (1, last_date)
    pairs.sort(key=sort_key)
    return pairs


def query_price(origin, dest, depart, ret):
    from fast_flights import FlightQuery, Passengers, create_query, get_flights
    q = create_query(
        flights=[
            FlightQuery(date=depart, from_airport=origin, to_airport=dest),
            FlightQuery(date=ret, from_airport=dest, to_airport=origin),
        ],
        trip="round-trip", seat="economy",
        passengers=Passengers(adults=1, children=0, infants_in_seat=0, infants_on_lap=0),
        language="en", currency="USD",
    )
    result = get_flights(q)
    return min(f.price for f in result)


def main():
    ph = load_ph()
    routes = ph["routes"]
    pairs = build_pairs(ph)
    print(f"Total pairs: {len(pairs)}", file=sys.stderr)

    processed = 0
    ok_count = 0
    err_count = 0
    consec_fail = 0
    stopped_early = False
    stop_reason = None
    new_obs_count = 0
    skipped_known_bad = 0

    for i, (route_key, depart, ret) in enumerate(pairs):
        if processed >= MAX_PAIRS:
            stop_reason = f"MAX_PAIRS limit ({MAX_PAIRS}) reached"
            break
        origin, dest = route_key.split("-", 1)

        if route_key in KNOWN_PARSER_INDEXERROR_ROUTES:
            skipped_known_bad += 1
            processed += 1
            continue

        price = None
        last_err = None
        for attempt in range(2):
            try:
                price = query_price(origin, dest, depart, ret)
                break
            except Exception as e:
                last_err = e
                if attempt == 0:
                    time.sleep(2 + random.random() * 2)
        processed += 1

        if price is None:
            err_count += 1
            consec_fail += 1
            if isinstance(last_err, IndexError):
                pass  # parser quirk, not a block signal
            if consec_fail >= CONSEC_FAIL_STOP:
                stop_reason = f"error clustering: {consec_fail} consecutive failures"
                stopped_early = True
                break
        else:
            ok_count += 1
            consec_fail = 0
            obs = routes[route_key].setdefault("observations", [])
            obs.append({
                "date": TODAY.isoformat(),
                "depart_date": depart,
                "return_date": ret,
                "price": price,
                "source": "fast_flights_daily",
            })
            new_obs_count += 1
            routes[route_key]["last_checked_at"] = TODAY.isoformat()

        if processed % CHECKPOINT_EVERY == 0:
            save_ph(ph)
            git_checkpoint(
                f"Checkpoint: daily fast-flights observations (partial run in progress) "
                f"[{processed}/{len(pairs)}] (ok={ok_count} err={err_count})"
            )
            print(f"[{processed}/{len(pairs)}] ok={ok_count} err={err_count}", file=sys.stderr)

        time.sleep(1 + random.random())

    save_ph(ph)

    summary = {
        "date": TODAY.isoformat(),
        "total_pairs": len(pairs),
        "processed": processed,
        "ok": ok_count,
        "err": err_count,
        "skipped_known_bad_routes": skipped_known_bad,
        "new_observations": new_obs_count,
        "stopped_early": stopped_early,
        "stop_reason": stop_reason,
    }
    with open(SUMMARY_PATH, "w") as f:
        json.dump(summary, f, indent=2)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
