# Automated paper-trading shadow strategy (V1)

This is **simulation only**. The scanner, original guarded 5-minute paper tracker,
FOMO links, Telegram bots, and historical PostgreSQL records are preserved.
No wallet, signer, private key, trade submission endpoint or real transactions
are present. The optional shadow starts only after a new baseline entry passes
the existing guard and its two Jupiter order *quotes*.

## Activation, after code review and deployment

- Default: off. Do not enable until the ongoing guard experiment is verified.
- Enable the existing Northflank service's runtime variable
  `AUTO_PAPER_ENABLED=true` with the existing paper tracker enabled.
- No extra secrets or service are required. A new separate
  `auto_shadow_v1` table/index is created on opt-in. Admission and the baseline
  entry save share a database transaction; replays do not double-open positions.
- Setting the variable to false stops **only new shadow activity** after restart;
  active shadow positions will not be monitored until enabled again. Expired
  windows are marked unverified on resumption. This is not a live-market kill switch.

## Experimental policy (not backtested)

| Rule | Default |
|---|---:|
| Simulated entry | 5 USDC |
| Planned holding period | 3 minutes |
| Quote check target | 10 seconds |
| Net loss trigger | -10% |
| Net profit trigger | +40% (7 USDC net returned) |
| Trailing trigger | 10% off highest exit quote, after +15% net |
| Emergency rapid drop | 12% quote drop within 20 seconds |
| Consecutive missing quotes | 2 -> exit intent |
| Exit recheck window | 30 seconds after trigger |
| Concurrent shadow positions | 1 |
| Gross daily modeled loss budget | 10 USDC (UTC date) |
| Daily admitted trades | 20 |

Net returns include the modeled 0.025 USDC extra buy cost and 0.025 USDC
extra sell cost (0.05 USDC total), and the baseline quote haircuts. Jupiter's
route fees are already included in its quote, so are not deducted a second time.
The reported fee basis points and available lamport fee estimates are retained
as quote metadata, not converted into actual wallet costs. The no-wallet model
cannot verify the user's fee payer, actual network/priority/rent costs or failed
transactions. The extra costs are assumptions, not an exact fee forecast.
The net proceeds target is 7 USDC on a 5 USDC swap input (2 USDC net profit).
A conservative exit quote of at least 7.05 USDC therefore triggers take-profit.
A subsequent quote can fall below the target; that result is recorded as
target not reached and the exit still proceeds in the simulation. Timer and
risk exits override the target, so it is not a guaranteed minimum payout. A risk limit counts negative closed results, charges
unverified exits at full modeled exposure *for budget purposes only*, and
reserves 5.05 USDC per open or newly admitted position. Positive results cannot
offset realized gross losses in this budget. It intentionally blocks a new entry
if the possible modeled loss would exceed the budget; this is not a guarantee
of actual risk or future results. A single position is the free-first default.

The shadow does **not** close at the trigger quote: it requests another quote
at least a second after an exit intent. The second quote may be worse.
When there is no timely second quote, PnL remains unknown; no synthetic fill,
stop-loss guarantee, or zero-dollar valuation is inserted. A missed monitoring
window also yields an unverified exit. Timing is best-effort, not a latency
guarantee. Both strategies share the single existing quote client/rate limiter.
Due original paper exits are checked first, then one shadow observation, then
one new candidate; network delays and other tasks can delay 10-second sampling.
Telegram messages use the existing persistent outbox; delivery can lag.

## Comparison

`auto_shadow_v1` stores each shadow admission/skip and outcome, observations,
trigger, due time, and estimated PnL. It can be joined by mint to
`paper_v1_positions` to compare the same admitted entries against the unchanged
5-minute baseline, keeping unresolved exits and skipped entries visible.
Only compare matched entries, and don't treat positive quote outcomes as fills.

Run all offline tests: `python -m unittest discover -v`.
