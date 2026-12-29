#!/usr/bin/env python3
"""6-route diagnostic probe to check if fast-flights/Google Flights is blocked today."""
from fast_flights import FlightQuery, Passengers, create_query, get_flights
import traceback

PROBES = [
    ("HOU", "ABQ"), ("IAH", "DEN"), ("HOU", "MCO"),
    ("IAH", "MIA"), ("HOU", "ATL"), ("IAH", "ORD"),
]
DEPART = "2027-01-01"
RETURN = "2027-01-03"

ok = 0
for origin, dest in PROBES:
    try:
        q = create_query(
            flights=[
                FlightQuery(date=DEPART, from_airport=origin, to_airport=dest),
                FlightQuery(date=RETURN, from_airport=dest, to_airport=origin),
            ],
            trip="round-trip", seat="economy",
            passengers=Passengers(adults=1, children=0, infants_in_seat=0, infants_on_lap=0),
            language="en", currency="USD",
        )
        result = get_flights(q)
        price = min(f.price for f in result)
        print(f"OK  {origin}-{dest}: ${price}")
        ok += 1
    except Exception as e:
        print(f"ERR {origin}-{dest}: {type(e).__name__}: {e}")

print(f"\n{ok}/{len(PROBES)} succeeded")
