"""State-machine integration tests for HostOrchestrator using in-memory fake Bindings (#51)."""

from __future__ import annotations

import datetime as dt
import unittest
from typing import Any, Sequence

from server.core.orchestrator import HostOrchestrator, is_feature_ready_to_archive
from server.core.policy import (
    TIER1_AUTO_MERGE,
    TIER1_BATCH_MERGE,
    TIER2_HUMAN_EYE,
    TrustConfig,
)
from server.core.verbs import (
    BoardState,
    ChangedFile,
    DiagnosisResult,
    FeatureRef,
    FeatureWorkItem,
    HealthAlert,
    IssueRef,
    MergeResult,
    OuterHostBindings,
    PublishedPr,
    PullRequestRef,
)


class FakeForgeBinding:
    def __init__(
        self,
        open_prs: list[PullRequestRef] | None = None,
        diffs: dict[int, str] | None = None,
        issues_by_label: dict[str, list[IssueRef]] | None = None,
        opted_in: Sequence[str] = (),
    ) -> None:
        self.opted_in = set(opted_in)
        self.open_prs = list(open_prs or [])
        self.diffs = dict(diffs or {})
        self.issues_by_label = dict(issues_by_label or {})
        self.published: list[dict[str, Any]] = []
        self.merged: list[str] = []
        self._next_pr = 500

    def publish_proof(
        self,
        branch: str,
        proof_card: str,
        *,
        audit_trail: str = "",
        title: str = "",
        base: str = "main",
        draft: bool = False,
    ) -> PublishedPr:
        num = self._next_pr
        self._next_pr += 1
        self.published.append(
            {
                "number": num,
                "branch": branch,
                "proof_card": proof_card,
                "audit_trail": audit_trail,
                "title": title,
                "base": base,
                "draft": draft,
            }
        )
        return PublishedPr(
            number=num,
            url=f"https://github.com/example/repo/pull/{num}",
            branch=branch,
            created=True,
        )

    def auto_merge_opted_in(self, head_ref: str) -> bool:
        return head_ref in self.opted_in

    def merge_work(
        self, ref: str | int, *, tier: str, reasons: Sequence[str] = (), head_sha: str = ""
    ) -> MergeResult:
        if tier == TIER2_HUMAN_EYE:
            return MergeResult(ref=str(ref), merged=False, reason="refused Tier 2")
        self.merged.append(str(ref))
        return MergeResult(ref=str(ref), merged=True)

    def list_open_prs(self) -> list[PullRequestRef]:
        return list(self.open_prs)

    def get_pr_diff(self, pr_number: int) -> str:
        return self.diffs.get(pr_number, "")

    def list_issues(self, label: str) -> list[IssueRef]:
        return list(self.issues_by_label.get(label, []))

    def create_needs_triage_issue(
        self,
        *,
        title: str,
        body: str,
        category: str,
        source: str,
        idempotency_key: str,
    ) -> IssueRef:
        return IssueRef(number=999, title=title, url="https://github.com/example/repo/issues/999")


class FakeBoardNotifierBinding:
    def __init__(self) -> None:
        self.calls: list[BoardState] = []

    def surface_for_human(
        self,
        board_state: BoardState,
        alerts: Sequence[HealthAlert],
        now_utc: dt.datetime,
    ) -> dict[str, Any]:
        self.calls.append(board_state)
        return {"surfaced": True}


class FakeDiagnostics:
    def __init__(self) -> None:
        self.invocations: list[str] = []

    def diagnose_unknown_stop(self, run_id: str, log_tail: str) -> DiagnosisResult | None:
        self.invocations.append(run_id)
        return DiagnosisResult(
            run_id=run_id,
            hypothesis="Container OOM-killed during test compilation.",
            next_step="Increase Docker memory limit on smia and re-run.",
        )


def clean_proof() -> dict[str, Any]:
    return {
        "issue_ref": "#100",
        "status": "PROVEN",
        "conventions_ok": True,
        "tests": {"passed": 12, "total": 12, "added": 2},
        "review_verdict": "PASS",
        "human_criteria_remaining": [],
        "evidence": {"ui_screenshots": []},
    }


