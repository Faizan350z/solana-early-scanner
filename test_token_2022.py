import json
from dev_tracker import rpc_call, extract_token_activity, encode_base58, MAX_SUPPORTED_TRANSACTION_VERSION

# Verified real mainnet transaction whose Solana Explorer logs show
# Token-2022 InitializeMint2.
SIGNATURE = "4yic3D3Hs1ihi1neGwiBGinRJor2ZyCXA54JQ15qNSLZo94N56mAqcf1mPurNj12Et9mSvNrSVGSXebKxwFKNK6v"
TOKEN_2022_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

def main():
    tx = rpc_call(
        "getTransaction",
        [SIGNATURE, {
            "encoding": "jsonParsed",
            "maxSupportedTransactionVersion": MAX_SUPPORTED_TRANSACTION_VERSION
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
            program_id = instruction.get("programId")
            found.append({
                "mint": info.get("mint"),
                "program_id": program_id,
                "token_program": (
                    "TOKEN_2022" if program_id == TOKEN_2022_ID
                    else "TOKEN" if program_id == "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
                    else "OTHER"
                ),
                "mint_authority": info.get("mintAuthority"),
                "freeze_authority": info.get("freezeAuthority"),
                "instruction_type": instruction_type
            })

    match = next(
        (item for item in found if item["program_id"] == TOKEN_2022_ID),
        None
    )
    if match is None:
        raise AssertionError(
            "No parsed Token-2022 mint initialization found. "
            "The RPC may not have parsed this instruction. "
            f"Parsed mint instructions: {json.dumps(found, indent=2)}"
        )

    actual, _ = extract_token_activity(tx, "test-wallet", SIGNATURE, "test")
    assert any(m["mint_address"] == match["mint"] and m["token_program"] == "TOKEN_2022" for m in actual)
    raw = {"programId": TOKEN_2022_ID, "accounts": ["raw-mint"],
           "data": encode_base58(bytes([20, 9]) + bytes(range(32)) + bytes([0]))}
    account = {"programId": TOKEN_2022_ID, "parsed": {"type": "initializeAccount3",
               "info": {"mint": "existing-mint", "account": "account", "owner": "wallet"}}}
    fixture = {"meta": {"err": None, "innerInstructions": [{"instructions": [raw, account]}]},
               "transaction": {"message": {"instructions": []}}}
    mints, accounts = extract_token_activity(fixture, "wallet", "fixture", "test")
    assert len(mints) == 1 and mints[0]["mint_address"] == "raw-mint"
    assert mints[0]["instruction_source"] == "inner"
    assert len(accounts) == 1 and accounts[0]["mint"] == "existing-mint"
    fixture["meta"]["err"] = {"failed": True}
    assert extract_token_activity(fixture, "wallet", "fixture", "test") == ([], [])
    print("PASS: Production parser, raw inner mint, account separation and failed transaction checks.")
    print("PASS: Real mainnet Token-2022 mint initialization detected.")
    print(json.dumps(match, indent=2))

if __name__ == "__main__":
    main()

