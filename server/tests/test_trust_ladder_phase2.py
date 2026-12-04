"""Integration tests for Trust Ladder Phase 2 (AUTO_MERGE_TIER1=1 & Auto-Merged Today Board receipt) (#56)."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
import tempfile
import unittest
from pathlib import Path

from server.bindings.board_notifier import BoardNotifierBinding
from server.bindings.github_forge import trust_config_from_env
from server.core.orchestrator import HostOrchestrator
from server.core.verbs import ChangedFile, OuterHostBindings, PullRequestRef
from server.tests.test_orchestrator import FakeForgeBinding, clean_proof


class TestTrustLadderPhase2(unittest.TestCase):
    def test_auto_merge_tier1_enabled_merges_and_persists_board_receipt_across_ticks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            board_path = tmp_path / "board.html"
            state_path = tmp_path / "state.json"

            pr_clean = PullRequestRef(
                number=301,
                title="Refactor helper utility",
                url="https://github.com/omumuas/omumu/pull/301",
                head_ref="helper",
                head_sha="abc301",
                files=(ChangedFile("src/Helper.java", 10, 2),),
                proof=clean_proof(),
                ci_checks=({"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"},),
            )
            forge = FakeForgeBinding(open_prs=[pr_clean], diffs={301: "+int a = 1;\n"}, opted_in=["helper"])
            notifier = BoardNotifierBinding(
                board_path=board_path,
                state_path=state_path,
                slack_sender=lambda _: True,
            )
            orch = HostOrchestrator(
                OuterHostBindings(forge=forge, board_notifier=notifier, repo="omumuas/omumu"),
                trust_config=trust_config_from_env({"AUTO_MERGE_TIER1": "1"}),
            )
            t1 = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc)
            out1 = orch.run_tick(alerts=[], now_utc=t1)

            self.assertEqual(forge.merged, ["301"])
            self.assertEqual(len(out1.auto_merged), 1)
            html1 = board_path.read_text(encoding="utf-8")
            self.assertIn("Auto-merged today (1)", html1)
            self.assertIn("#301", html1)
            self.assertIn("Refactor helper utility", html1)

            # Next tick (PR #301 is now closed/gone from open_prs; fresh orchestrator instance):
            # Auto-Merged Today receipt persists on the Board for the same day
            forge2 = FakeForgeBinding(open_prs=[], diffs={})
            orch2 = HostOrchestrator(
                OuterHostBindings(forge=forge2, board_notifier=notifier, repo="omumuas/omumu"),
                trust_config=trust_config_from_env({"AUTO_MERGE_TIER1": "1"}),
            )
            orch2.run_tick(alerts=[], now_utc=dt.datetime(2026, 12, 1, 9, 25, tzinfo=dt.timezone.utc))
            html2 = board_path.read_text(encoding="utf-8")
            self.assertIn("Auto-merged today (1)", html2)
            self.assertIn("#301", html2)

    def test_auto_merge_tier1_disabled_default_keeps_pr_in_batch_merge_lane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            board_path = tmp_path / "board.html"
            pr_clean = PullRequestRef(
                number=302,
                title="Safe cleanup",
                url="https://github.com/omumuas/omumu/pull/302",
                head_ref="feat/cleanup",
                files=(ChangedFile("src/Clean.java", 5, 1),),
                proof=clean_proof(),
            )
            forge = FakeForgeBinding(open_prs=[pr_clean], diffs={302: "+int b = 2;\n"})
            notifier = BoardNotifierBinding(
                board_path=board_path,
                state_path=tmp_path / "state.json",
                slack_sender=lambda _: True,
            )
            orch = HostOrchestrator(
                OuterHostBindings(forge=forge, board_notifier=notifier, repo="omumuas/omumu"),
                trust_config=trust_config_from_env({}),  # Default: AUTO_MERGE_TIER1=0
            )
            out = orch.run_tick(alerts=[], now_utc=dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc))
            self.assertEqual(forge.merged, [])
            self.assertEqual(len(out.board_state.tier1_batch_ready), 1)
            html_out = board_path.read_text(encoding="utf-8")
            self.assertIn("gh pr merge 302 --repo omumuas/omumu --squash", html_out)
            self.assertNotIn("Auto-merged today", html_out)

    def test_tier2_prs_never_auto_merge_under_any_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            board_path = tmp_path / "board.html"

            tier2_prs = [
                PullRequestRef(
                    number=401,
                    title="Billing update",
                    url="https://github.com/omumuas/omumu/pull/401",
                    head_ref="feat/billing",
                    files=(ChangedFile("src/StripeBilling.java", 4, 1),),
                    proof=clean_proof(),
                ),
                PullRequestRef(
                    number=402,
                    title="Auth filter",
                    url="https://github.com/omumuas/omumu/pull/402",
                    head_ref="feat/auth",
                    files=(ChangedFile("src/auth/SecurityConfig.java", 4, 1),),
                    proof=clean_proof(),
                ),
                PullRequestRef(
                    number=403,
                    title="Has human criterion",
                    url="https://github.com/omumuas/omumu/pull/403",
                    head_ref="feat/human",
                    files=(ChangedFile("src/Clean.java", 4, 1),),
                    proof={**clean_proof(), "human_criteria_remaining": ["Verify copy visually"]},
                ),
                PullRequestRef(
                    number=404,
                    title="Anti-gaming cheat",
                    url="https://github.com/omumuas/omumu/pull/404",
                    head_ref="feat/cheat",
                    files=(ChangedFile("src/CleanTest.java", 4, 1),),
                    proof=clean_proof(),
                ),
                PullRequestRef(
                    number=405,
                    title="Failed verification gate",
                    url="https://github.com/omumuas/omumu/pull/405",
                    head_ref="feat/fail",
                    files=(ChangedFile("src/Clean.java", 4, 1),),
                    proof={**clean_proof(), "status": "FAILED", "review_verdict": "FAIL"},
                ),
            ]
            diffs = {
                401: "+ok\n",
                402: "+ok\n",
                403: "+ok\n",
                404: '+@Disabled("skip")\n',
                405: "+ok\n",
            }
            # Opted in, checked and pinned: nothing but the Tier-2 reason stands between them and a merge.
            passed = ({"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"},)
            tier2_prs = [replace(pr, head_sha=f"sha-{pr.number}", ci_checks=passed) for pr in tier2_prs]
            forge = FakeForgeBinding(
                open_prs=tier2_prs, diffs=diffs, opted_in=[pr.head_ref for pr in tier2_prs]
            )
            notifier = BoardNotifierBinding(
                board_path=board_path,
                state_path=tmp_path / "state.json",
                slack_sender=lambda _: True,
            )
            orch = HostOrchestrator(
                OuterHostBindings(forge=forge, board_notifier=notifier, repo="omumuas/omumu"),
                trust_config=trust_config_from_env({"AUTO_MERGE_TIER1": "1"}),
            )
            out = orch.run_tick(alerts=[], now_utc=dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc))

            # Hard invariant: ZERO Tier-2 PRs merged
            self.assertEqual(forge.merged, [])
            self.assertEqual(out.auto_merged, [])
            self.assertEqual(len(out.board_state.tier2_human_eye), 5)


if __name__ == "__main__":
    unittest.main()
