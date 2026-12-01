"""Pure Beast Proposal schema validation (#57).

Zero-credential upstream producers (`fixbeast`, `pmbeast`, `offer-ops`) submit
structured proposals conforming to this strict minimal schema. Any extra or
status-overriding fields (e.g., attempting to set `ready-for-agent`) are
rejected cleanly.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any


VALID_PROPOSAL_SOURCES = frozenset({"fixbeast", "pmbeast", "offer-ops"})
VALID_PROPOSAL_CATEGORIES = frozenset({"bug", "enhancement"})
MAX_PROPOSALS_PER_RUN = 3

REQUIRED_FIELDS = frozenset(
    {
        "source",
        "idempotency_key",
        "title",
        "category",
        "summary",
        "evidence_refs",
        "created_at",
    }
)


@dataclass(frozen=True)
class BeastProposal:
    source: str
    idempotency_key: str
    title: str
    category: str
    summary: str
    evidence_refs: tuple[str, ...]
    created_at: str


def _is_valid_iso8601(ts: str) -> bool:
    try:
        dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def validate_beast_proposal(payload: Any) -> list[str]:
    """Validate a raw Beast Proposal dict against the strict schema. Returns error strings."""
    if not isinstance(payload, dict):
        return ["proposal must be a JSON object"]

    errors: list[str] = []
    missing = sorted(REQUIRED_FIELDS - set(payload.keys()))
    for key in missing:
        errors.append(f"missing required field: {key}")

    extra = sorted(set(payload.keys()) - REQUIRED_FIELDS)
    if extra:
        errors.append(f"unexpected fields (rejected by strict schema): {', '.join(extra)}")

    if "source" in payload and payload["source"] not in VALID_PROPOSAL_SOURCES:
        errors.append(f"source must be one of {sorted(VALID_PROPOSAL_SOURCES)}")

    if "category" in payload and payload["category"] not in VALID_PROPOSAL_CATEGORIES:
        errors.append(f"category must be one of {sorted(VALID_PROPOSAL_CATEGORIES)}")

    for text_key in ("idempotency_key", "title", "summary"):
        if text_key in payload:
            val = payload[text_key]
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{text_key} must be a non-empty string")

    if "evidence_refs" in payload:
        refs = payload["evidence_refs"]
        if not isinstance(refs, list) or not all(isinstance(r, str) and r.strip() for r in refs):
            errors.append("evidence_refs must be a list of non-empty strings")

    if "created_at" in payload:
        ts = payload["created_at"]
        if not isinstance(ts, str) or not ts.strip() or not _is_valid_iso8601(ts):
            errors.append("created_at must be a valid ISO-8601 timestamp")

    return errors


def parse_beast_proposal(payload: dict[str, Any]) -> BeastProposal:
    errors = validate_beast_proposal(payload)
    if errors:
        raise ValueError("; ".join(errors))
    return BeastProposal(
        source=payload["source"],
        idempotency_key=payload["idempotency_key"].strip(),
        title=payload["title"].strip(),
        category=payload["category"],
        summary=payload["summary"].strip(),
        evidence_refs=tuple(r.strip() for r in payload["evidence_refs"]),
        created_at=payload["created_at"].strip(),
    )
