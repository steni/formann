"""Contract tests for GitHubForgeBinding against recorded/mocked CLI JSON fixtures (#52)."""

from __future__ import annotations

import json
import unittest
from typing import Sequence

from server.bindings.github_forge import (
    GitHubForgeBinding,
    compose_pr_body,
    extract_embedded_proof,
    trust_config_from_env,
)
from server.core.orchestrator import HostOrchestrator
from server.core.policy import (
    TIER1_BATCH_MERGE,
    TIER2_HUMAN_EYE,
)
from server.core.verbs import ChangedFile, OuterHostBindings


class RecordedCliRunner:
    """Deterministic fake CLI runner recording commands and returning canned responses."""

    def __init__(self, responses: list[tuple[int, str, str]]) -> None:
        self.responses = list(responses)
        self.commands: list[list[str]] = []

    def __call__(self, cmd: Sequence[str], timeout: int = 25) -> tuple[int, str, str]:
        self.commands.append(list(cmd))
        if not self.responses:
            raise AssertionError(f"Unexpected command: {cmd}")
        return self.responses.pop(0)


class TestGitHubForgeBinding(unittest.TestCase):
    def test_auto_merge_tier1_defaults_disabled_from_env(self) -> None:
        self.assertFalse(trust_config_from_env({}).auto_merge_tier1)
        self.assertFalse(trust_config_from_env({"AUTO_MERGE_TIER1": "0"}).auto_merge_tier1)
        self.assertTrue(trust_config_from_env({"AUTO_MERGE_TIER1": "1"}).auto_merge_tier1)

    def test_publish_proof_pushes_branch_and_creates_pr_with_card_on_top_and_collapsed_audit(self) -> None:
        runner = RecordedCliRunner(
            [
                (0, "", ""),  # git push
                (0, "[]", ""),  # gh pr list (no existing PR)
                (0, "https://github.com/steni/formann/pull/101", ""),  # gh pr create
            ]
        )
        forge = GitHubForgeBinding("steni/formann", cmd_runner=runner)
        proof_json = {
            "issue_ref": "#52",
            "status": "PROVEN",
            "conventions_ok": True,
            "tests": {"passed": 10, "total": 10, "added": 2},
            "review_verdict": "PASS",
            "human_criteria_remaining": [],
            "evidence": {"ui_screenshots": []},
        }
        pr = forge.publish_proof(
            "feature/standalone-fix",
            "## Proof Card — `#52` [PROVEN]\n- Status: PROVEN",
            audit_trail="Raw forensic runner log",
            title="Standalone AFK fix",
            proof_json=proof_json,
        )
        self.assertTrue(pr.created)
        self.assertEqual(pr.number, 101)
        self.assertEqual(runner.commands[0], ["git", "push", "-u", "origin", "feature/standalone-fix"])
        create_cmd = runner.commands[2]
        self.assertEqual(create_cmd[:3], ["gh", "pr", "create"])
        body_idx = create_cmd.index("--body") + 1
        body = create_cmd[body_idx]
        # Proof Card is at the very top; Audit Trail is collapsed beneath it
        self.assertTrue(body.startswith("## Proof Card — `#52` [PROVEN]"))
        self.assertIn("<details>", body)
        self.assertIn("Raw forensic runner log", body)
        self.assertLess(body.index("## Proof Card"), body.index("<details>"))
        self.assertEqual(extract_embedded_proof(body), proof_json)

    def test_publish_proof_updates_existing_pr(self) -> None:
        runner = RecordedCliRunner(
            [
                (0, "", ""),  # git push
                (0, json.dumps([{"number": 88, "url": "https://github.com/steni/formann/pull/88"}]), ""),
                (0, "", ""),  # gh pr edit
            ]
        )
        forge = GitHubForgeBinding("steni/formann", cmd_runner=runner)
        pr = forge.publish_proof("feature/existing", "## Proof Card", title="Updated")
        self.assertFalse(pr.created)
        self.assertEqual(pr.number, 88)
        self.assertEqual(runner.commands[2][:4], ["gh", "pr", "edit", "88"])

    def test_merge_work_squash_merges_tier1_and_refuses_tier2(self) -> None:
        runner = RecordedCliRunner([(0, "", "")])
        forge = GitHubForgeBinding("steni/formann", cmd_runner=runner)

        # Tier 2 MUST be refused without ever calling gh pr merge
        refused = forge.merge_work(42, tier=TIER2_HUMAN_EYE, reasons=("money/billing (Stripe.java)",))
        self.assertFalse(refused.merged)
        self.assertIn("Refused", refused.reason)
        self.assertEqual(runner.commands, [])

        # Tier 1 squash-merges via gh pr merge --squash
        ok = forge.merge_work(42, tier=TIER1_BATCH_MERGE)
        self.assertTrue(ok.merged)
        self.assertEqual(
            runner.commands[0],
            ["gh", "pr", "merge", "42", "--repo", "steni/formann", "--squash"],
        )

    def test_list_open_prs_parses_recorded_json_fixture_and_embedded_proof(self) -> None:
        proof_json = {
            "issue_ref": "#52",
            "status": "PROVEN",
            "conventions_ok": True,
            "tests": {"passed": 5, "total": 5, "added": 1},
            "review_verdict": "PASS",
            "human_criteria_remaining": [],
            "evidence": {"ui_screenshots": []},
        }
        fixture = [
            {
                "number": 77,
                "title": "Standalone AFK fix",
                "url": "https://github.com/steni/formann/pull/77",
                "headRefName": "fix/77",
                "isDraft": False,
                "body": compose_pr_body("## Proof Card", "details", proof_json=proof_json),
                "files": [{"path": "src/Clean.py", "additions": 12, "deletions": 3}],
                "statusCheckRollup": [],
                "comments": [],
            }
        ]
        runner = RecordedCliRunner([(0, json.dumps(fixture), "")])
        forge = GitHubForgeBinding("steni/formann", cmd_runner=runner)
        prs = forge.list_open_prs()
        self.assertEqual(len(prs), 1)
        self.assertEqual(prs[0].number, 77)
        self.assertEqual(prs[0].proof, proof_json)
        self.assertEqual(prs[0].files[0].path, "src/Clean.py")

    def test_standalone_afk_issue_reaches_ready_pr_without_branch_review(self) -> None:
        runner = RecordedCliRunner(
            [
                (0, "", ""),  # git push
                (0, "[]", ""),  # gh pr list
                (0, "https://github.com/steni/formann/pull/205", ""),  # gh pr create
            ]
        )
        forge = GitHubForgeBinding("steni/formann", cmd_runner=runner)
        orch = HostOrchestrator(
            OuterHostBindings(forge=forge, repo="steni/formann"),
            trust_config=trust_config_from_env({}),  # Phase 1 default: AUTO_MERGE_TIER1=0
        )
        out = orch.publish_and_classify(
            branch="fix/standalone-205",
            title="Fix edge case",
            proof={
                "issue_ref": "#205",
                "status": "PROVEN",
                "conventions_ok": True,
                "tests": {"passed": 4, "total": 4, "added": 1},
                "review_verdict": "PASS",
                "human_criteria_remaining": [],
                "evidence": {"ui_screenshots": []},
            },
            proof_card="## Proof Card — `#205` [PROVEN]",
            diff="+x = 1\n",
            changed_files=[ChangedFile("src/util.py", 4, 1)],
        )
        self.assertEqual(out.pr.number, 205)
        self.assertEqual(out.evaluation.tier, TIER1_BATCH_MERGE)
        self.assertIsNone(out.merge_result)  # Phase 1: awaits 1-click batch merge on Board


if __name__ == "__main__":
    unittest.main()
