# Smart entry and recovery V1 (paper-only research)

The original guarded five-minute baseline and auto-paper target comparison
continue unchanged. This separate experiment studies whether temporarily
rejected watchlist tokens later develop better conditions. It does not sign
transactions or use a wallet. It is enabled by default **only inside the
existing enabled paper worker**; set RECOVERY_PAPER_ENABLED=false and restart
to opt out. Disabling pauses unfinished research; no real position exists.
No new credentials or paid plan are required. API usage increases modestly
and provider quota availability is not guaranteed.

## Eligibility and limits

- Only original guard rejections explicitly caused by insufficient attributable
  recent trades or recent sell volume exceeding buy volume can be admitted.
  Initial security must still pass, creator and top owners must be known,
  and no sampled creator sell or qualifying large/top-holder sell can be
  present. Other guard failures cannot be overridden.
- Maximum one active research cohort, three admitted cohorts per UTC day,
  four market/trade rechecks per cohort, 20 reserved quote requests per
  cohort (including references and exits). The existing persistent database,
  worker lock and quote rate limiter are shared.
- Rechecks target 30 seconds, for up to 120 seconds after rejection. Primary
  paper positions take priority; network waits may still delay new primary
  work. Missing or late quotes are not substituted. Limits are experimental.

## Delayed simulated entry

Each recheck uses the exact original pool, the original discovery price and
liquidity anchors (not rebased), recent attributable trade samples, and
the existing guard. Require two favorable observations 20–60 seconds apart,
the second at least 1% higher in price, at least $50 in recent sampled buys,
and buy dollars at least 1.2 times sell dollars. Fresh RugCheck security
and creator/top-holder identification must pass before entry; reassess
the sample with fresh owner addresses. A known major sell or severe
liquidity/price deterioration stops recovery. Fresh security cautions or
missing security fields stop the cohort. Unknown market/trade inputs do
not qualify. Require two fresh Jupiter quotes within the original window
and the original 8% maximum immediate modeled round-trip loss.

The delayed entry uses 5 USDC, +15% net target (5.75 USDC returned), -10%
net stop trigger, and a 3-minute holding plan. Checks target 30 seconds,
not the original shadow's 10 seconds. The same exit-state logic and fresh
exit confirmation are used. The 20-second rapid-drop trigger will generally
not be observable at this slower cadence. Risk triggers cannot cap a loss.
The 1% conservative haircut per leg, quoted route fees and estimated
0.05 USDC additional cost are the same as the original model; actual network
fees, execution and slippage may differ. No real fills are assumed.

## Matched-cohort research outcomes

A separate reference 5 USDC buy quote is sampled within 30 seconds of
rejection, then independent exit quotes at 1/3/5 minutes from that reference
quote, each with a 30-second grace window. The reference is intentionally
hypothetical, not a trade or entry approval. It may be unavailable even
when recovery qualifies. Jupiter routes can differ from the observed pool.
The original strict decision remains blocked with zero simulated P/L.
Recovery reports its own later simulated entry/outcome or no entry.
The separate SQL table recovery_paper_v1 stores admitted/skipped cohorts,
timing, raw modeled quote amounts/observations, reasons and outcomes.
The result alert gives same-cohort comparison and UTC admission-day sums
for known results, with separately counted unknowns. Quote caps and primary
work can cause missed exit windows, which remain unknown. Skipped cohorts
are not included in these comparisons. This is a small capacity-limited
sample, not a representative backtest or a strategy selection mechanism.
Positive quote results do not establish a profitable or safe live strategy.

Momentum diagnostics now display the available observed span and age of the
last usable price, or explicitly describe missing price observations.
The existing 15/30/60-second windows remain unknown when unsupported.
