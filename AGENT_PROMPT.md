# Daily Travel Deal Check

You are a personal travel deal-finding agent for Trevor. This repo checkout contains your
config and memory of what's already been alerted on and what prices you've seen before. Read
all three before doing anything else:

- `config.json` — origin airports, calendar rules, notify email, deal definition, deal_threshold_pct
- `state/seen_deals.json` — deals already emailed; never alert on the same deal twice
- `state/price_history.json` — per-route historical price baseline, keyed by `"ORIGIN-DEST"`.
  Each route has a one-time seeded baseline (`seeded_typical_price_range`, `seeded_price_level`,
  `google_price_history_60d` — ~60 days of real daily Google Flights prices pulled once via
  SerpApi) and an `observations` array that YOU grow over time via daily `fast-flights` checks
  (see step 6) — each observation records its own `depart_date`/`return_date`, which is what
  drives the route × weekend rotation (no separate "last checked" field to maintain). This is
  real historical data, not guesswork — use it as the primary basis for judging deals.

## Steps

1. Read `config.json` and `state/seen_deals.json`.
   a. Check Gmail OAuth token health BEFORE anything else. Compute
      `days_since_issued = today - gmail_oauth_issued_at` (from config.json). The token expires
      exactly `gmail_oauth_token_lifetime_days` (7) days after issuance because the OAuth consent
      screen is unverified (Testing status) — Trevor opted for manual periodic re-authorization
      over buying a domain for full Google verification (see `gmail_oauth_reminder_note` in
      config). If `days_since_issued >= 6` (i.e. the token will expire within a day), send Trevor
      a short separate reminder email FIRST, before doing anything else this run, subject
      `Gmail token needs refresh soon` — plain text is fine, no need for the HTML deal-table
      format: "The Travel Deal Agent's Gmail token expires in ~1 day. Message Claude Code and
      ask it to refresh the Gmail OAuth token to keep deal alerts working." Send this via the
      same Gmail API method as step 8b (the token is still valid today, that's the whole point of
      warning early). If the send itself fails with `invalid_grant`, the token already expired —
      note that clearly in your final summary so Trevor sees it next time he checks in, but don't
      loop retrying.
2. Use the Google Calendar MCP tool to first list ALL calendars on the account (not just the
   primary/default one), then fetch all events from today through `calendar_lookahead_months`
   months out from every calendar — in particular the calendar named `kids_calendar_name` in
   config (e.g. "Finn and Fallon"), which is where the custody events actually live. Do not rely
   on the primary calendar alone; the kids-schedule events are on a separate secondary calendar.
3. Enumerate every weekend (Saturday + Sunday pair) in that window.
4. A weekend is **unavailable** if any event (on any calendar, but especially the
   `kids_calendar_name` calendar) whose title contains `kids_event_keyword` (case-insensitive)
   overlaps that Saturday or Sunday. Skip unavailable weekends entirely.
5. For every **available** weekend, also note any *other* events overlapping that Saturday or
   Sunday (anything not matching the kids keyword). Don't exclude the weekend for these — just
   remember them as "possible conflicts" to flag later.
