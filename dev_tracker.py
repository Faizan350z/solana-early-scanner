import json
import sys
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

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
            print(f"RugCheck request failed: {exc}")

            if attempt < retries:
                time.sleep(attempt + 1)

    return None


def analyse_developer(token_address):
    """
    Analyse creator information returned by RugCheck.

    Creator history is only reported when RugCheck supplies it.
    Missing data is never treated as proof of suspicious activity.
    """

    report = get_json(
        f"{RUGCHECK}/tokens/{token_address}/report"
    )

    if not isinstance(report, dict):
        return {
            "available": False,
            "classification": "UNKNOWN",
            "reason": "RugCheck report unavailable"
        }

    creator = report.get("creator")
    creator_tokens = report.get("creatorTokens")

    if not isinstance(creator_tokens, list):
        creator_tokens = []

    creator_balance = report.get("creatorBalance")

    return {
        "available": True,
        "token": token_address,
        "creator": creator,
        "creator_identified": bool(creator),
        "creator_tokens_available": isinstance(
            report.get("creatorTokens"), list
        ),
        "creator_tokens_count": len(creator_tokens),
        "creator_tokens": creator_tokens[:30],
        "creator_balance": creator_balance,
        "classification": (
            "CREATOR IDENTIFIED - REVIEW HISTORY"
            if creator
            else "CREATOR UNKNOWN"
        )
    }


if __name__ == "__main__":

    if len(sys.argv) < 2:
        print("Usage: python dev_tracker.py TOKEN_ADDRESS")
        sys.exit(1)

    result = analyse_developer(sys.argv[1])

    print(json.dumps(result, indent=2))
