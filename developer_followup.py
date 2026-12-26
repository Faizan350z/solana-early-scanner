"""Best-effort creator history after all primary alerts have been sent."""
from dev_tracker import get_creator_history
from scanner import DEVELOPER_QUEUE, MAX_DEVELOPER_WALLETS, fomo_link, fmt_usd, send_telegram as telegram_transport
import json
import os
import re
import sys
from profit_potential import score_potential, risk_explanations
import momentum

SAMPLE_LIMIT = 5
RPC_TIMEOUT = 3


def clean_label(value, fallback, limit):
    return " ".join(str(value or fallback).split())[:limit]


def format_followup_verbose(mint, creator, history, *, name=None, symbol=None, pool_age_seconds=None, market=None, metrics=None, security=None, trades=None, history_status=None):
    lines = ["👤 DEVELOPER HISTORY — NEWLY DETECTED POOL",
             f"Token: {clean_label(name, 'Unknown', 80)} ({clean_label(symbol, '?', 20)})",
             f"CA: {mint}", f"🚀 OPEN IN FOMO: {fomo_link(mint)}"]
    if isinstance(pool_age_seconds, int) and pool_age_seconds >= 0:
        lines.append(f"Pool age at discovery: {pool_age_seconds}s (not necessarily token age)")
    rating = score_potential(metrics, security, trades)
    score = rating["score"]
    score_text = f"{score:.1f}/10" if score is not None else "UNRATED"
    if rating["coverage"] < 70:
        score_text += " — limited evidence"
    lines.extend(["📊 OPPORTUNITY SCORE",
                  f"⭐ Score: {score_text}",
                  f"Input coverage: {rating['coverage']}% (not confidence or win probability)",
                  "Unbacktested heuristic — not a forecast of profit, return or safety."])
    lines.append("⚠️ RISK FACTORS — WHAT THEY MEAN")
    if rating["flags"]:
        lines.append("🔴 Serious reported risk: opportunity score capped at 3/10.")
    notes = risk_explanations(metrics, security, trades, market)
    if notes:
        lines.extend(notes)
    else:
        lines.append("No specific risk was identified by these checks; this does not establish safety.")
    if rating["missing"]:
        lines.append("⚪ Unknown: " + ", ".join(rating["missing"]) +
                     ". These checks were not verified and earned no score credit.")
    lines.append(f"Full security report: https://rugcheck.xyz/tokens/{mint}")
    if os.environ.get("EARLY_DISCOVERY_ENABLED", "").lower() == "true":
        lines.append(momentum.format_summary((trades or {}).get("momentum")))
    if trades and trades.get("rows_checked"):
        lines.extend(["🐋 LARGE-TRADE SAMPLE",
                      f"Large buys/sells: {trades['large_buys']} / {trades['large_sells']}",
                      f"Buy/sell volume: {fmt_usd(trades['buy_usd'])} / {fmt_usd(trades['sell_usd'])}",
                      f"Known unique buy/sell senders: {trades['unique_buyers']} / {trades['unique_sellers']}",
                      f"Repeated buyers: {trades['repeated_buyers']}",
                      f"Sampled rows: {trades['rows_checked']}; not full market activity."])
        if trades.get("watchlist_size"):
            lines.append(f"Watched-wallet buys/sells: {fmt_usd(trades['watch_buy_usd'])} / {fmt_usd(trades['watch_sell_usd'])}")
    else:
        lines.append("🐋 Large-trade sample: unavailable or per-run limit.")
    lines.append("💰 HISTORICAL WALLET PROFITABILITY")
    wallet_history = (trades or {}).get("wallet_history") or []
    if wallet_history:
        qualified = [w for w in wallet_history if w.get("qualifies")]
        lines.append(f"Historically profitable samples: {len(qualified)}/{len(wallet_history)} checked wallets.")
        for w in wallet_history:
            status = "QUALIFIED SAMPLE" if w.get("qualifies") else "NOT VERIFIED"
            label = w["wallet"]
            lines.append(f"{status} | {label[:6]}…{label[-4:]} | recent buys/sells "
                         f"{fmt_usd(w['buy_usd'])} / {fmt_usd(w['sell_usd'])}")
            if w["closed"]:
                lines.append(f"Prior closed cycles: {w['closed']} across {w['distinct']} coins; "
                             f"win rate {w['win_rate']:.0f}%; net {w['net_sol']:+.4f} SOL. "
                             f"Sample: {w['rows']} transactions (max 100, within prior 30d).")
                factor = w.get("profit_factor")
                factor_text = f"{factor:.2f}" if factor is not None else "not available (no measured losses)"
                lines.append(f"Profit factor: {factor_text}; unknown exits: {w.get('unknown_exits', 0)}; "
                             f"open cycles: {w.get('open_cycles', 0)}."
                             + (" Older history not fetched." if w.get("truncated") else ""))
            else:
                lines.append(f"No clean closed cycles in {w['rows']} recent transactions; profitability unknown.")
        lines.append("SOL cash-flow on supported swap transactions, not full wallet profit. "
                     "Open positions, unsupported trades and unknown entry costs excluded. Past results do not predict profit.")
    else:
        lines.append("Not verified — " + (trades or {}).get("wallet_history_status",
                     "no trade sample or per-run limit") + ".")
    lines.append("👤 CREATOR HISTORY")
    if creator:
        lines.extend([f"Creator (RugCheck): {creator}", f"https://solscan.io/account/{creator}"])
    else:
        lines.append("Creator unknown.")
    if isinstance(market, dict) and market.get("rows_checked"):
        lines.append(f"Creator-address 5m pool trades: buys {fmt_usd(market.get('buy_usd'))}, "
                     f"sells {fmt_usd(market.get('sell_usd'))} ({market['rows_checked']} sampled trade rows)")
    if history is None:
        lines.append(history_status or "History unavailable — RPC error or missing data.")
    else:
        checked = history["transactions_checked"]
        found = history["transactions_found"]
        lines.extend([
            f"Recent transactions checked: {checked}/{found} (max {SAMPLE_LIMIT})",
            f"Failed transactions encountered: {history['failed_transactions']}",
            "Sample status: " + ("checked" if history["history_complete"] else "INCOMPLETE")
            + (" (rate limited)" if history["rate_limited"] else ""),
        ])
        if checked:
            details = history["mint_details"]
            related = {d["mint_address"] for d in details if d["mint_address"] != mint}
            authority = {d["mint_address"] for d in details
                         if d["mint_address"] in related and d["mint_authority_matches_wallet"] is True}
            token2022 = {d["mint_address"] for d in details
                         if d["mint_address"] in related and d["token_program"] == "TOKEN_2022"}
            lines.extend([
                f"Other distinct mint initializations observed: {len(related)}",
                f"Of those, initial mint authority matched creator: {len(authority)}",
                f"Of those, Token-2022 mints: {len(token2022)}",
                "Other mints found — review their history." if related
                else "No other mint initializations observed in this sample.",
            ])
            if related:
                lines.append("Other mint addresses observed (mint initialization, not confirmed launch):")
                shown = set()
                # RPC history is newest-first; keep the report bounded.
                for detail in details:
                    other = detail["mint_address"]
                    if (other not in related or other in shown or
                        not isinstance(other, str) or
                        not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", other)):
                        continue
                    if len(shown) >= 3:
                        break
                    shown.add(other)
                    date = clean_label(detail.get("date"), "Unknown", 40)
                    matched = detail.get("mint_authority_matches_wallet")
                    relation = "initial mint authority matched" if matched is True else "authority match not established"
                    lines.extend([f"• {other} | {date} | {relation}",
                                  f"FOMO: {fomo_link(other)}"])
                if len(related) > len(shown):
                    lines.append(f"Additional mint observations not listed: {len(related) - len(shown)}")
                lines.append("FOMO may not list an untraded mint; ownership and launch status not established.")
        else:
            lines.append("No transaction details checked; activity unknown.")
    footer = "This is not full wallet history or proof of ownership, rug pulls or safety. Not a buy signal."
    omitted = "Additional history lines omitted to fit Telegram. Review the linked reports."
    full = "\n\n".join(lines + [footer])
    if len(full.encode("utf-16-le")) // 2 <= 3900:
        return full
    # Never truncate a URL or explanation mid-line. Important risks appear first.
    kept = []
    for line in lines:
        test = "\n\n".join(kept + [line, omitted, footer])
        if len(test.encode("utf-16-le")) // 2 > 3900:
            break
        kept.append(line)
    return "\n\n".join(kept + [omitted, footer])


def format_followup(mint, creator, history, *, name=None, symbol=None, pool_age_seconds=None,
                    market=None, metrics=None, security=None, trades=None, history_status=None,
                    verbose=None):
    if verbose is None:
        verbose = os.environ.get("TELEGRAM_VERBOSE_ALERTS", "").lower() == "true"
    if verbose:
        return format_followup_verbose(mint, creator, history, name=name, symbol=symbol,
             pool_age_seconds=pool_age_seconds, market=market, metrics=metrics, security=security,
             trades=trades, history_status=history_status)
    rating = score_potential(metrics, security, trades)
    score = rating["score"]
    score_text = f"{score:.1f}/10" if score is not None else "UNRATED"
    status = "RISK FLAGGED" if rating["flags"] else "REVIEW — not entry approval"
    age = f" | Pool discovery {pool_age_seconds}s" if isinstance(pool_age_seconds, int) else ""
    lines = [f"👤 DEV / WHALES — {status}",
             f"{clean_label(name, 'Unknown', 80)} ({clean_label(symbol, '?', 20)}){age}",
             f"Opportunity {score_text} | Coverage {rating['coverage']}%"]
    if os.environ.get("EARLY_DISCOVERY_ENABLED", "").lower() == "true":
        lines.append(momentum.format_summary((trades or {}).get("momentum")))
    notes = risk_explanations(metrics, security, trades, market)
    if rating["flags"]:
        lines.append("⚠️ Serious reported risk — score capped at 3/10.")
    if notes:
        lines.extend(notes)
    else:
        lines.append("No specific risk identified in available checks; safety not established.")
    if rating["missing"]:
        lines.append("Unknown: " + ", ".join(rating["missing"]))
    if isinstance(market, dict) and market.get("rows_checked"):
        lines.append(f"Creator sampled buys/sells: {fmt_usd(market.get('buy_usd'))} / {fmt_usd(market.get('sell_usd'))}")
    else:
        lines.append("Creator sampled trades: UNKNOWN")
    if trades and trades.get("rows_checked"):
        lines.extend([f"Large buys/sells: {trades['large_buys']}/{trades['large_sells']} | Volume {fmt_usd(trades['buy_usd'])}/{fmt_usd(trades['sell_usd'])}",
                      f"Net sampled flow: {fmt_usd(trades['buy_usd']-trades['sell_usd'])} | {trades['rows_checked']} rows (not full activity)"])
        if trades.get("watchlist_size"):
            lines.append(f"Watched wallets: {fmt_usd(trades['watch_buy_usd'])}/{fmt_usd(trades['watch_sell_usd'])} buys/sells")
    else:
        lines.append("Large-trade sample: UNKNOWN")
    wallets = (trades or {}).get("wallet_history") or []
    if wallets:
        lines.append(f"Historically profitable samples: {sum(bool(w.get('qualifies')) for w in wallets)}/{len(wallets)} wallets (sampled SOL cash-flow, not full wallet profit)")
        for w in wallets:
            label = w["wallet"][:6] + "…" + w["wallet"][-4:]
            status = "Qualified sample" if w.get("qualifies") else "Unverified"
            lines.append(f"{status} {label}: buys/sells {fmt_usd(w['buy_usd'])}/{fmt_usd(w['sell_usd'])}; prior closed cycles {w['closed']}")
    else:
        lines.append("Historical wallet profitability: UNKNOWN")
    related = set()
    if history is None:
        lines.append("Creator history: " + (history_status or "UNKNOWN — no history available"))
    else:
        checked = history["transactions_checked"]
        related = {d["mint_address"] for d in history["mint_details"] if d["mint_address"] != mint} if checked else set()
        state = "checked" if history["history_complete"] else "INCOMPLETE"
        if history["rate_limited"]:
            state += " (rate limited)"
        lines.append(f"Creator history: {checked}/{history['transactions_found']} tx | {state} | Failed {history['failed_transactions']}")
        lines.append(f"Other mint initializations: {len(related)} (not confirmed launches)" if checked else "Other mint activity: UNKNOWN")
    footer = [f"CA: {mint}", f"FOMO: {fomo_link(mint)}", f"RugCheck: https://rugcheck.xyz/tokens/{mint}"]
    if creator:
        footer.append(f"Creator: https://solscan.io/account/{creator}")
    else:
        footer.append("Creator: UNKNOWN")
    for other in sorted(related)[:3]:
        if re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", other):
            footer.append(f"Other observed mint: {fomo_link(other)}")
    footer.append("Limited samples; not a safety guarantee, prediction or buy signal.")
    omitted = "Additional details omitted; see linked reports."
    kept = []
    for line in lines:
        if len("\n".join(kept + [line, omitted] + footer).encode("utf-16-le"))//2 > 3900:
            kept.append(omitted)
            break
        kept.append(line)
    return "\n".join(kept + [""] + footer)


def developer_credentials():
    token = os.environ.get("DEV_TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("DEV_TELEGRAM_CHAT_ID", "").strip()
    # GitHub computes this flag without passing the scanner's bot token here.
    enabled = os.environ.get("DEV_TELEGRAM_ENABLED", "").lower() == "true"
    if not enabled or not token or not chat_id:
        return None
    return token, chat_id


def send_telegram(message):
    credentials = developer_credentials()
    if not credentials:
        raise RuntimeError("Separate developer Telegram bot is not configured.")
    token, chat_id = credentials
    telegram_transport(message, token=token, chat_id=chat_id)


def main():
    if not developer_credentials():
        print("Separate developer bot not configured; no developer messages sent.")
        return
    if not DEVELOPER_QUEUE.exists():
        print("No developer follow-ups queued.")
        return
    queue = json.loads(DEVELOPER_QUEUE.read_text())
    histories = {}
    delivered = set()
    for item in queue:
        mint, creator = item["mint"], item.get("creator")
        key = (mint, creator, item.get("pool"))
        if key in delivered:
            continue
        history_status = None
        history = None
        if not creator:
            history_status = "Creator unknown — wallet history not checked."
        elif not item.get("history_selected", True):
            history_status = "Wallet history not checked — per-run wallet limit."
        else:
            if creator not in histories:
                if len(histories) >= MAX_DEVELOPER_WALLETS:
                    history_status = "Wallet history not checked — per-run wallet limit."
                else:
                    try:
                        histories[creator] = get_creator_history(
                            creator, max_transactions=SAMPLE_LIMIT, rpc_timeout=RPC_TIMEOUT)
                    except Exception as exc:
                        print(f"Developer history unavailable: {type(exc).__name__}")
                        histories[creator] = None
            history = histories.get(creator)
        try:
            send_telegram(format_followup(mint, creator, history,
                                          name=item.get("name"), symbol=item.get("symbol"),
                                          pool_age_seconds=item.get("pool_age_seconds"),
                                          market=item.get("creator_market"), metrics=item.get("metrics"),
                                          security=item.get("security"), trades=item.get("trade_sample"),
                                          history_status=history_status))
            delivered.add(key)
        except Exception as exc:
            print(f"Developer follow-up delivery failed: {type(exc).__name__}")
    print(f"Developer follow-ups sent or printed: {len(delivered)}.")


if __name__ == "__main__":
    if "--test" in sys.argv:
        send_telegram("🧪 DEVELOPER TRACKER TEST\n\nSeparate developer bot is connected. Not a buy signal.")
    else:
        main()

