"""Best-effort creator history after all primary alerts have been sent."""
from dev_tracker import get_creator_history
from scanner import DEVELOPER_QUEUE, MAX_DEVELOPER_WALLETS, fomo_link, fmt_usd, send_telegram as telegram_transport
import json
import os
import re
import sys

SAMPLE_LIMIT = 5
RPC_TIMEOUT = 3


def clean_label(value, fallback, limit):
    return " ".join(str(value or fallback).split())[:limit]


def format_followup(mint, creator, history, *, name=None, symbol=None, pool_age_seconds=None, market=None):
    lines = ["👤 DEVELOPER HISTORY — NEWLY DETECTED POOL",
             f"Token: {clean_label(name, 'Unknown', 80)} ({clean_label(symbol, '?', 20)})",
             f"CA: {mint}", f"🚀 OPEN IN FOMO: {fomo_link(mint)}"]
    if isinstance(pool_age_seconds, int) and pool_age_seconds >= 0:
        lines.append(f"Pool age at discovery: {pool_age_seconds}s (not necessarily token age)")
    lines.extend([f"Creator (RugCheck): {creator}", f"https://solscan.io/account/{creator}"])
    if isinstance(market, dict) and market.get("rows_checked"):
        lines.append(f"Creator-address 5m pool trades: buys {fmt_usd(market.get('buy_usd'))}, "
                     f"sells {fmt_usd(market.get('sell_usd'))} ({market['rows_checked']} sampled trade rows)")
    if history is None:
        lines.append("History unavailable — RPC error or missing data.")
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
    lines.extend(["This is not full wallet history or proof of ownership, rug pulls or safety.",
                  "Not a buy signal."])
    return "\n".join(lines)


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
        mint, creator = item["mint"], item["creator"]
        if (mint, creator) in delivered:
            continue
        if creator not in histories:
            if len(histories) >= MAX_DEVELOPER_WALLETS:
                continue
            try:
                histories[creator] = get_creator_history(
                    creator, max_transactions=SAMPLE_LIMIT, rpc_timeout=RPC_TIMEOUT)
            except Exception as exc:
                print(f"Developer history unavailable: {type(exc).__name__}")
                histories[creator] = None
        try:
            send_telegram(format_followup(mint, creator, histories[creator],
                                          name=item.get("name"), symbol=item.get("symbol"),
                                          pool_age_seconds=item.get("pool_age_seconds"),
                                          market=item.get("creator_market")))
            delivered.add((mint, creator))
        except Exception as exc:
            print(f"Developer follow-up delivery failed: {type(exc).__name__}")
    print(f"Developer follow-ups sent or printed: {len(delivered)}.")


if __name__ == "__main__":
    if "--test" in sys.argv:
        send_telegram("🧪 DEVELOPER TRACKER TEST\nSeparate developer bot is connected. Not a buy signal.")
    else:
        main()
