import json
from dev_tracker import rpc_call

# Real mainnet transaction shown by Solana Explorer as containing
# Token-2022 Initialize Mint (2).
SIGNATURE = "4sWcWfsYdiMe4Qc6VtfBdgsfeLya5KL6GpMZVWrMcu9dJ4wgqVPcHWD2ezpVPcY7qfok3apf9MpfBHEWCYx9CB8n"
EXPECTED_MINT = "GK7VZnR3YV1A1rB6s1uHBu2gnRaP94pxfHfyoPDWjzjH"
TOKEN_2022_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

def main():
    tx = rpc_call(
        "getTransaction",
        [SIGNATURE, {
            "encoding": "jsonParsed",
            "maxSupportedTransactionVersion": 0
        }]
    )
    if not isinstance(tx, dict):
        raise AssertionError("RPC did not return the reference transaction")

    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        raise AssertionError(f"Reference transaction failed: {meta['err']}")

    message = (tx.get("transaction") or {}).get("message") or {}
    instructions = list(message.get("instructions") or [])
    for group in meta.get("innerInstructions") or []:
        instructions.extend(group.get("instructions") or [])

    found = []
    for instruction in instructions:
        parsed = instruction.get("parsed")
        if not isinstance(parsed, dict):
            continue
        instruction_type = str(parsed.get("type", "")).lower()
        info = parsed.get("info") or {}
        if instruction_type in ("initializemint", "initializemint2"):
            found.append({
                "mint": info.get("mint"),
                "program_id": instruction.get("programId"),
                "mint_authority": info.get("mintAuthority"),
                "freeze_authority": info.get("freezeAuthority"),
                "instruction_type": instruction_type
            })

    match = next(
        (item for item in found
         if item["mint"] == EXPECTED_MINT
         and item["program_id"] == TOKEN_2022_ID),
        None
    )
    if match is None:
        raise AssertionError(
            "Expected parsed Token-2022 mint initialization not found. "
            f"Parsed mint instructions: {json.dumps(found, indent=2)}"
        )

    match["token_program"] = (
        "TOKEN_2022" if match["program_id"] == TOKEN_2022_ID else "OTHER"
    )
    print("PASS: Real mainnet Token-2022 mint initialization detected.")
    print(json.dumps(match, indent=2))

if __name__ == "__main__":
    main()
