# Read-only live coin tracker V1

Optional third Telegram bot for monitoring existing positions or tokens on Solana and BNB Smart Chain. No wallet integration, signing, trading or real orders. Existing scanner and paper tracker retain their configuration.

## Enable on the existing Northflank service

Create a distinct bot using Telegram BotFather, open it and send /start. In runtime environment variables set:

- LIVE_TRACKER_ENABLED=true (default false)
- LIVE_TELEGRAM_BOT_TOKEN: new bot token (secret; never commit it)
- LIVE_TELEGRAM_CHAT_ID: your private numeric Telegram ID, defaults to existing TELEGRAM_CHAT_ID
- PAPER_DATABASE_URL: existing PostgreSQL connection; tracker uses separate tables and advisory lock

Only the configured private Telegram user can issue commands. No webhook should be configured for the new bot. Deploy/restart service after saving. Check logs for "Live coin tracker enabled" and "Live coin tracker database connected", then send /help.

## Commands

- /watch bsc ADDRESS (or solana ADDRESS)
- /track bsc ADDRESS ENTRY_USD INVESTED_USD STOP_USD TARGET_USD
- /list
- /status
- /stop bsc ADDRESS (removes watch only, never sells)

Use '-' for an optional stop or target. Track updates replace prior position parameters. Up to three watched tokens. Displayed P/L estimates assume entry spend divided by entry price, excluding fees and slippage.

## Data and alert limits

Market polling nominally every 15 seconds using DexScreener, pinned exact base-token pool (initial largest reported liquidity); receipt age is not exchange freshness. Security checks nominally every 5 minutes via RugCheck/GoPlus. Recent pool sample nominally every 90 seconds via GeckoTerminal; partial samples/attribution, not full-chain wallet activity or verified wallet profitability. API outages, rate limits and shared service resources can delay alerts. Signal thresholds: user stop/target observation; 8% fall between consecutive fresh receipts; 20% liquidity fall; sampled large sale (max $250 or 2% of reported liquidity) or reported creator selling. These are unvalidated observations, not forecasts, orders or exit quotes. No automatic execution. Check exact token, chain and pool. Pending notifications survive DB restarts, but repeated delivery is possible after interruption. Bounded backlog; oldest discarded when full.
