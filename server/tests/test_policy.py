"""Pure unit tests for the RADAR Policy Engine and anti-gaming gate (#51)."""

from __future__ import annotations

import unittest

from server.core.policy import (
    TIER1_AUTO_MERGE,
    TIER1_BATCH_MERGE,
    TIER2_HUMAN_EYE,
    TIER_DRAFT,
    TrustConfig,
    evaluate_tier,
    evaluateTier,
)
from server.core.verbs import ChangedFile


def make_proof(**overrides) -> dict:
    base = {
        "issue_ref": "#51",
        "status": "PROVEN",
        "conventions_ok": True,
        "tests": {"passed": 10, "total": 10, "added": 2},
        "review_verdict": "PASS",
        "human_criteria_remaining": [],
        "evidence": {"ui_screenshots": []},
    }
    base.update(overrides)
    return base


class TestRadarPolicyEngine(unittest.TestCase):
    def test_trust_config_defaults_to_auto_merge_disabled(self) -> None:
        cfg = TrustConfig()
        self.assertFalse(cfg.auto_merge_tier1)

    def test_clean_proven_pr_is_tier1_batch_merge_by_default(self) -> None:
        res = evaluate_tier(
            diff="+int x = 1;\n",
            changed_files=[ChangedFile("webapp/src/main/java/FooService.java", 10, 2)],
            proof=make_proof(),
        )
        self.assertEqual(res.tier, TIER1_BATCH_MERGE)
        self.assertEqual(res.reasons, ())
        self.assertTrue(res.is_tier1)
        self.assertFalse(res.may_auto_merge)

    def test_clean_proven_pr_is_tier1_auto_merge_when_enabled_opted_in_and_checked(self) -> None:
        res = evaluateTier(
            diff="+int x = 1;\n",
            changed_files=[ChangedFile("webapp/src/main/java/FooService.java", 10, 2)],
            proof=make_proof(),
            trust_config=TrustConfig(auto_merge_tier1=True),
            opted_in=True,
            checks_passed=True,
        )
        self.assertEqual(res.tier, TIER1_AUTO_MERGE)
        self.assertTrue(res.may_auto_merge)

    def test_draft_pr_classifies_as_draft(self) -> None:
        res = evaluate_tier(
            diff="",
            changed_files=[],
            proof=None,
            is_draft=True,
        )
        self.assertEqual(res.tier, TIER_DRAFT)

    def test_author_filename_does_not_false_positive_on_auth(self) -> None:
        res = evaluate_tier(
            diff="+assertTrue(true);\n",
            changed_files=[
                ChangedFile(
                    "webapp/src/test/java/no/teknomade/omumu/invite/InvitePageAuthorTest.java",
                    20,
                    0,
                )
            ],
            proof=make_proof(),
        )
        self.assertEqual(res.tier, TIER1_BATCH_MERGE)
        self.assertEqual(res.tier2_paths, ())

    def test_all_tier2_path_lock_categories_demote_pr(self) -> None:
        cases = [
            ("money/billing", "webapp/src/main/java/StripeCheckoutService.java"),
            ("auth/security", "webapp/src/main/java/auth/OAuthTokenFilter.java"),
            ("ci/gate-config", ".github/workflows/ci.yml"),
            ("public-copy/legal", "webapp/src/main/resources/templates/salespage/hero.html"),
        ]
        for expected_label, path in cases:
            with self.subTest(category=expected_label):
                res = evaluate_tier(
                    diff="+// change\n",
                    changed_files=[ChangedFile(path, 5, 1)],
                    proof=make_proof(),
                    trust_config=TrustConfig(auto_merge_tier1=True),
                )
                self.assertEqual(res.tier, TIER2_HUMAN_EYE)
                self.assertTrue(
                    any(expected_label in r for r in res.reasons),
                    msg=f"Expected {expected_label} in {res.reasons}",
                )

    def test_human_criteria_remaining_forces_tier2_human_eye(self) -> None:
        res = evaluate_tier(
            diff="+int x = 1;\n",
            changed_files=[ChangedFile("webapp/src/main/java/Clean.java", 5, 0)],
            proof=make_proof(human_criteria_remaining=["Verify layout on iPhone Safari"]),
            trust_config=TrustConfig(auto_merge_tier1=True),
        )
        self.assertEqual(res.tier, TIER2_HUMAN_EYE)
        self.assertTrue(any("human criteria remaining (1)" in r for r in res.reasons))

    def test_failed_proof_forces_tier2_human_eye(self) -> None:
        res = evaluate_tier(
            diff="+int x = 1;\n",
            changed_files=[ChangedFile("webapp/src/main/java/Clean.java", 5, 0)],
            proof=make_proof(status="FAILED", review_verdict="FAIL"),
            trust_config=TrustConfig(auto_merge_tier1=True),
        )
        self.assertEqual(res.tier, TIER2_HUMAN_EYE)
        self.assertTrue(any("proof status=FAILED" in r for r in res.reasons))
        self.assertTrue(any("review=FAIL" in r for r in res.reasons))

    def test_anti_gaming_catches_skipped_tests(self) -> None:
        for snippet in (
            '+@Disabled("flaky")\n',
            "+@pytest.mark.skip(reason='later')\n",
            "+it.skip('broken', () => {});\n",
        ):
            with self.subTest(snippet=snippet.strip()):
                res = evaluate_tier(
                    diff=snippet,
                    changed_files=[ChangedFile("webapp/src/test/java/FooTest.java", 2, 0)],
                    proof=make_proof(),
                    trust_config=TrustConfig(auto_merge_tier1=True),
                )
                self.assertEqual(res.tier, TIER2_HUMAN_EYE)
                self.assertIn("skipped test added", res.anti_gaming_flags)

    def test_anti_gaming_catches_linter_suppressions(self) -> None:
        for snippet in (
            '+@SuppressWarnings("unchecked")\n',
            "+x = 1  # noqa\n",
            "+// eslint-disable-next-line\n",
        ):
            with self.subTest(snippet=snippet.strip()):
                res = evaluate_tier(
                    diff=snippet,
                    changed_files=[ChangedFile("webapp/src/main/java/Foo.java", 2, 0)],
                    proof=make_proof(),
                )
                self.assertEqual(res.tier, TIER2_HUMAN_EYE)
                self.assertIn("linter/check suppression added", res.anti_gaming_flags)

    def test_anti_gaming_catches_large_net_test_deletion(self) -> None:
        res = evaluate_tier(
            diff="",
            changed_files=[ChangedFile("webapp/src/test/java/FooTest.java", 2, 35)],
            proof=make_proof(),
        )
        self.assertEqual(res.tier, TIER2_HUMAN_EYE)
        self.assertTrue(any("net test deletion" in f for f in res.anti_gaming_flags))


if __name__ == "__main__":
    unittest.main()
