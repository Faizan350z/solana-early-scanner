# Early discovery / momentum pilot (V1)

**Simulation research only. Off by default.** The existing 30-second scanner,
RugCheck, anti-dump entry gate, Jupiter quote model, database trade records,
Telegram bots and four-target automated paper experiment are unchanged.
There is no wallet, signing or execution code in this pilot.

## How it works

- A separate best-effort worker subscribes to confirmed Pump.fun program logs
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
The pilot can miss many launches and can pause early in the day; never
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
