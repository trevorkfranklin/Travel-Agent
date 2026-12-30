#!/usr/bin/env python3
"""Daily fast-flights price check: a capped, prioritized rotation over (route, weekend)
pairs, checkpointed. Changed 2026-12-29 (Trevor authorized) from unconditionally checking
every pair every day to a MAX_PAIRS-per-day rotation (never-checked pairs first, then
oldest-observed), because the prior unlimited-volume policy (~700-900+ requests/day) is the
prime suspect behind the chronic fast-flights/Google-Flights anti-abuse block that blocked
13 of the 14 days from 2026-12-17 through 2026-12-29 -- see config.json's
route_weekend_check_scope and fast_flights_total_block_note for the full rationale and
incident history. Override with the MAX_PAIRS env var for a one-off larger or smaller run."""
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
TODAY = date(2026, 12, 30)
CHECKPOINT_EVERY = 40
CONSEC_FAIL_STOP = 25  # circuit breaker: consecutive hard failures
MAX_PAIRS = int(os.environ.get("MAX_PAIRS", "100"))  # daily rotation cap, see module docstring
DEAL_THRESHOLD_PCT = 20

# Re-derived fresh from scratch on 2026-12-27 by fetching every literal event
# instance (not an inferred RRULE, not carried forward from any prior run's
# list) from ALL 9 calendars on the account via the Google Calendar MCP tool,
# and checking literal date-range overlap against each Sat/Sun in the
# lookahead window (today through calendar_lookahead_months=3 => 2027-03-27),
# per AGENT_PROMPT.md step 2-4's "always re-derive" guidance. The Finn and
# Fallon calendar's raw event list has two distinct recurring "Kids" series
# (a weekly single-day Thursday event, and a separate recurring 3-day
# Fri-Sat-Sun block -- one instance of which is the ~11-day winter-break span
# Dec18-28) plus one standalone 3-day block (Jan29-31) and a fourth series
# whose only fetched instance is the Feb5-7 3-day block (event
# 2vqeejluug8rgf9bon61opf59p_20270205, last updated 2026-12-24 -- newly
# Re-verified fresh 2026-12-29 (all 9 calendars, every literal Finn-and-Fallon event
# instance checked independently against every Sat/Sun from today through
# calendar_lookahead_months=3 out, i.e. through 2027-03-29). Blocked: Jan16-17,
# Jan30-31, Feb6-7, Feb20-21, Mar20-21 (each from the recurring 3-day Fri-Sat-Sun
# "Kids" block series). Available set is 8 weekends, identical to 12-27/12-28 -- no
# calendar drift.
AVAILABLE_WEEKENDS = [
    ("2027-01-01", "2027-01-03"),
    ("2027-01-08", "2027-01-10"),
    ("2027-01-22", "2027-01-24"),
    ("2027-02-12", "2027-02-14"),
    ("2027-02-26", "2027-02-28"),
    ("2027-03-05", "2027-03-07"),
    ("2027-03-12", "2027-03-14"),
    ("2027-03-26", "2027-03-28"),
]

# "Other event" conflicts per weekend (not exclusionary, just flagged in the email).
# Re-verified 2026-12-29 against the Texas A&M men's basketball calendar, the
# Holidays in United States calendar, and the primary calendar directly (the
# Texas A&M football, Wertheimer Middle School, Jazz-10UG, Patriots-10U and
# 9/80 Schedule calendars returned zero events in the whole lookahead window).
# Correction vs. 12-27/12-28: 2027-03-26/28 DOES have a conflict -- Easter Sunday
# falls on 2027-03-28 (Holidays in United States calendar), missed by prior runs
# because that far-edge weekend's own holiday-calendar entries weren't individually
# cross-checked before. Also added each weekend's own Trevor-9/80-off-day flag
# where the Friday departure date coincides with one (primary calendar "9/80"
# events), which prior runs' CONFLICTS dicts omitted even though the raw events
# were already being fetched.
CONFLICTS = {
    ("2027-01-01", "2027-01-03"): "Texas A&M basketball vs Auburn (Sat 1/2); New Year's Day (Fri 1/1, departure day)",
    ("2027-01-08", "2027-01-10"): "Texas A&M basketball @ South Carolina (Sat 1/9); Trevor's 9/80 off day (Fri 1/8, departure day)",
    ("2027-01-22", "2027-01-24"): "Tillie's Birthday! (Sat 1/23); Texas A&M basketball @ Ole Miss (Sat 1/23); Trevor's 9/80 off day (Fri 1/22, departure day)",
    ("2027-02-12", "2027-02-14"): "Texas A&M basketball vs Georgia (Sat 2/13); Valentine's Day (Sun 2/14)",
    ("2027-02-26", "2027-02-28"): "Texas A&M basketball @ LSU (Sat 2/27)",
    ("2027-03-05", "2027-03-07"): "Texas A&M basketball @ Texas (Sat 3/6); Trevor's 9/80 off day (Fri 3/5, departure day)",
    ("2027-03-12", "2027-03-14"): "Daylight Saving Time starts (Sun 3/14)",
    ("2027-03-26", "2027-03-28"): "Easter Sunday (Sun 3/28)",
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
