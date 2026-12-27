# Smart Entry & Recovery V2 — paper-only monitoring and reporting

No real trades, wallet integration or changes to the guarded entry rules,
opportunity score, baseline five-minute plan or auto-shadow targets. The
current 30-second new-pool scan and early-stream/verification budgets stay
unchanged. FOMO and the separate Telegram bots are preserved.

* Newly admitted recovery cohorts use a nominal 10-second **exit** quote
  interval; entry rechecks remain at 30s and the original two-observation
  requirement remains. Prior persisted cohorts retain V1's 30-second policy.
  Set RECOVERY_FAST_MONITOR_ENABLED=false for new V1 cohorts. V2 reserves at
  most 30 quote requests per cohort instead of 20, still at most three newly
  admitted cohorts per UTC day and one concurrently. The shared 1.1s request
  spacing and strict/auto quote priority remain. Actual gaps may exceed 10s,
  particularly during primary tracking, API calls or delayed Telegram sends.
  Recovery records maximum measured time since the previous usable quote and
  net quote change between trigger and confirmation when known. A trigger
  does not guarantee a fill or cap losses.
* One watchlist message per token mint across retained local history (up to
  1,500 prior delivered token/pool keys); highest-ranked pool within a scan
  is chosen. New pools for an already alerted mint are still observed by
  launch discovery; repeated Telegram and enrichment alerts are suppressed.
  A lost/expired local state can still lead to repeat alerts. Existing
  paper DB mint keys continue to prevent duplicate simulated entries.
* Guard decisions retain market/trade failure phase, exception class only,
  elapsed time, and recent usable/flagged/unusable sample counts. No stale
  values are imputed or treated as fresh. These diagnostics are a first step:
  they do not fix third-party feed latency or guarantee full 60-second windows.
* Every day at/after 08:00 UAE (04:00 UTC), the paper worker queues a compact
  prior UTC-day report via the existing developer Telegram bot. The report
  shows strict results by alert day, matched auto strategies by entry day,
  and recovery by admission day and policy version. Missing outcomes and
  skipped/pending counts remain explicit. The report uses a persistent
  day marker and existing retryable outbox, requires no market API requests,
  and does not backfill older days if the worker is offline for multiple days.
  A crash after Telegram accepts a message but before the database commits
  can still cause a repeat delivery. Set PAPER_DAILY_REPORT_ENABLED=false
  to disable future report generation.

The higher quote cadence is an experiment, not proof of better results.
Provider-side data freshness, stream optimization and broader rejected-coin
reference sampling require a subsequent budget/latency review; existing
bounded rejected-coin reference sampling is unchanged. Do not operate this
as a real trading system.
