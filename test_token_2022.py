import json
from dev_tracker import rpc_call

# Verified real mainnet transaction whose Solana Explorer logs show
# Token-2022 InitializeMint2.
SIGNATURE = "4yic3D3Hs1ihi1neGwiBGinRJor2ZyCXA54JQ15qNSLZo94N56mAqcf1mPurNj12Et9mSvNrSVGSXebKxwFKNK6v"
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

    print("PASS: Real mainnet Token-2022 mint initialization detected.")
    print(json.dumps(match, indent=2))

if __name__ == "__main__":
    main()
