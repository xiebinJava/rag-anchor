"""Stable JSON fingerprints for persisted identities."""

import hashlib
import json


def canonical_digest(value: object) -> str:
    data = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()
    return hashlib.sha256(data).hexdigest()
