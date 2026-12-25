import json
import sys
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

RPC_URL = "https://api.mainnet.solana.com"
MAX_TRANSACTIONS = 50


def rpc_call(method, params):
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

    with urlopen(req, timeout=20) as response:
        result = json.loads(response.read().decode("utf-8"))

    if "error" in result:
        raise RuntimeError(result["error"])

    return result.get("result")



def get_creator_history(wallet):
    """Retrieve recent transactions with conservative rate limiting."""

    signatures = []
    before_signature = None
    pagination_complete = True

    while len(signatures) < MAX_TRANSACTIONS:
        remaining = MAX_TRANSACTIONS - len(signatures)


        options = {"limit": min(20, remaining)}

        if before_signature:
            options["before"] = before_signature

        try:
            batch = rpc_call(
                "getSignaturesForAddress",
                [wallet, options]
            )
        except Exception as exc:
            print(f"Signature history lookup failed: {exc}")
            pagination_complete = False
            break

        if not isinstance(batch, list) or not batch:
            break

        signatures.extend(batch)

        before_signature = batch[-1].get("signature")

        if len(batch) < options["limit"]:
            break

        time.sleep(1)

    if not signatures:
        return None

    transactions = []
    mint_addresses = set()
    mint_details = []
    failed_transactions = 0
    checked_transactions = 0
    rate_limited = False

    # Examine up to MAX_TRANSACTIONS detailed transactions.
    for item in signatures[:MAX_TRANSACTIONS]:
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
                        "maxSupportedTransactionVersion": 0
                    }
                ]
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

        meta = tx.get("meta") or {}
        message = (
            (tx.get("transaction") or {})
            .get("message") or {}
        )

        instructions = list(message.get("instructions") or [])

        for group in meta.get("innerInstructions") or []:
            instructions.extend(group.get("instructions") or [])

        for instruction in instructions:
            parsed = instruction.get("parsed")

            if not isinstance(parsed, dict):
                continue

            program_id = instruction.get("programId")
            
            if parsed.get("type") in (
                "initializeMint",
                "initializeMint2"
            ):
                mint = (parsed.get("info") or {}).get("mint")

                if isinstance(mint, str):
                    mint_addresses.add(mint)

                    info = parsed.get("info") or {}

                    mint_details.append({
                        "mint_address": mint,
                        "program_id": program_id,
                        "token_program": (
                            "TOKEN_2022"
                            if program_id == "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
                            else "TOKEN"
                            if program_id == "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
                            else "OTHER"
                        ),
                        "wallet_checked": wallet,
                        "mint_authority": info.get("mintAuthority"),
                        "freeze_authority": info.get("freezeAuthority"),
                        "mint_authority_matches_wallet": (
                                None
                                if not info.get("mintAuthority")
                                else info.get("mintAuthority") == wallet
                        ),
                        "transaction_signature": signature,
                        "date": date
                    })

    return {
        "transactions_found": len(signatures),
        "transactions_checked": checked_transactions,
        "failed_transactions": failed_transactions,
        "possible_mint_initializations": len(mint_addresses),
        "possible_mint_addresses": sorted(mint_addresses),
        "mint_details": mint_details,
        "recent_transactions": transactions,
        "rate_limited": rate_limited,
        "history_complete": (
            pagination_complete
            and not rate_limited
            and checked_transactions == min(MAX_TRANSACTIONS, len(signatures))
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
