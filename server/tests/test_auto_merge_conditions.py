"""Auto-merge happens only when every condition of ADR-0015 the Outer Host can see holds.

The flag alone merges nothing: the feature must be opted in, the consumer's
checks must have passed, the proof must be complete, the diff must be readable,
no protected path may be touched, and the merge is pinned to the classified sha.
"""

from __future__ import annotations

import datetime as dt
import unittest
from typing import Any, Sequence

from server.bindings.github_forge import GitHubForgeBinding, trust_config_from_env
from server.core.orchestrator import HostOrchestrator
from server.core.policy import (
    TIER1_AUTO_MERGE,
    TIER1_BATCH_MERGE,
    TIER2_HUMAN_EYE,
    TrustConfig,
    ci_checks_passed,
    evaluate_tier,
)
from server.core.verbs import (
    ChangedFile,
    IssueRef,
    MergeResult,
    OuterHostBindings,
    PublishedPr,
    PullRequestRef,
)

FLAG_ON = TrustConfig(auto_merge_tier1=True)
PASSED_CHECK = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}
CLEAN_FILES = [ChangedFile("src/Clean.java", 5, 1)]


def proof(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "issue_ref": "#100",
        "status": "PROVEN",
        "conventions_ok": True,
        "tests": {"passed": 12, "total": 12, "added": 2},
        "review_verdict": "PASS",
        "human_criteria_remaining": [],
        "evidence": {"ui_screenshots": []},
    }
    base.update(overrides)
    return base


def classify(**overrides: Any):
    args: dict[str, Any] = {
        "diff": "+int a = 1;\n",
        "changed_files": CLEAN_FILES,
        "proof": proof(),
        "trust_config": FLAG_ON,
        "opted_in": True,
        "checks_passed": True,
    }
    args.update(overrides)
    return evaluate_tier(**args)


class TestAutoMergeConditions(unittest.TestCase):
    def test_every_condition_holding_is_auto_merge(self) -> None:
        res = classify()
        self.assertEqual(res.tier, TIER1_AUTO_MERGE)
        self.assertEqual(res.auto_merge_withheld, ())

    def test_the_flag_alone_never_auto_merges(self) -> None:
        res = evaluate_tier(
            diff="+int a = 1;\n", changed_files=CLEAN_FILES, proof=proof(), trust_config=FLAG_ON
        )
        self.assertEqual(res.tier, TIER1_BATCH_MERGE)
        self.assertFalse(res.may_auto_merge)

    def test_a_feature_not_opted_in_waits_for_a_person_and_says_why(self) -> None:
        res = classify(opted_in=False)
        self.assertEqual(res.tier, TIER1_BATCH_MERGE)
        self.assertEqual(res.auto_merge_withheld, ("not opted into auto-merge",))

    def test_checks_that_have_not_passed_withhold_auto_merge(self) -> None:
        res = classify(checks_passed=False)
        self.assertEqual(res.tier, TIER1_BATCH_MERGE)
        self.assertEqual(res.auto_merge_withheld, ("checks have not passed",))

    def test_an_unreadable_diff_is_human_eye_not_a_clean_diff(self) -> None:
        res = classify(diff="", diff_available=False)
        self.assertEqual(res.tier, TIER2_HUMAN_EYE)
        self.assertIn("diff unavailable", res.reasons)

    def test_a_proof_without_test_counts_is_not_proven(self) -> None:
        incomplete = proof()
        del incomplete["tests"]
        res = classify(proof=incomplete)
        self.assertEqual(res.tier, TIER2_HUMAN_EYE)
        self.assertIn("tests not reported", res.reasons)

    def test_paths_that_judge_a_dispatch_or_run_on_the_host_are_human_eye(self) -> None:
        for path in (
            ".claude/agents/review-issue.md",
            ".claude/skills/implement/SKILL.md",
            ".claude/settings.json",
            ".claude/hooks/convention-check.sh",
            "runner/post-drain.md",
            "runner/open-pr.sh",
            "docs/formann/issue-tracker/BINDING.md",
        ):
            with self.subTest(path=path):
                res = classify(changed_files=[ChangedFile(path, 3, 1)])
                self.assertEqual(res.tier, TIER2_HUMAN_EYE)
                self.assertTrue(any("judges/host-code" in r for r in res.reasons), msg=res.reasons)

    def test_paths_the_consumer_declares_are_human_eye(self) -> None:
        cfg = trust_config_from_env(
            {"AUTO_MERGE_TIER1": "1", "AUTO_MERGE_PROTECTED_PATHS": r"^scripts/branch-review, ^scripts/review-loop/"}
        )
        res = classify(trust_config=cfg, changed_files=[ChangedFile("scripts/review-loop/branch-review.mjs", 3, 1)])
        self.assertEqual(res.tier, TIER2_HUMAN_EYE)
        self.assertTrue(any("consumer-protected" in r for r in res.reasons), msg=res.reasons)

        untouched = classify(trust_config=cfg)
        self.assertEqual(untouched.tier, TIER1_AUTO_MERGE)


