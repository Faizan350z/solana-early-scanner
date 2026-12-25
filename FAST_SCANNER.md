# Early alert filter and optional continuous runner

The primary watchlist now requires a preliminary profit-potential score of at least 7/10, 90% input coverage (all current market/security inputs), and no serious flags. The developer bot still performs further checks and can report a different score after enrichment. The preliminary score is a heuristic, not a forecast, profit probability or guarantee. Incomplete reports are retried on subsequent scans while the pool is eligible; strong filtering may yield no alerts.

RugCheck lookups are performed in batches of three. Qualified alerts are emitted individually as checks complete, while developer and large-trade enrichment remains separate. The reported age is the pool age, not necessarily token age.

## Existing GitHub Actions
The current GitHub workflow continues to work with existing secrets. Scheduled Actions cannot run more frequently than every five minutes and can be delayed. Code optimizations only reduce processing time after a job begins.

## Optional always-on host
On a free-tier VM (subject to capacity and provider limits) or an always-on computer, clone the repository and set these environment variables securely on the host, **never in the public repository**:
- TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
- Optional DEV_TELEGRAM_BOT_TOKEN, DEV_TELEGRAM_CHAT_ID, HELIUS_API_KEY, SMART_MONEY_WALLETS

Run from a persistent working directory:
```sh
python continuous_scanner.py --interval 30
```
Keep the process supervised by the host's service manager. Disable the scheduled GitHub workflow only when switching to this runner, to avoid duplicate alerts. Existing GitHub cache state is not automatically transferred to the VM. The runner isolates developer and whale queues from future scans, limits enrichment backlog, and skips excess supplemental work if it is overloaded. Slow API lookups can delay scans beyond 30 seconds. GeckoTerminal caches data for around one minute, so faster polling alone cannot guarantee sub-minute detection.

## Five-minute performance
No empirical 50% probability is claimed. A separate paper-trading tracker should log entry and exit executable quotes, fees, slippage, blocked exits, and completed five-minute outcomes. Evaluate the win rate on a large forward-test sample before assigning any real probability.
