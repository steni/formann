"""Tests for zero-credential Beast Proposal Inbox Binding (#57)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from server.bindings.beast_inbox import BeastInboxBinding
from server.bindings.github_forge import GitHubForgeBinding
from server.core.proposals import validate_beast_proposal
from server.core.verbs import IssueRef
from server.tests.test_github_forge import RecordedCliRunner


def make_proposal(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "source": "fixbeast",
        "idempotency_key": "fixbeast-2026-12-01-001",
        "title": "Fix checkout 500 on empty coupon code",
        "category": "bug",
        "summary": "Submitting an empty coupon throws NullPointerException.",
        "evidence_refs": ["logs/checkout-500.log"],
        "created_at": "2026-12-01T10:00:00Z",
    }
    base.update(overrides)
    return base


class RecordingForge:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self._num = 1000

    def create_needs_triage_issue(
        self,
        *,
        title: str,
        body: str,
        category: str,
        source: str,
        idempotency_key: str,
    ) -> IssueRef:
        num = self._num
        self._num += 1
        labels = (
            "formann:status:needs-triage",
            f"formann:category:{category}",
            f"formann:source:{source}",
        )
        self.created.append(
            {
                "number": num,
                "title": title,
                "body": body,
                "labels": labels,
                "idempotency_key": idempotency_key,
            }
        )
        return IssueRef(
            number=num,
            title=title,
            url=f"https://github.com/omumuas/omumu/issues/{num}",
            labels=labels,
        )


class TestBeastProposalInbox(unittest.TestCase):
    def test_schema_rejects_malformed_and_prompt_injection_fields(self) -> None:
        # Missing required fields
        errs = validate_beast_proposal({"source": "fixbeast"})
        self.assertTrue(any("missing required field: idempotency_key" in e for e in errs))

        # Invalid source and category
        errs2 = validate_beast_proposal(make_proposal(source="unknown-bot", category="deploy"))
        self.assertTrue(any("source must be one of" in e for e in errs2))
        self.assertTrue(any("category must be one of" in e for e in errs2))

        # Invalid ISO-8601 timestamp
        errs3 = validate_beast_proposal(make_proposal(created_at="not-a-timestamp"))
        self.assertTrue(any("ISO-8601" in e for e in errs3))

        # Prompt-injection attempt to smuggle status=ready-for-agent
        errs4 = validate_beast_proposal(
            make_proposal(status="formann:status:ready-for-agent")
        )
        self.assertTrue(any("unexpected fields" in e for e in errs4))

    def test_idempotency_key_deduplication_within_batch_and_across_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "inbox.json"
            forge = RecordingForge()
            inbox = BeastInboxBinding(forge, state_path=state_path)

            p1 = make_proposal(idempotency_key="dup-key-1")
            res1 = inbox.ingest_proposal([p1, p1], run_id="run-1")
            self.assertEqual(len(res1.accepted), 1)
            self.assertEqual(res1.deduplicated, ("dup-key-1",))
            self.assertEqual(res1.rejected, ())

            # Fresh binding instance loading persisted state still deduplicates
            inbox2 = BeastInboxBinding(forge, state_path=state_path)
            res2 = inbox2.ingest_proposal([p1], run_id="run-2")
            self.assertEqual(len(res2.accepted), 0)
            self.assertEqual(res2.deduplicated, ("dup-key-1",))
            self.assertEqual(len(forge.created), 1)

    def test_per_run_cap_enforces_max_3_proposals(self) -> None:
        forge = RecordingForge()
        inbox = BeastInboxBinding(forge)
        batch = [
            make_proposal(idempotency_key=f"k-{i}", title=f"Proposal {i}", source="pmbeast")
            for i in range(5)
        ]
        res = inbox.ingest_proposal(batch, run_id="run-cap")
        self.assertEqual(len(res.accepted), 3)
        self.assertEqual(len(res.rejected), 2)
        self.assertTrue(all("per-run cap exceeded" in r["errors"][0] for r in res.rejected))

    def test_accepted_proposals_land_strictly_in_needs_triage_via_github_forge(self) -> None:
        runner = RecordedCliRunner(
            [(0, "https://github.com/omumuas/omumu/issues/901", "")]
        )
        gh_forge = GitHubForgeBinding("omumuas/omumu", cmd_runner=runner)
        inbox = BeastInboxBinding(gh_forge)

        res = inbox.ingest_proposal(
            [make_proposal(source="offer-ops", category="enhancement", idempotency_key="oo-1")],
            run_id="run-gh",
        )
        self.assertEqual(len(res.accepted), 1)
        issue = res.accepted[0]
        self.assertIn("formann:status:needs-triage", issue.labels)
        self.assertNotIn("formann:status:ready-for-agent", issue.labels)

        # Verify actual gh issue create CLI args
        cmd = runner.commands[0]
        self.assertIn("formann:status:needs-triage", cmd)
        self.assertNotIn("formann:status:ready-for-agent", cmd)


if __name__ == "__main__":
    unittest.main()
