# Five-minute paper tracker (optional)

Settings: one simulated 5 USDC entry per distinct mint that passes the existing scanner filter and is sent to the main Telegram bot. This is automatic and does not need a wallet, private key, seed phrase, approval, or balance.

The tracker runs in a separate background thread in the continuous scanner service. It obtains **read-only** Jupiter V2 orders (GET only, no taker, no signing). It attempts the entry quote within 30 seconds of the scanner alert. It then samples a reverse quote at 1, 2, 3, 4 and 5 minutes after the simulated entry; quotes more than 30 seconds late are not used. The first-minute and five-minute results go to the existing developer Telegram bot if a quote is available. The final five-minute result is fixed, not selected retrospectively.

Model: 5 USDC input, conservative 1% output haircut per leg, plus 0.05 USDC assumed additional round-trip costs (not a measured network fee). Quoted token amounts incorporate the quoted route's price impact; this is not a real fill, and FOMO-specific fees, taxes, token-account rent, failed transactions and actual network fees may differ. A missing entry or exit quote is reported separately; it is not silently discarded or labeled a realized loss. The observed resolved-only win rate and the fraction of all completed entries with confirmed positive quote outcomes are both displayed. Neither is a forecast of the chance of profit for a future coin. Duplicate mints are tracked once for this model.

## Activation on Northflank

Your current scanner works without any paper tracker configuration. Add the following runtime variables only once the new version is deployed:

- `JUPITER_API_KEY`: free quote API key from the Jupiter Developer Portal. No wallet is needed for this usage.
- `PAPER_DATABASE_URL`: PostgreSQL connection URL from a private PostgreSQL addon in the existing Northflank project. Choose only a free-tier resource within the Sandbox plan; do not upgrade to a paid plan.
- `PAPER_TRACKER_ENABLED`: `true`

Keep the four existing Telegram variables, including the separate developer token. Do not publish credentials to the public GitHub repo. If a required paper variable is missing or the developer bot isn't separate, the paper tracker stays disabled; the scanner still operates normally.

After applying runtime variables, restart the Northflank service. Logs should show:
```
Paper tracker enabled: 5 USDC, 5-minute quote simulation.
Paper tracker persistent database connected.
```

The tracker saves entries, quote samples, final results and pending notifications in PostgreSQL. The scanner hands alerts to a local spool before database import; a container replacement during that short interval can lose unimported alerts. The spool has a hard limit and logs if it fills. A database or API outage can produce unavailable outcomes; the scanner remains active. No external service has been provisioned or tested by the automated offline tests.

For reliable comparisons, collect a substantial forward-test sample and review missing entry/exit counts before considering a score threshold. Do not treat a small sample as evidence of a 50% future win probability.
