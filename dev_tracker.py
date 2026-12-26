import json
import sys
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

RPC_URL = "https://api.mainnet.solana.com"
MAX_TRANSACTIONS = 50
MAX_SUPPORTED_TRANSACTION_VERSION = 1


def rpc_call(method, params, *, timeout=20):
    """Send a JSON-RPC request to Solana."""

    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params
    }).encode("utf-8")

    req = Request(
        RPC_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "SolanaEarlyScanner/1.0"
        },
        method="POST"
    )

    with urlopen(req, timeout=timeout) as response:
        result = json.loads(response.read().decode("utf-8"))

    if "error" in result:
        raise RuntimeError(result["error"])

    return result.get("result")



TOKEN_PROGRAMS = {
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA": "TOKEN",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb": "TOKEN_2022",
}


def decode_base58(value):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n = 0
    for char in value:
        n = n * 58 + alphabet.index(char)
    return b"\x00" * (len(value) - len(value.lstrip("1"))) + n.to_bytes((n.bit_length() + 7) // 8, "big")


def encode_base58(value):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n = int.from_bytes(value, "big")
    result = ""
    while n:
        n, digit = divmod(n, 58)
        result = alphabet[digit] + result
    return "1" * (len(value) - len(value.lstrip(b"\x00"))) + result


def extract_token_activity(tx, wallet, signature, date):
    meta = tx.get("meta")
    if not isinstance(meta, dict) or meta.get("err") is not None:
        return [], []
    message = (tx.get("transaction") or {}).get("message") or {}
    instructions = [(i, "outer") for i in message.get("instructions") or []]
    for group in meta.get("innerInstructions") or []:
        instructions.extend((i, "inner") for i in group.get("instructions") or [])
    mints, accounts = {}, {}
    for instruction, source in instructions:
        if not isinstance(instruction, dict):
            continue
        program = instruction.get("programId")
        if program not in TOKEN_PROGRAMS:
            continue
        parsed = instruction.get("parsed")
        if isinstance(parsed, dict):
            kind = str(parsed.get("type", "")).lower()
            info = parsed.get("info") or {}
        else:
            # SPL InitializeMint / InitializeMint2 binary instruction.
            try:
                data = decode_base58(instruction["data"])
                keys = instruction["accounts"]
                if len(data) not in (35, 67) or data[0] not in (0, 20):
                    continue
                if data[34] not in (0, 1) or (data[34] == 1 and len(data) != 67):
                    continue
                kind = "initializemint"
                info = {"mint": keys[0], "mintAuthority": encode_base58(data[2:34]),
                        "freezeAuthority": encode_base58(data[35:67]) if data[34] else None}
            except (KeyError, ValueError, TypeError, IndexError):
                continue
        mint = info.get("mint")
        if not isinstance(mint, str):
            continue
        if kind in ("initializemint", "initializemint2"):
            authority = info.get("mintAuthority")
            mints[mint] = {
                "mint_address": mint, "program_id": program,
                "token_program": TOKEN_PROGRAMS[program], "wallet_checked": wallet,
                "mint_authority": authority, "freeze_authority": info.get("freezeAuthority"),
                "mint_authority_matches_wallet": authority == wallet if authority else None,
                "transaction_signature": signature, "date": date,
                "instruction_source": source,
            }
        elif kind in ("initializeaccount", "initializeaccount2", "initializeaccount3"):
            account = info.get("account")
            if isinstance(account, str):
                accounts[account] = {"account": account, "mint": mint, "owner": info.get("owner"),
                                     "transaction_signature": signature, "instruction_source": source}
    return list(mints.values()), list(accounts.values())


def get_creator_history(wallet, *, max_transactions=MAX_TRANSACTIONS, rpc_timeout=20):
    """Retrieve recent transactions with conservative rate limiting."""

    signatures = []
    before_signature = None
    pagination_complete = True
    rate_limited = False

    while len(signatures) < max_transactions:
        remaining = max_transactions - len(signatures)


        options = {"limit": min(20, remaining)}

        if before_signature:
            options["before"] = before_signature

        try:
            batch = rpc_call(
                "getSignaturesForAddress",
                [wallet, options], timeout=rpc_timeout
            )
        except HTTPError as exc:
            rate_limited = exc.code == 429
            pagination_complete = False
            print(f"Signature history lookup failed: HTTP {exc.code}")
            break
        except Exception as exc:
            print(f"Signature history lookup failed: {exc}")
            pagination_complete = False
            break

        if not isinstance(batch, list):
            pagination_complete = False
            break
        if not batch:
            break

        signatures.extend(batch)

        before_signature = batch[-1].get("signature")

        if len(batch) < options["limit"]:
            break

        time.sleep(1)

    if not signatures and not pagination_complete:
        return None

    transactions = []
    mint_addresses = set()
    mint_details = []
    token_account_details = []
    failed_transactions = 0
    checked_transactions = 0

    # Examine up to the requested number of detailed transactions.
    for item in signatures[:max_transactions]:
        if rate_limited:
            break
        signature = item.get("signature")

        if not signature:
            continue

        if item.get("err") is not None:
            failed_transactions += 1

        time.sleep(2)

        try:
            tx = rpc_call(
                "getTransaction",
                [
                    signature,
                    {
                        "encoding": "jsonParsed",
                        "maxSupportedTransactionVersion": MAX_SUPPORTED_TRANSACTION_VERSION
                    }
                ], timeout=rpc_timeout
            )

        except HTTPError as exc:
            if exc.code == 429:
                print("RPC rate limit reached. Stopping safely.")
                rate_limited = True
                break
            print(f"Transaction lookup failed: {exc}")
            continue

        except Exception as exc:
            print(f"Transaction lookup failed: {exc}")
            continue

        if not isinstance(tx, dict):
            continue
        msg = (tx.get("transaction") or {}).get("message")
        meta = tx.get("meta")
        if not isinstance(msg, dict) or not isinstance(msg.get("instructions"), list) or not isinstance(meta, dict) or "err" not in meta:
            print("Transaction lookup returned incomplete parsed data.")
            continue

        checked_transactions += 1

        timestamp = tx.get("blockTime")

        if timestamp:
            date = datetime.fromtimestamp(
                timestamp, timezone.utc
            ).isoformat()
        else:
            date = "Unknown"

        transactions.append({
            "signature": signature,
            "date": date,
            "failed": item.get("err") is not None
        })

        if item.get("err") is not None:
            continue
        mints, accounts = extract_token_activity(tx, wallet, signature, date)
        mint_details.extend(mints)
        mint_addresses.update(item["mint_address"] for item in mints)
        token_account_details.extend(accounts)

    return {
        "transactions_found": len(signatures),
        "transactions_checked": checked_transactions,
        "failed_transactions": failed_transactions,
        "possible_mint_initializations": len(mint_addresses),
        "possible_mint_addresses": sorted(mint_addresses),
        "mint_details": mint_details,
        "token_account_initializations": token_account_details,
        "history_sample_limit": max_transactions,
        "history_is_full_wallet_history": False,
        "recent_transactions": transactions,
        "rate_limited": rate_limited,
        "history_complete": (
            pagination_complete
            and not rate_limited
            and checked_transactions == min(max_transactions, len(signatures))
        )
    }

def analyse_developer(token_address):
    """Combine RugCheck creator information and Solana history."""

    report_url = (
        f"https://api.rugcheck.xyz/v1/tokens/"
        f"{token_address}/report"
    )

    req = Request(
        report_url,
        headers={"User-Agent": "SolanaEarlyScanner/1.0"}
    )

    with urlopen(req, timeout=20) as response:
        report = json.loads(response.read().decode("utf-8"))

    creator = report.get("creator")

    if not isinstance(creator, str) or not creator:
        return {
            "available": False,
            "classification": "CREATOR UNKNOWN"
        }

    history = get_creator_history(creator)

    if history is None:
        return {
            "available": True,
            "creator": creator,
            "history_available": False,
            "classification": "INCOMPLETE DATA"
        }

    return {
        "available": True,
        "token": token_address,
        "creator": creator,
        "history_available": True,
        "history": history,
        "classification": (
            "POSSIBLE TOKEN LAUNCHES FOUND - REVIEW REQUIRED"
            if history["possible_mint_initializations"] > 0
            else "CREATOR IDENTIFIED - LIMITED HISTORY CHECKED"
        ),
        "warning": (
            "Transaction history does not prove a rug pull "
            "or establish developer ownership of every token."
        )
    }


if __name__ == "__main__":

    if len(sys.argv) < 2:
        print("Usage: python dev_tracker.py TOKEN_ADDRESS")
        sys.exit(1)

    try:
        result = analyse_developer(sys.argv[1])
        print(json.dumps(result, indent=2))

    except Exception as exc:
        print(f"Developer analysis failed: {exc}")
        sys.exit(1)

