"""Zero-credential Beast Proposal Inbox Binding (`ingest_proposal`) (#57).

Validates incoming proposals from `fixbeast`, `pmbeast`, and `offer-ops`,
deduplicates by `idempotency_key`, enforces `max_proposals_per_run = 3`,
and publishes accepted proposals strictly as `formann:status:needs-triage`
issues on the tracker (never `formann:status:ready-for-agent`).

Distinct from Formann's personal `.inbox.md` human capture file
(`.out-of-scope/inbox-as-binding.md`; `framework/inbox.md` is untouched).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Sequence

from server.core.proposals import (
    MAX_PROPOSALS_PER_RUN,
    parse_beast_proposal,
    validate_beast_proposal,
)
from server.core.verbs import ForgeBinding, IssueRef, ProposalIngestResult


class BeastInboxBinding:
    """Concrete `ProposalInboxBinding` targeting the issue tracker (`needs-triage` only)."""

    def __init__(
        self,
        forge: ForgeBinding,
        *,
        state_path: Path | None = None,
        max_proposals_per_run: int = MAX_PROPOSALS_PER_RUN,
    ) -> None:
        self.forge = forge
        self.state_path = state_path
        self.max_proposals_per_run = max_proposals_per_run
        self._seen_keys: set[str] = set()
        self._run_counts: dict[str, int] = {}
        self._load_state()

    def _load_state(self) -> None:
        if self.state_path is not None and self.state_path.is_file():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                self._seen_keys = set(data.get("seen_keys") or [])
                self._run_counts = {
                    str(k): int(v) for k, v in (data.get("run_counts") or {}).items()
                }
            except json.JSONDecodeError:
                pass

    def _save_state(self) -> None:
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "seen_keys": sorted(self._seen_keys),
                    "run_counts": self._run_counts,
                },
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, self.state_path)

    def ingest_proposal(
        self,
        proposals: Sequence[dict[str, Any]],
        *,
        run_id: str,
    ) -> ProposalIngestResult:
        accepted: list[IssueRef] = []
        deduplicated: list[str] = []
        rejected: list[dict[str, Any]] = []

        accepted_in_run = self._run_counts.get(run_id, 0)

        for idx, raw in enumerate(proposals):
            errors = validate_beast_proposal(raw)
            if errors:
                rejected.append({"index": idx, "errors": errors})
                continue

            prop = parse_beast_proposal(raw)
            if prop.idempotency_key in self._seen_keys:
                deduplicated.append(prop.idempotency_key)
                continue

            if accepted_in_run >= self.max_proposals_per_run:
                rejected.append(
                    {
                        "index": idx,
                        "idempotency_key": prop.idempotency_key,
                        "errors": [
                            f"per-run cap exceeded (max {self.max_proposals_per_run} proposals per run)"
                        ],
                    }
                )
                continue

            evidence_lines = "\n".join(f"- `{ref}`" for ref in prop.evidence_refs) or "- _(none)_"
            body = (
                f"> *Beast Proposal from `{prop.source}` — lands in `needs-triage` only.*\n\n"
                f"## Summary\n\n{prop.summary}\n\n"
                f"## Evidence Refs\n\n{evidence_lines}\n\n"
                f"- **Source:** `{prop.source}`\n"
                f"- **Created at:** `{prop.created_at}`\n"
                f"- **Idempotency key:** `{prop.idempotency_key}`\n"
            )
            issue = self.forge.create_needs_triage_issue(
                title=prop.title,
                body=body,
                category=prop.category,
                source=prop.source,
                idempotency_key=prop.idempotency_key,
            )
            # Hard prompt-injection guardrail: never allow ready-for-agent
            if "formann:status:ready-for-agent" in issue.labels:
                raise RuntimeError("Invariant violated: Beast Proposal set ready-for-agent")

            self._seen_keys.add(prop.idempotency_key)
            accepted_in_run += 1
            self._run_counts[run_id] = accepted_in_run
            accepted.append(issue)

        self._save_state()
        return ProposalIngestResult(
            accepted=tuple(accepted),
            deduplicated=tuple(deduplicated),
            rejected=tuple(rejected),
        )
