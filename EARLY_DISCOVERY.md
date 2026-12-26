# Early discovery / momentum pilot (V3)

**Simulation research only. Off by default.** The existing 30-second scanner,
RugCheck, anti-dump entry gate, Jupiter quote model, database trade records,
Telegram bots and four-target automated paper experiment are unchanged.
There is no wallet, signing or execution code in this pilot.

## How it works

- A separate best-effort worker subscribes to confirmed transactions mentioning the Pump.fun mint-authority PDA
  using the existing Helius API key and standard Solana logsSubscribe. The
  provider's standard WebSocket subscription is available on all plans
  (stream data and RPC calls consume credits). Source: https://www.helius.dev/docs/rpc/websocket
- Only potential Create/CreateV2 log events are selected for verified RPC
  getTransaction. The confirmed successful instruction must match Pump's
  program ID and documented instruction discriminator; the first account
  identifies the mint. Source: https://github.com/pump-fun/pump-public-docs/blob/main/idl/pump.json
- This is a sample of one launchpad, not all Solana tokens. Confirmed
  transaction requests can lag, fail, or be missed. There is no historical
  backfill or guaranteed real-time delivery. The worker does not emit raw
  launch notifications: only watchlist-qualified coins get their normal
  alert, with a matched launch age/lead when available.
- SQLite records first observed pool sightings (including pools that fail
  the scanner filter), first confirmed launch notification receipt, and
  actual verification completion. It logs the signed difference between
  first pool sighting and both launch timestamps. Negative lead means
  the scanner was earlier. Chain block time, pool creation timestamp,
  receipt, verification and alert age are different measures. A missing
  match is unknown, not proof that a token was not newly launched.
- Momentum uses the already-fetched 300-row pool trade sample, no additional
  GeckoTerminal calls. Approximate 15/30/60-second price changes, 60s
  drawdown/extension from sampled extremes, and sampled dollar flow appear in
  the developer follow-up. Prices use the token's own USD side, deduplicate
  records, exclude anomalous/future observations, and group tied timestamps
  by median. A baseline must be within 10 seconds before the requested
  boundary and the latest point within 10 seconds of sampling; insufficient
  coverage is UNKNOWN, not zero. Flow and extrema are sampled, not full market
  activity. This is not an executable price and is delivered after the usual
  watchlist alert, not a pre-entry decision.
- Experimental flags: approximate +30% over 30s or +60% over 60s (rapid rise);
  -10% from the observed 60s peak (reversal). These are heuristics, not verified
  pump-and-dump diagnoses or trade signals. Existing scores and entry/exit
  rules are not changed.

## Limited resource budget

Opt in only after deployment with runtime `EARLY_DISCOVERY_ENABLED=true`.
The runner uses the existing `HELIUS_API_KEY` variable. No additional API key
or paid plan is requested. Existing API usage and service memory must be
monitored. The worker uses one WebSocket, two-second minimum between additional
RPC lookups, max 300 lookup reservations/day and approximately 100 MB/day
of locally observed WebSocket messages, UTC. It conservatively pre-reserves
chunks and closes/backs off at budget exhaustion; the actual provider meter
may differ (buffered messages, connection overhead, etc.). The cap is local
to this worker and does not cover existing API calls or multiple replicas.
The pilot can miss many launches and pause between sampling periods; never
infer coverage from absence of matches. 48-hour observation retention,
12,000 pool-row trim, limited daily budget history. The SQLite file is local
to the work directory, so on an ephemeral container restart observations
and budget history may reset. Do not assume this guarantees free-plan limits.

Use pilot logs to inspect matched signed lead times and verify the
distribution/coverage before adding direct launch alerts. No lower entry
thresholds, automatic actions or additional real-time polling were enabled.
Disable by setting EARLY_DISCOVERY_ENABLED=false and restarting. This
does not stop the existing scanner or paper tracker.

Tests: python -m unittest discover -v. Unit tests use synthetic fixtures;
live Helius/market behavior, resource usage and lead time remain unverified.

## Reliability update

The RPC requests now advertise transaction version 1 and retain parsed
instruction validation. Unsupported/malformed responses are not counted
as verified launches; live version-1 parsing still depends on the RPC.
An individual transaction lookup failure is logged by sanitized class/code
and skipped without reconnecting. Rate-limit codes pause new lookup requests
for 60 seconds while the stream continues to consume its existing daily
byte allowance. Access denial stops the discovery worker. Actual stream
failures reconnect with bounded exponential backoff (from 5 to 120 seconds;
at least 60 seconds for rate limits). No guarantee of gapless replay.
The original market scanner backs off on failed runs from 60 to at most 300
seconds and restores its usual cadence after success.

The main Telegram bot sends a compact health report every 30 minutes,
including successful/failed scans, last success, launch worker state,
verified launch count, lookup/stream errors and paper-worker liveness.
Counters reset at service restart; worker liveness does not certify DB or
quote availability. Telegram delivery itself can fail. Set
`HEALTH_TELEGRAM_ENABLED=false` to opt out. No new credentials and no extra
market-data API request are required. The discovery pilot's existing byte
and lookup limits, paper-trade model, and entry/exit rules are unchanged.