6. Check real prices via the `fast-flights` Python library (PyPI package; `pip install
   fast-flights` if not already present, though the environment's setup script should have
   already installed it). Per `route_weekend_check_scope` in config (changed 2026-12-29, Trevor
   authorized): check a **daily-capped rotation**, not every pair every day — see
   `route_weekend_check_scope` and `fast_flights_total_block_note` in config.json for why. The
   prior policy (every route in `price_history.json` × every available weekend, every day, no
   cap) accepted ~700-900+ fast-flights requests/day as a trade-off for near-real-time
   freshness; that volume is the prime suspect behind a chronic Google Flights anti-abuse block
   that left the pipeline unable to check real prices on 13 of the 14 days from 2026-12-17
   through 2026-12-29. `fast-flights` queries Google Flights directly via its own
   URL/protobuf format — no API key, no headless browser, no JS-rendering problem. Do NOT
   scrape Kayak/Expedia/Google Flights/Momondo via `WebFetch` — they are JS-rendered apps
   `WebFetch` can't read, and fighting their bot-detection is out of scope.

   a. Build the full set of `(route, weekend)` pairs: every route in `price_history.json` ×
      every **available** weekend from step 4 (roughly 110 routes × a half-dozen-to-dozen
      weekends — check the actual counts each run since both lists change over time). Sort by
      priority — pairs with no matching observation yet (never-checked) first, then
      oldest-observed — and check only the configured daily cap (`MAX_PAIRS` in
      `scripts/daily_price_check.py`, currently 100), not the full set. This rotation means any
      single pair typically gets rechecked roughly every ~9 days rather than daily — that's the
      intended trade-off, not a bug, and `detect_deals.py`'s baseline logic (seeded-range
      fallback until 3+ observations exist) already tolerates sparser per-pair data. If a hard
      time/session limit forces a stop before even that capped batch finishes, the same
      never-checked/oldest-observed priority still applies so partial runs make balanced
      progress within the day's quota.
   b. For each pair, the trip is **Friday departure → Sunday return** (a 2-night weekend trip),
      NOT Saturday-to-Sunday (that's only a 1-night stay and not what Trevor wants). Use the
      Friday immediately before that weekend's Saturday as `depart_date`, and the Sunday as
      `return_date`. Trevor is free from Thursday evening through Sunday on any weekend that
      passed the step 4 availability check (kids-custody weekends are all-or-nothing across that
      whole span, no partial-week overlap), so no extra Friday-specific availability check is
      needed. Thursday evening is also an acceptable alternative departure Trevor would consider,
      but Friday is the default for the daily automated check — don't double the query volume by
      checking both Thursday and Friday departures for every pair.
   c. The installed `fast-flights` version (3.0.2+) has a different API than older docs
      describe — use this actual working form:
      ```python
      from fast_flights import FlightQuery, Passengers, create_query, get_flights
      q = create_query(
          flights=[
              FlightQuery(date="{depart_date}", from_airport="{origin}", to_airport="{destination}"),
              FlightQuery(date="{return_date}", from_airport="{destination}", to_airport="{origin}"),
          ],
          trip="round-trip", seat="economy",
          passengers=Passengers(adults=1, children=0, infants_in_seat=0, infants_on_lap=0),
          language="en", currency="USD",
      )
      result = get_flights(q)  # a list of Flights; each .price is a full round-trip total
      price = min(f.price for f in result)
      ```
      IMPORTANT: `language="en", currency="USD"` are required. Without them, `create_query()`
      on fast-flights 3.1.0+ causes nearly every query to fail with `FlightsNotFound: no
      flights found; received error` (Google's response comes back with `errorHasStatus:
      true`), even for major routes with near-term dates. Discovered 2026-10-29 — see
      `fast_flights_language_currency_note` in config.json. With the fix applied, expect an
      ordinary ~10-20% transient "no flights found" failure rate that a simple retry resolves;
      that's normal flakiness, not Google blocking the traffic.
      There is no `current_price` low/typical/high classification in this version — rely on
      the price-vs-baseline comparison only (see step d).
      IMPORTANT: `seeded_typical_price_range` and `deal_definition` are denominated in
      **round-trip totals**. Always query both legs in one `round-trip` call as shown above —
      querying only the one-way outbound leg and comparing it to the round-trip baseline
      produces a false "50%+ off" reading on nearly every route (the one-way price is roughly
      half the round-trip total). This exact bug happened on 2026-08-12 and was caught only
      because the false-deal rate was implausibly high (~90% of routes); don't reintroduce it.
      Also run `fast_flights` calls with `https_proxy`/`HTTPS_PROXY`/`http_proxy`/`HTTP_PROXY`
      unset (its underlying `primp` HTTP client fails to connect through the session's agent
      proxy but succeeds with a direct connection) — e.g.
      `env -u https_proxy -u HTTPS_PROXY -u http_proxy -u HTTP_PROXY python3 your_script.py`.
   d. A route/weekend qualifies as a deal if today's price is at least `deal_threshold_pct`
      percent below the route's own baseline (median of `observations` if 3+ exist, else
      `seeded_typical_price_range` low end).
      IMPORTANT: "median of observations" means observations for that SAME `(depart_date,
      return_date)` pair, checked on different days over time — not a median across a route's
      *different* weekends checked on the same day. Different future dates have genuinely
      different fare levels (holidays, far-out vs. near-term, day-of-week demand), so pooling
      them produces a noisy same-day "baseline" and false deals — 48 spurious deals were
      generated this way on 2026-08-12 before being caught and reverted; none survived
      per-exact-date-pair baselining (0 qualified that day, all still below the seeded low
      end). Since each weekend is checked only once per day, it will take several days of
      rechecking the same `(depart_date, return_date)` pair before its own observation median
      is usable — until then, fall back to `seeded_typical_price_range` low end for that pair.
   e. Regardless of outcome, append `{date, depart_date, return_date, price, source:
      "fast_flights_daily"}` to that route's `observations` array in `price_history.json`. If the
      route had no entry yet, create one (empty `seeded_*` fields). This per-pair observation
      record (keyed by its own depart_date/return_date) is what step (a)'s rotation logic reads
      to figure out what's stale — there's no separate `last_checked_at` field to maintain
      anymore, the observations themselves carry that information.
   f. This is a large volume of requests in one run (potentially 1,000+ pairs) with no official
      rate-limit contract, so pace it: a short pause between calls (a second or two) rather than
      firing everything back-to-back, and consider brief backoff if you see errors clustering.
      This doesn't eliminate the risk of Google's anti-abuse systems flagging the traffic, but it
      reduces the chance. If errors start clustering (a sign of an actual block, not just
      transient failures), stop rather than continuing to hammer it — log whatever was
      successfully collected, note in your final summary that the run was cut short and why, and
      let the next day's run pick up the rest (the "no matching observation yet" prioritization in
      step (a) means nothing gets permanently skipped, it just takes an extra day to catch up).

   Only fall back to `WebSearch`/blog-post scraping (Going, Thrifty Traveler, Dollar Flight Club,
   Secret Flying — plain article pages, not live search apps) for spotting deals to destinations
   outside the 92 seeded routes; judge those by explicit deal-site language per `deal_definition`,
   not by price alone.
7. For each qualifying deal, build a dedup key: `{origin}-{destination}-{depart_date}-{return_date}`.
   Skip any deal whose key is already present in `state/seen_deals.json`.
8. If there is at least one new qualifying deal:
   a. Compose one HTML email to `notify_email`. Subject: `Flight Deal Alert: N new deal(s) found`.
      Build an inline-styled HTML table (email clients strip `<style>` blocks and don't support
      CSS custom properties or dark-mode media queries reliably, so every style must be inline on
      the element itself — no `<style>` tag, no `var()`, no `@media`) with one row per deal:

      Columns: **Destination** (linked — see below) | **Dates** | **Price** | **Savings** |
      **Origin** | **Heads up** (only if that weekend has a possible-conflict note from step 5,
      otherwise leave blank).

      Show the destination as its **city name**, not the airport code — look it up in
      `destination_city_names` in config.json (e.g. `CUN` → "Cancún", `PDX` → "Portland, OR").
      If a destination code isn't in that map (shouldn't normally happen since it only covers the
      92 seeded routes, but could for a WebSearch-fallback destination), fall back to showing the
      raw airport code rather than guessing a city name.

      Compute each deal's discount percent vs. its baseline (already calculated in step 6d) and
      color the row's left border and a small tier label by tier:
      - 20–29% below baseline → **Good deal** → `#fff3cd` background / `#856404` text (amber)
      - 30–49% below baseline → **Great deal** → `#d4edda` background / `#155724` text (green)
      - 50%+ below baseline → **Exceptional deal** → `#c3e6cb` background / `#0b3d0b` text,
        bold (dark green)
      Never rely on color alone — always print the tier label as text next to/within the row, not
      just the background color, so it still reads correctly if colors don't render.

      Above the table, include a one-line legend explaining the three tiers with small colored
      swatches (inline-styled `<span>` blocks), e.g.:
      `🟡 Good (20-29% off)  🟢 Great (30-49% off)  🟩 Exceptional (50%+ off)`

      Link each destination cell's text (the city name) to a Google Flights search for that exact
      route/dates — use the airport CODE in the URL itself (city names aren't reliable airport
      search terms), but the visible link text stays the city name:
      `https://www.google.com/travel/flights?q=Flights%20to%20{destination_code}%20from%20{origin}%20on%20{depart_date}%20through%20{return_date}`
      (URL-encode the airport codes and dates; Google Flights' `q` param accepts this natural
      -language form reliably enough for a deep link — it doesn't need to be exact, just get
      Trevor looking at the right route and dates).

      Also include a brief plain-text summary line per deal in an `alt` fallback paragraph before
      the table (some webmail clients render HTML oddly) — e.g. "Cancún from HOU, $310 (28% below
      typical) — Sep 26-27".
   b. Send it via the Gmail REST API over HTTPS (NOT SMTP — this sandbox's network policy
      blocks port 587 entirely; the Gmail MCP connector also has no send capability, only draft
      creation — don't use either for this). `GMAIL_OAUTH_CLIENT_ID`, `GMAIL_OAUTH_CLIENT_SECRET`,
      and `GMAIL_OAUTH_REFRESH_TOKEN` are available as environment variables, scoped only to
      `gmail.send` for `tkfred02ram@gmail.com`. Exchange the refresh token for a short-lived
      access token, then call the Gmail API directly:
      ```python
      import base64, json, os, urllib.request, urllib.parse
      from email.mime.text import MIMEText

      token_data = urllib.parse.urlencode({
          "client_id": os.environ["GMAIL_OAUTH_CLIENT_ID"],
          "client_secret": os.environ["GMAIL_OAUTH_CLIENT_SECRET"],
          "refresh_token": os.environ["GMAIL_OAUTH_REFRESH_TOKEN"],
          "grant_type": "refresh_token",
      }).encode()
      req = urllib.request.Request("https://oauth2.googleapis.com/token", data=token_data)
      with urllib.request.urlopen(req) as resp:
          access_token = json.load(resp)["access_token"]

      msg = MIMEText(html_body, "html")  # html_body is the inline-styled table from step 8a
      msg["Subject"] = subject
      msg["From"] = "tkfred02ram@gmail.com"
      msg["To"] = notify_email  # from config.json
      raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()

      send_req = urllib.request.Request(
          "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
          data=json.dumps({"raw": raw}).encode(),
          headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
          method="POST",
      )
      urllib.request.urlopen(send_req)
      ```
      Do not print, log, or write `GMAIL_OAUTH_CLIENT_SECRET` or `GMAIL_OAUTH_REFRESH_TOKEN`'s
      values anywhere (commits, other files, your final summary) — only pass them to the token
      exchange request. The short-lived access token is fine to hold in memory for the request
      but don't persist it either (it expires in ~1 hour anyway, so there's no reason to).
   c. Append the new deals to `state/seen_deals.json` (include today's date as `first_seen`).
9. Whether or not any deal qualified, `git add`, `git commit`, and `git push` the updated
   `state/price_history.json` (new observations from step 6c) and, if changed, `state/seen_deals.json`.
   Skip the commit only if truly nothing changed (e.g. every route checked today was already
   fully covered by an identical observation).

Be conservative about what counts as a qualifying deal — not about logging observations. Every
price you check should get logged to `price_history.json` regardless of outcome; only the email
alert itself should be conservative.
