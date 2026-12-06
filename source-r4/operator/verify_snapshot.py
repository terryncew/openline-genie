#!/usr/bin/env python3
"""Verify a Genie portable JSON snapshot against an independently acquired key."""
import argparse
import base64
import hashlib
import json
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def b64(value):
    return base64.b64decode(value + "=" * ((-len(value)) % 4), altchars=b"-_", validate=True)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify(bundle, pin):
    if "portable_json" in bundle:
        bundle = json.loads(bundle["portable_json"])
    accepted = bundle["accepted"]
    envelope = accepted["receipt"]
    envelope = envelope.get("receipt", envelope)
    signed = envelope["payload"]
    require(envelope["signer_pub"] == pin and bundle["receiver_public_key"] == pin,
            "snapshot and signer must agree with the separately supplied receiver pin")
    raw = canonical(signed)
    require(hashlib.sha256(raw).hexdigest() == envelope["payload_sha256"], "signed payload digest mismatch")
    Ed25519PublicKey.from_public_bytes(b64(pin)).verify(b64(envelope["signature"]), raw)
    require(signed["schema"] == "openline.guard.receipt.v1" and signed["status"] == "COMMITTED",
            "not a committed receiver receipt")
    pid = bundle["project_id"]
    version = accepted["version"]
    state = accepted["state"]
    sha = accepted["state_sha256"]
    require(pid == state["project_id"] and type(version) is int and version >= 1, "invalid project or version")
    require(digest(state) == sha, "accepted state digest mismatch")
    require(signed["target"]["id"] == pid and signed["target"]["table"] == "genie_accepted", "receipt target mismatch")
    require(signed["payload_sha256"] == digest({"amount": 1, "project_id": pid, "state_sha256": sha, "version": version}),
            "receipt does not bind this project, version and state")
    return {"status": "VERIFIED_OFFLINE_SNAPSHOT", "project_id": pid, "version": version, "state_sha256": sha,
            "receipt_id": signed["receipt_id"], "operation": signed["operation"],
            "scope": "pinned receiver signature and snapshot binding only; no live authority, historical completeness or external-effect claim"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--pinned-key-file", required=True, type=Path,
                        help="public receiver pin acquired separately from the accepted export")
    args = parser.parse_args()
    try:
        result = verify(json.loads(args.snapshot.read_text(encoding="utf-8")),
                        args.pinned_key_file.read_text(encoding="utf-8").strip())
    except Exception as error:
        parser.exit(1, f"REFUSED: {type(error).__name__}: {error}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