class TestHostOrchestrator(unittest.TestCase):
    def test_publish_tier1_phase1_does_not_auto_merge(self) -> None:
        forge = FakeForgeBinding()
        orch = HostOrchestrator(OuterHostBindings(forge=forge, repo="example/repo"))
        out = orch.publish_and_classify(
            branch="feature/clean",
            title="Clean refactor",
            proof=clean_proof(),
            proof_card="## Proof Card",
            diff="+int a = 1;\n",
            changed_files=[ChangedFile("src/Clean.java", 5, 1)],
        )
        self.assertEqual(out.evaluation.tier, TIER1_BATCH_MERGE)
        self.assertEqual(len(forge.published), 1)
        self.assertEqual(forge.merged, [])
        self.assertIsNone(out.auto_merged_receipt)

    def test_publish_with_the_flag_on_classifies_and_leaves_merging_to_the_tick(self) -> None:
        forge = FakeForgeBinding(opted_in=["feature/clean"])
        orch = HostOrchestrator(
            OuterHostBindings(forge=forge, repo="example/repo"),
            trust_config=TrustConfig(auto_merge_tier1=True),
        )
        out = orch.publish_and_classify(
            branch="feature/clean",
            title="Clean refactor",
            proof=clean_proof(),
            proof_card="## Proof Card",
            diff="+int a = 1;\n",
            changed_files=[ChangedFile("src/Clean.java", 5, 1)],
        )
        self.assertEqual(out.evaluation.tier, TIER1_BATCH_MERGE)
        self.assertEqual(len(forge.published), 1)
        self.assertEqual(forge.merged, [])
        self.assertIsNone(out.auto_merged_receipt)
        self.assertEqual(orch.auto_merged_for_date("2026-12-01"), ())

    def test_tier2_never_auto_merges_even_when_flag_enabled(self) -> None:
        forge = FakeForgeBinding()
        orch = HostOrchestrator(
            OuterHostBindings(forge=forge, repo="example/repo"),
            trust_config=TrustConfig(auto_merge_tier1=True),
        )
        out = orch.publish_and_classify(
            branch="feature/billing",
            title="Stripe webhook tweak",
            proof=clean_proof(),
            proof_card="## Proof Card",
            diff="+// billing\n",
            changed_files=[ChangedFile("src/StripeBilling.java", 5, 1)],
        )
        self.assertEqual(out.evaluation.tier, TIER2_HUMAN_EYE)
        self.assertEqual(forge.merged, [])
        self.assertIsNone(out.merge_result)

    def test_run_tick_routes_prs_returned_issues_and_unknown_stop_diagnosis(self) -> None:
        prs = [
            PullRequestRef(
                number=101,
                title="Clean helper",
                url="https://github.com/example/repo/pull/101",
                head_ref="feat/clean",
                files=(ChangedFile("src/Helper.java", 8, 1),),
                proof=clean_proof(),
            ),
            PullRequestRef(
                number=102,
                title="Payment checkout",
                url="https://github.com/example/repo/pull/102",
                head_ref="feat/pay",
                files=(ChangedFile("src/CheckoutService.java", 8, 1),),
                proof=clean_proof(),
            ),
            PullRequestRef(
                number=103,
                title="WIP draft",
                url="https://github.com/example/repo/pull/103",
                head_ref="feat/wip",
                is_draft=True,
            ),
        ]
        issues = {
            "formann:status:ready-for-human": [
                IssueRef(number=77, title="Needs human decision", url="https://github.com/example/repo/issues/77")
            ],
            "formann:status:needs-triage": [
                IssueRef(
                    number=88,
                    title="Fix checkout 500 error",
                    url="https://github.com/example/repo/issues/88",
                    labels=("formann:category:bug",),
                )
            ],
        }
        forge = FakeForgeBinding(open_prs=prs, diffs={101: "+ok\n", 102: "+ok\n"}, issues_by_label=issues)
        board = FakeBoardNotifierBinding()
        diag = FakeDiagnostics()
        orch = HostOrchestrator(
            OuterHostBindings(forge=forge, board_notifier=board, diagnostics=diag, repo="example/repo"),
            trust_config=TrustConfig(auto_merge_tier1=False),
        )
        alerts = [
            HealthAlert(
                key="host:runner-down:smia",
                severity="error",
                title="Runner down",
                detail="stopped",
                action="restart",
                known_failure=True,
            ),
            HealthAlert(
                key="host:unknown-stop:smia:run-42",
                severity="error",
                title="Unknown stop",
                detail="exited 137",
                action="inspect",
                run_id="run-42",
                known_failure=False,
                log_tail="Killed (signal 9)",
            ),
        ]
        tick = orch.run_tick(alerts=alerts, now_utc=dt.datetime(2026, 12, 1, 11, 0, tzinfo=dt.timezone.utc))

        self.assertEqual(len(tick.board_state.tier1_batch_ready), 1)
        self.assertEqual(tick.board_state.tier1_batch_ready[0].number, 101)
        self.assertEqual(len(tick.board_state.tier2_human_eye), 1)
        self.assertEqual(tick.board_state.tier2_human_eye[0].number, 102)
        self.assertEqual(tick.board_state.draft_count, 1)
        self.assertEqual(len(tick.board_state.returned_to_human), 1)
        self.assertEqual(len(tick.board_state.triage_priority), 1)
        # Only the unknown failure triggered diagnosis (known failure bypassed)
        self.assertEqual(diag.invocations, ["run-42"])
        self.assertEqual(len(tick.diagnoses), 1)
        self.assertEqual(len(board.calls), 1)

    def test_auto_archive_predicate_enforces_all_safety_invariants(self) -> None:
        done = FeatureWorkItem(number=11, state="CLOSED", state_reason="COMPLETED")
        wontfix = FeatureWorkItem(number=12, state="CLOSED", state_reason="NOT_PLANNED")
        still_open = FeatureWorkItem(number=13, state="OPEN", state_reason="")

        # Happy path: all sub-issues terminal + PR merged + no open PR
        ready = FeatureRef(
            parent_number=10,
            slug="clean-feature",
            title="Clean",
            parent_labels=("formann:feature", "formann:slug:clean-feature"),
            sub_issues=(done, wontfix),
            merged_pr_number=99,
            has_open_pr=False,
        )
        self.assertTrue(is_feature_ready_to_archive(ready))

        # Blocked: one sub-issue still open (e.g. HITL check in prod)
        self.assertFalse(
            is_feature_ready_to_archive(
                FeatureRef(
                    parent_number=10,
                    slug="partial",
                    title="Partial",
                    parent_labels=("formann:feature", "formann:slug:partial"),
                    sub_issues=(done, still_open),
                    merged_pr_number=99,
                )
            )
        )

        # Blocked: PR not yet merged
        self.assertFalse(
            is_feature_ready_to_archive(
                FeatureRef(
                    parent_number=10,
                    slug="unmerged",
                    title="Unmerged",
                    parent_labels=("formann:feature", "formann:slug:unmerged"),
                    sub_issues=(done,),
                    merged_pr_number=None,
                )
            )
        )

        # Blocked: merged PR exists, but a follow-up PR is still open on the same slug
        self.assertFalse(is_feature_ready_to_archive(ready, open_pr_heads=frozenset({"clean-feature"})))
        self.assertFalse(
            is_feature_ready_to_archive(
                FeatureRef(
                    parent_number=10,
                    slug="reopened",
                    title="Reopened",
                    parent_labels=("formann:feature", "formann:slug:reopened"),
                    sub_issues=(done,),
                    merged_pr_number=99,
                    has_open_pr=True,
                )
            )
        )

        # Blocked: open work-item parent (0 sub-issues, parent itself still open with status)
        self.assertFalse(
            is_feature_ready_to_archive(
                FeatureRef(
                    parent_number=10,
                    slug="work-item",
                    title="Work item",
                    parent_state="OPEN",
                    parent_labels=("formann:feature", "formann:slug:work-item", "formann:status:ready-for-human"),
                    sub_issues=(),
                    merged_pr_number=99,
                )
            )
        )

        # Blocked: empty open PRD waiting for /to-issues
        self.assertFalse(
            is_feature_ready_to_archive(
                FeatureRef(
                    parent_number=10,
                    slug="empty-prd",
                    title="Empty",
                    parent_state="OPEN",
                    parent_labels=("formann:feature", "formann:slug:empty-prd"),
                    sub_issues=(),
                    merged_pr_number=99,
                )
            )
        )

        # Blocked: truncated sub-issues pagination
        self.assertFalse(
            is_feature_ready_to_archive(
                FeatureRef(
                    parent_number=10,
                    slug="huge",
                    title="Huge",
                    parent_labels=("formann:feature", "formann:slug:huge"),
                    sub_issues=(done,),
                    has_more_sub_issues=True,
                    merged_pr_number=99,
                )
            )
        )

    def test_run_tick_auto_archives_only_merged_terminal_features(self) -> None:
        done = FeatureWorkItem(number=201, state="CLOSED", state_reason="COMPLETED")
        open_sub = FeatureWorkItem(number=301, state="OPEN", state_reason="")

        class ArchivingFakeForge(FakeForgeBinding):
            def __init__(self, features: list[FeatureRef], **kwargs: Any) -> None:
                super().__init__(**kwargs)
                self._features = features
                self.archived: list[int] = []

            def list_unarchived_features(self) -> list[FeatureRef]:
                return list(self._features)

            def archive_feature(self, feature: FeatureRef, *, now_utc: dt.datetime | None = None) -> bool:
                self.archived.append(feature.parent_number)
                return True

        forge = ArchivingFakeForge(
            features=[
                FeatureRef(
                    parent_number=200,
                    slug="done-and-merged",
                    title="Done",
                    parent_labels=("formann:feature", "formann:slug:done-and-merged"),
                    sub_issues=(done,),
                    merged_pr_number=410,
                ),
                FeatureRef(
                    parent_number=300,
                    slug="hitl-remaining",
                    title="HITL",
                    parent_labels=("formann:feature", "formann:slug:hitl-remaining"),
                    sub_issues=(done, open_sub),
                    merged_pr_number=411,
                ),
            ]
        )
        orch = HostOrchestrator(OuterHostBindings(forge=forge, repo="example/repo"))
        tick = orch.run_tick(now_utc=dt.datetime(2026, 12, 2, 18, 0, tzinfo=dt.timezone.utc))

        self.assertEqual(forge.archived, [200])
        self.assertEqual(len(tick.archived_features), 1)
        self.assertEqual(tick.archived_features[0].slug, "done-and-merged")
        self.assertEqual(tick.archived_features[0].merged_pr_number, 410)


if __name__ == "__main__":
    unittest.main()