## Creation-only account filter and paced budgets (V2, historical; see V3 below)

- The official Pump IDL lists the fixed mint-authority PDA in both
  `create` and `create_v2`, not the ordinary buy/sell instruction accounts.
  The PDA derives from seed `mint-authority` under the Pump program, bump 255:
  `TSLvdd1pWpHVjahSpsvCXUbgwsL3JAcvokwaKt1eokM`.
  Use this account for the standard `logsSubscribe` mentions filter instead
  of the whole program. The full parsed transaction still must verify the
  actual Pump creation discriminator. This is a narrower candidate feed,
  not a guarantee that all launch types are captured or every event is a create.
  https://github.com/pump-fun/pump-public-docs/blob/main/idl/pump.json
  https://solana.com/docs/rpc/websocket/logssubscribe
- Both existing UTC-day limits are unchanged (100,000,000 reserved stream
  bytes and 300 lookup attempts). Release 1/48 of each daily budget every
  UTC half hour, accumulating unused allowance within the day. At most
  approximately 2.08 MB and 6–7 additional lookup reservations are released
  per slot. Prior consumption counts against the released allowance.
  Close the socket before waiting; resume at the first eligible slot, or
  recheck at UTC midnight (04:00 UAE) if no slot remains. Preserve unused
  reserved stream credit in memory across pauses; a process restart is
  conservative if the same SQLite file persists. A fully exhausted existing
  day is not reset by this code. No budget increase or additional key.
- Reserve message headroom atomically before receiving; reduce WebSocket
  queue from 16 to 4. The byte estimate is local, not a provider meter.
  Helius may charge for bytes buffered or never read and for connection
  overhead; reconnects also cost credits. Verify actual dashboard usage.
  https://www.helius.dev/docs/rpc/websocket
- Health reports show locally reserved bytes and lookups versus daily
  caps, current released allowance, and next eligible check time when paced.
  Reservations are deliberately conservative, not exact provider usage.
  If the database is inaccessible the report says unavailable.
- This is still limited sampling, not continuous launch coverage; it may
  spend the allowance quickly in a slot and miss launches while paused.
  Existing local SQLite persistence limitation remains; an ephemeral
  container may lose history and reset local reservations.
  No market scanner/paper-trading decision rules or trading credentials change.

## Separate preliminary observation and verification (V3)

The V2 health report showed 168/300 lookup reservations while only 4.10 MB
had been reserved for that deployment. V3 separates the WebSocket worker
from a small verification worker. Lookup exhaustion no longer closes the
stream. The stream byte pacing/cap remains unchanged, and old usage
counts if the local SQLite file persists.

- The narrow mint-authority subscription stays. Decode only the documented
  `CreateEvent` discriminator and bounded Borsh prefix from Program data
  emitted inside a successfully completed Pump create frame (track invocation
  nesting and successful notification status). Source:
  https://github.com/pump-fun/pump-public-docs/blob/main/idl/pump.json
  Do not read or follow metadata/URI. Log events can be missing, truncated,
  CPI-only or malformed; the signature-only fallback is eligible for sparse
  background verification, not a claimed mint match. Live decoding needs
  production validation. Neither type of observation is a safety clearance.
- Preliminary candidates and comparisons are labeled **UNVERIFIED**;
  a preliminary receipt lead is not a verified lead. Store first receipt,
  bounded candidate history (2 hours/12,000 rows, trim every minute of live
  streaming), watchlist priorities and attempted signatures locally. No
  preliminary candidate on its own generates a Telegram trade alert.
- The existing scanner only queues verification priority after passing its
  existing market/security watchlist filters. It does not wait for verification
  or change entry criteria. The independent worker prioritizes recent
  watchlist candidates by existing heuristic score, otherwise samples a fresh
  decoded candidate (or signature-only fallback) at most once per 15 minutes.
  Priorities expire in 10 minutes; background candidates must be <=120s old.
  Verification requires the existing parsed Pump create instruction checks.
  A decoded mint that disagrees with a successfully verified transaction
  is marked rejected for that signature.
- Persist a minimum 288-second interval between all lookup attempts, including
  failed attempts and process restarts on the same SQLite file. Keep the same
  300/day cap and cumulative 30-minute release schedule, reserve and select
  atomically. The background interval is 900 seconds. This deliberately
  trades verification coverage and speed for longevity; candidates may expire
  before a verification slot. This is not a guaranteed earlier buy.
- Health reports separate preliminary mint-event rows, signature-only
  notifications, last event, verified launches and independent verifier/stream
  state. Counts reset on restart. No claim about globally unique launches.
- Existing local SQLite persistence limitations still apply: if an ephemeral
  deployment loses the database, local counters/spacing reset. Provider
  metering and the rest of the application's API usage are not covered by this
  cap. Monitor actual Helius usage. No new credentials or spending increase.
  No changes to price, security, paper entry, exit, fee or wallet rules.