class TestCiChecksPassed(unittest.TestCase):
    def test_no_checks_at_all_is_not_passed(self) -> None:
        self.assertFalse(ci_checks_passed(()))

    def test_all_completed_successfully_is_passed(self) -> None:
        checks = (
            PASSED_CHECK,
            {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SKIPPED"},
            {"__typename": "StatusContext", "state": "SUCCESS"},
        )
        self.assertTrue(ci_checks_passed(checks))

    def test_a_running_failed_or_pending_check_is_not_passed(self) -> None:
        for bad in (
            {"__typename": "CheckRun", "status": "IN_PROGRESS", "conclusion": ""},
            {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"__typename": "StatusContext", "state": "PENDING"},
            {},
        ):
            with self.subTest(check=bad):
                self.assertFalse(ci_checks_passed((PASSED_CHECK, bad)))


class RecordingForge:
    """A forge whose opt-ins, checks and diffs the test sets."""

    def __init__(
        self,
        open_prs: list[PullRequestRef],
        *,
        opted_in: Sequence[str] = (),
        diffs: dict[int, str | None] | None = None,
    ) -> None:
        self.open_prs = open_prs
        self.opted_in = set(opted_in)
        self.diffs = diffs or {}
        self.merged: list[tuple[str, str]] = []

    def auto_merge_opted_in(self, head_ref: str) -> bool:
        return head_ref in self.opted_in

    def merge_work(
        self, ref: str | int, *, tier: str, reasons: Sequence[str] = (), head_sha: str = ""
    ) -> MergeResult:
        self.merged.append((str(ref), head_sha))
        return MergeResult(ref=str(ref), merged=True)

    def list_open_prs(self) -> list[PullRequestRef]:
        return list(self.open_prs)

    def get_pr_diff(self, pr_number: int) -> str | None:
        return self.diffs.get(pr_number, "+ok\n")

    def list_issues(self, label: str) -> list[IssueRef]:
        return []

    def publish_proof(self, branch: str, proof_card: str, **kwargs: Any) -> PublishedPr:
        return PublishedPr(number=500, url="https://example.test/pull/500", branch=branch, created=True)


def clean_pr(number: int, head_ref: str, **overrides: Any) -> PullRequestRef:
    fields: dict[str, Any] = {
        "number": number,
        "title": f"PR {number}",
        "url": f"https://example.test/pull/{number}",
        "head_ref": head_ref,
        "head_sha": f"sha-{number}",
        "files": (ChangedFile("src/Helper.java", 8, 1),),
        "proof": proof(),
        "ci_checks": (PASSED_CHECK,),
    }
    fields.update(overrides)
    return PullRequestRef(**fields)


def tick(forge: RecordingForge, trust: TrustConfig = FLAG_ON):
    orch = HostOrchestrator(OuterHostBindings(forge=forge, repo="example/repo"), trust_config=trust)
    return orch.run_tick(now_utc=dt.datetime(2026, 12, 4, 11, 0, tzinfo=dt.timezone.utc))


class TestTickMergesOnlyOptedInFeatures(unittest.TestCase):
    def test_an_opted_in_clean_pull_request_is_merged_at_the_classified_sha(self) -> None:
        forge = RecordingForge([clean_pr(1, "feature-a")], opted_in=["feature-a"])
        out = tick(forge)
        self.assertEqual(forge.merged, [("1", "sha-1")])
        self.assertEqual([r.number for r in out.auto_merged], [1])

    def test_a_clean_pull_request_without_opt_in_is_never_merged(self) -> None:
        forge = RecordingForge([clean_pr(1, "feature-a")])
        out = tick(forge)
        self.assertEqual(forge.merged, [])
        ready = out.board_state.tier1_batch_ready
        self.assertEqual([p.number for p in ready], [1])
        self.assertEqual(ready[0].reasons, ("not opted into auto-merge",))

    def test_an_opted_in_pull_request_whose_checks_have_not_passed_is_not_merged(self) -> None:
        forge = RecordingForge([clean_pr(1, "feature-a", ci_checks=())], opted_in=["feature-a"])
        tick(forge)
        self.assertEqual(forge.merged, [])

    def test_an_opted_in_pull_request_whose_diff_cannot_be_read_is_human_eye(self) -> None:
        forge = RecordingForge([clean_pr(1, "feature-a")], opted_in=["feature-a"], diffs={1: None})
        out = tick(forge)
        self.assertEqual(forge.merged, [])
        self.assertEqual([p.number for p in out.board_state.tier2_human_eye], [1])

    def test_a_forge_that_cannot_say_who_opted_in_merges_nothing(self) -> None:
        class NoOptInForge(RecordingForge):
            auto_merge_opted_in = None  # type: ignore[assignment]

        forge = NoOptInForge([clean_pr(1, "feature-a")])
        tick(forge)
        self.assertEqual(forge.merged, [])

    def test_a_failing_opt_in_read_merges_nothing(self) -> None:
        class BrokenOptInForge(RecordingForge):
            def auto_merge_opted_in(self, head_ref: str) -> bool:
                raise RuntimeError("remote unreachable")

        forge = BrokenOptInForge([clean_pr(1, "feature-a")])
        tick(forge)
        self.assertEqual(forge.merged, [])

    def test_publishing_never_merges(self) -> None:
        forge = RecordingForge([], opted_in=["feature-a"])
        orch = HostOrchestrator(OuterHostBindings(forge=forge, repo="example/repo"), trust_config=FLAG_ON)
        out = orch.publish_and_classify(
            branch="feature-a",
            title="Clean",
            proof=proof(),
            proof_card="## Proof Card",
            diff="+int a = 1;\n",
            changed_files=CLEAN_FILES,
        )
        self.assertEqual(forge.merged, [])
        self.assertEqual(out.evaluation.tier, TIER1_BATCH_MERGE)
        self.assertIsNone(out.merge_result)


class TestGitHubForgeOptInAndPinnedMerge(unittest.TestCase):
    def forge(self, responses: dict[str, tuple[int, str, str]]):
        calls: list[list[str]] = []

        def run(cmd: Sequence[str], timeout: int = 25) -> tuple[int, str, str]:
            calls.append(list(cmd))
            for needle, response in responses.items():
                if needle in " ".join(cmd):
                    return response
            return (0, "", "")

        return GitHubForgeBinding("example/repo", cmd_runner=run), calls

    REF = "refs/formann/auto-merge/feature-a"
    COMMIT = "formann auto-merge opt-in\n\nfeature: feature-a\nparent: #12\ngranted-by: m\n"

    def opt_in_forge(self, **overrides: tuple[int, str, str]):
        """A forge whose remote holds feature-a's opt-in, granted for its unarchived parent #12."""
        labels = '{"labels": [{"name": "formann:feature"}, {"name": "formann:slug:feature-a"}]}'
        responses = {
            "ls-remote": (0, f"abc123\t{self.REF}\n", ""),
            "git/commits/abc123": (0, self.COMMIT, ""),
            "issue view 12": (0, labels, ""),
        }
        responses.update(overrides)
        return self.forge(responses)

    def test_opt_in_is_the_exact_ref_granted_for_the_features_own_parent(self) -> None:
        forge, calls = self.opt_in_forge()
        self.assertTrue(forge.auto_merge_opted_in("feature-a"))
        self.assertEqual(calls[0], ["git", "ls-remote", "origin", self.REF])

    def test_no_ref_a_longer_ref_or_an_unreadable_remote_is_not_opted_in(self) -> None:
        for response in (
            (0, "", ""),
            (0, "abc123\trefs/formann/auto-merge/feature-a-2\n", ""),
            (128, "", "fatal: unable to access"),
        ):
            with self.subTest(response=response):
                forge, _ = self.opt_in_forge(**{"ls-remote": response})
                self.assertFalse(forge.auto_merge_opted_in("feature-a"))

    def test_an_opt_in_left_by_an_earlier_feature_of_the_slug_opts_nothing_in(self) -> None:
        archived = (
            '{"labels": [{"name": "formann:feature"}, {"name": "formann:slug:feature-a"},'
            ' {"name": "formann:archived"}]}'
        )
        other_slug = '{"labels": [{"name": "formann:feature"}, {"name": "formann:slug:feature-b"}]}'
        not_a_feature = '{"labels": [{"name": "formann:slug:feature-a"}]}'
        for name, override in (
            ("its parent is archived", {"issue view 12": (0, archived, "")}),
            ("its parent is another feature's", {"issue view 12": (0, other_slug, "")}),
            ("its parent is no feature parent", {"issue view 12": (0, not_a_feature, "")}),
            ("its parent cannot be read", {"issue view 12": (1, "", "HTTP 502")}),
            ("it records no parent", {"git/commits/abc123": (0, "formann auto-merge opt-in\n\nfeature: feature-a\n", "")}),
            ("its commit cannot be read", {"git/commits/abc123": (1, "", "HTTP 404")}),
        ):
            with self.subTest(name):
                forge, _ = self.opt_in_forge(**override)
                self.assertFalse(forge.auto_merge_opted_in("feature-a"))

    def test_a_head_that_is_not_a_feature_slug_is_not_opted_in_and_asks_nothing(self) -> None:
        for head in ("steni/ad-hoc", "", "feature a", "../x", "-f"):
            with self.subTest(head=head):
                forge, calls = self.forge({})
                self.assertFalse(forge.auto_merge_opted_in(head))
                self.assertEqual(calls, [])

    def test_merge_is_pinned_to_the_classified_sha(self) -> None:
        forge, calls = self.forge({})
        result = forge.merge_work(42, tier=TIER1_AUTO_MERGE, head_sha="abc123")
        self.assertTrue(result.merged)
        self.assertEqual(
            calls[0],
            ["gh", "pr", "merge", "42", "--repo", "example/repo", "--squash", "--match-head-commit", "abc123"],
        )

    def test_merge_without_a_sha_is_refused(self) -> None:
        forge, calls = self.forge({})
        result = forge.merge_work(42, tier=TIER1_AUTO_MERGE)
        self.assertFalse(result.merged)
        self.assertEqual(calls, [])

    def test_a_failed_diff_fetch_is_no_diff_not_an_empty_one(self) -> None:
        forge, _ = self.forge({"pr diff": (1, "", "HTTP 502")})
        self.assertIsNone(forge.get_pr_diff(42))

    def test_open_pull_requests_carry_their_head_sha(self) -> None:
        listed = '[{"number": 7, "title": "t", "url": "u", "headRefName": "feature-a", "headRefOid": "abc123"}]'
        forge, calls = self.forge({"pr list": (0, listed, "")})
        self.assertEqual(forge.list_open_prs()[0].head_sha, "abc123")
        self.assertIn("headRefOid", calls[0][calls[0].index("--json") + 1])


if __name__ == "__main__":
    unittest.main()
