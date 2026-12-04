"""Evidence observed in individual model calls, independent of declared aliases."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, ConfigDict

from rag_anchor.fingerprints import canonical_digest


class ModelEvidence(BaseModel):
    model_config = ConfigDict(frozen=True)

    fingerprint: str
    source: Literal["fake", "provider"]


class ModelEvidenceCoverage(BaseModel):
    status: Literal["not_called", "unverified", "verified", "conflict"]
    batch_count: int = 0
    observed_count: int = 0
    identity: ModelEvidence | None = None


def fake_evidence(*identity: object) -> ModelEvidence:
    return ModelEvidence(
        fingerprint=canonical_digest(["fake", *identity]), source="fake"
    )


def provider_evidence(
    protocol: str, snapshot: object, *, model: str, endpoint: str
) -> ModelEvidence | None:
    # Only an explicit immutable deployment identifier is evidence. Many
    # providers return only the configured alias in their model field.
    if isinstance(snapshot, str) and 0 < len(snapshot.strip()) <= 256:
        return ModelEvidence(
            fingerprint=canonical_digest(
                [protocol, model, model_service_key(endpoint), snapshot.strip()]
            ),
            source="provider",
        )
    return None


def evidence_coverage(batches: Sequence[ModelEvidence | None]) -> ModelEvidenceCoverage:
    observed = [entry for entry in batches if entry is not None]
    identities = set(observed)
    if len(identities) > 1:
        status = "conflict"
    elif not batches:
        status = "not_called"
    elif len(observed) != len(batches):
        status = "unverified"
    else:
        status = "verified"
    return ModelEvidenceCoverage(
        status=status,
        batch_count=len(batches),
        observed_count=len(observed),
        identity=observed[0] if status == "verified" else None,
    )


def model_service_key(endpoint: str | None) -> str | None:
    if endpoint is None:
        return None
    url = urlsplit(endpoint)
    routing_options = sorted(
        (name, value)
        for name, value in parse_qsl(url.query, keep_blank_values=True)
        if not any(
            fragment in name.casefold()
            for fragment in (
                "key",
                "token",
                "secret",
                "password",
                "signature",
                "credential",
                "auth",
            )
        )
        and name.casefold() != "sig"
    )
    return canonical_digest(
        [url.scheme, url.hostname, url.port, url.path, routing_options]
    )
