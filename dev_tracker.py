import json
import time
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

DEX = "https://api.dexscreener.com"
RUGCHECK = "https://api.rugcheck.xyz/v1"


def get_json(url, retries=2):
    """Fetch JSON with basic retry handling."""

    for attempt in range(retries + 1):
        try:
            req = Request(
                url,
                headers={
                    "User-Agent": "SolanaEarlyScanner/1.0",
                    "Accept": "application/json"
                }
            )

            with urlopen(req, timeout=15) as response:
                return json.loads(response.read().decode("utf-8"))

        except (HTTPError, URLError, TimeoutError, ValueError) as exc:
            print(f"Developer tracker request failed: {exc}")

            if attempt < retries:
                time.sleep(attempt + 1)

    return None


def rugcheck_creator(token_address):
    """Retrieve the creator wallet reported by RugCheck."""

    report = get_json(
        f"{RUGCHECK}/tokens/{token_address}/report"
    )

    if not isinstance(report, dict):
        return None

    creator = report.get("creator")

    if isinstance(creator, str) and creator:
        return creator

    return None


def creator_token_history(creator_wallet):
    """
    Check tokens associated with the creator wallet.

    This endpoint may not provide complete creator history.
    """

    if not creator_wallet:
        return {
            "available": False,
            "reason": "Creator wallet unavailable"
        }

    data = get_json(
        f"{RUGCHECK}/users/{creator_wallet}/tokens"
    )

    if data is None:
        return {
            "available": False,
            "reason": "Creator history unavailable"
        }

    if isinstance(data, dict):
        tokens = data.get("tokens", [])
    elif isinstance(data, list):
        tokens = data
    else:
        tokens = []

    return {
        "available": True,
        "tokens_found": len(tokens),
        "tokens": tokens[:30]
    }


def analyse_developer(token_address):
    """Build a developer activity report for one token."""

    creator = rugcheck_creator(token_address)

    if not creator:
        return {
            "available": False,
            "creator": None,
            "classification": "UNKNOWN",
            "reason": "Creator wallet could not be verified"
        }

    history = creator_token_history(creator)

    if not history["available"]:
        return {
            "available": True,
            "creator": creator,
            "history_available": False,
            "classification": "INCOMPLETE DATA",
            "history": history
        }

    token_count = history["tokens_found"]

    return {
        "available": True,
        "creator": creator,
        "history_available": True,
        "tokens_found": token_count,
        "history": history,
        "classification": "ACTIVITY DETECTED - REVIEW REQUIRED"
    }


if __name__ == "__main__":
    print("Developer tracker module loaded successfully.")
