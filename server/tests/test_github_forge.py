"""Contract tests for GitHubForgeBinding against recorded/mocked CLI JSON fixtures (#52)."""

from __future__ import annotations

import datetime as dt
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
from server.core.verbs import ChangedFile, FeatureRef, FeatureWorkItem, OuterHostBindings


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

        # Tier 1 squash-merges via gh pr merge --squash, pinned to the classified sha
        ok = forge.merge_work(42, tier=TIER1_BATCH_MERGE, head_sha="abc123")
        self.assertTrue(ok.merged)
        self.assertEqual(
            runner.commands[0],
            ["gh", "pr", "merge", "42", "--repo", "steni/formann", "--squash", "--match-head-commit", "abc123"],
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

    def test_list_unarchived_features_queries_prs_only_for_all_terminal_candidates(self) -> None:
        graphql_resp = {
            "data": {
                "repository": {
                    "issues": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            {
                                "number": 2473,
                                "title": "Request log",
                                "state": "OPEN",
                                "labels": {"nodes": [{"name": "formann:feature"}, {"name": "formann:slug:request-log"}]},
                                "subIssues": {
                                    "pageInfo": {"hasNextPage": False},
                                    "nodes": [{"number": 2474, "state": "CLOSED", "stateReason": "COMPLETED"}],
                                },
                            },
                            {
                                "number": 2440,
                                "title": "Embeds",
                                "state": "OPEN",
                                "labels": {"nodes": [{"name": "formann:feature"}, {"name": "formann:slug:embeds"}]},
                                "subIssues": {
                                    "pageInfo": {"hasNextPage": False},
                                    "nodes": [
                                        {"number": 2441, "state": "CLOSED", "stateReason": "COMPLETED"},
                                        {"number": 2447, "state": "OPEN", "stateReason": None},
                                    ],
                                },
                            },
                        ],
                    }
                }
            }
        }
        runner = RecordedCliRunner(
            [
                (0, json.dumps(graphql_resp), ""),
                (0, json.dumps([{"number": 2477, "state": "MERGED"}]), ""),
            ]
        )
        forge = GitHubForgeBinding("omumuas/omumu", cmd_runner=runner)
        features = forge.list_unarchived_features()

        self.assertEqual(len(features), 2)
        self.assertEqual(features[0].slug, "request-log")
        self.assertEqual(features[0].merged_pr_number, 2477)
        self.assertFalse(features[0].has_open_pr)
        self.assertEqual(features[1].slug, "embeds")
        self.assertIsNone(features[1].merged_pr_number)
        # Only 1 gh pr list call (embeds was skipped because #2447 is still open)
        self.assertEqual(len(runner.commands), 2)
        self.assertIn("--head", runner.commands[1])
        self.assertIn("request-log", runner.commands[1])

    def test_archive_feature_closes_first_then_labels_then_comments(self) -> None:
        runner = RecordedCliRunner([(0, "", ""), (0, "", ""), (0, "", "")])
        forge = GitHubForgeBinding("omumuas/omumu", cmd_runner=runner)
        feat = FeatureRef(
            parent_number=2473,
            slug="request-log",
            title="Request log",
            parent_labels=("formann:feature", "formann:slug:request-log"),
            sub_issues=(FeatureWorkItem(number=2474, state="CLOSED", state_reason="COMPLETED"),),
            merged_pr_number=2477,
        )
        ok = forge.archive_feature(feat, now_utc=dt.datetime(2026, 12, 2, 18, 30, tzinfo=dt.timezone.utc))
        self.assertTrue(ok)
        self.assertEqual(
            runner.commands[0],
            ["gh", "issue", "close", "2473", "--repo", "omumuas/omumu", "--reason", "completed"],
        )
        self.assertEqual(
            runner.commands[1],
            ["gh", "issue", "edit", "2473", "--repo", "omumuas/omumu", "--add-label", "formann:archived"],
        )
        self.assertEqual(runner.commands[2][:4], ["gh", "issue", "comment", "2473"])
        self.assertIn("PR #2477 merged", runner.commands[2][-1])

    def test_archive_feature_aborts_before_labeling_if_close_fails(self) -> None:
        runner = RecordedCliRunner([(1, "", "api error")])
        forge = GitHubForgeBinding("omumuas/omumu", cmd_runner=runner)
        feat = FeatureRef(
            parent_number=2473,
            slug="request-log",
            title="Request log",
            merged_pr_number=2477,
        )
        self.assertFalse(forge.archive_feature(feat))
        self.assertEqual(len(runner.commands), 1)


if __name__ == "__main__":
    unittest.main()
