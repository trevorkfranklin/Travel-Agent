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
TODAY = date(2026, 12, 25)
CHECKPOINT_EVERY = 40
CONSEC_FAIL_STOP = 25  # circuit breaker: consecutive hard failures
MAX_PAIRS = int(os.environ.get("MAX_PAIRS", "100000"))
DEAL_THRESHOLD_PCT = 20

# Re-derived fresh from scratch on 2026-12-25 by fetching every literal event
# (not an inferred RRULE, not carried forward from any prior run's list) from
# ALL 9 calendars on the account via the Google Calendar MCP tool, and
# checking literal date-range overlap against each Sat/Sun in the lookahead
# window (today through calendar_lookahead_months=3 => 2027-03-25), per
# AGENT_PROMPT.md step 2-4's "always re-derive, don't trust a prior run's
# list" guidance. The Finn and Fallon calendar has two distinct recurring
# "Kids" series: a weekly single-day Thursday event, and a separate
# recurring 3-day Fri-Sat-Sun block (one instance of which extends to an
# ~11-day winter-break span, Dec18-28). Only the 3-day-block instances
# overlap a Sat/Sun: Dec26-27 (winter-break span), Jan16-17, Jan30-31,
# Feb6-7, Feb20-21, Mar20-21. No other calendar (Holidays, Texas A&M men's
# basketball, football [empty], 9/80 Schedule, Wertheimer Middle School,
# Jazz-10UG, Patriots-10U) has any "Kids"-titled event, and the primary
# calendar's only non-Kids events on these weekends are already folded into
# CONFLICTS below. Available set gained one weekend vs. 2026-12-24's run
# (2027-03-05/07) that the window's forward slide newly exposed as available
# -- the Finn and Fallon weekly-Thursday series has an unexplained 3-week gap
# between Feb25 and Mar18 (no Mar11 instance in the raw event list), so
# nothing blocks Mar6-7; this looks like the same class of "available
# weekend nobody had checked yet" gap documented in config.json's
# kids_calendar_reassessment_note, not a deliberate pattern. Per that note's
# lesson, trust the literal event list over any inferred regularity.
AVAILABLE_WEEKENDS = [
    ("2027-01-01", "2027-01-03"),
    ("2027-01-08", "2027-01-10"),
    ("2027-01-22", "2027-01-24"),
    ("2027-02-12", "2027-02-14"),
    ("2027-02-26", "2027-02-28"),
    ("2027-03-05", "2027-03-07"),
    ("2027-03-12", "2027-03-14"),
]

# "Other event" conflicts per weekend (not exclusionary, just flagged in the email).
# Re-verified 2026-12-25 against the Texas A&M men's basketball calendar, the
# Holidays in United States calendar, and the primary calendar directly.
# New vs. 2026-12-24: added the newly-available 2027-03-05/07 weekend
# (Texas A&M basketball vs Texas, Sat 3/6).
CONFLICTS = {
    ("2027-01-01", "2027-01-03"): "Texas A&M basketball vs Auburn (Sat 1/2); New Year's Day (Fri 1/1, departure day)",
    ("2027-01-08", "2027-01-10"): "Texas A&M basketball @ South Carolina (Sat 1/9)",
    ("2027-01-22", "2027-01-24"): "Tillie's Birthday! (Sat 1/23); Texas A&M basketball @ Ole Miss (Sat 1/23)",
    ("2027-02-12", "2027-02-14"): "Texas A&M basketball vs Georgia (Sat 2/13); Valentine's Day (Sun 2/14)",
    ("2027-02-26", "2027-02-28"): "Texas A&M basketball @ LSU (Sat 2/27)",
    ("2027-03-05", "2027-03-07"): "Texas A&M basketball vs Texas (Sat 3/6)",
    ("2027-03-12", "2027-03-14"): "Daylight Saving Time starts (Sun 3/14)",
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
