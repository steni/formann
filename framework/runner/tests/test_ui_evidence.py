#!/usr/bin/env python3
"""Tests for consolidated in-sandbox review and conditional localhost UI-evidence hook (#50)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

RUNNER_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RUNNER_DIR))

import proof  # noqa: E402
import ui_evidence  # noqa: E402


class TestUiEvidenceHook(unittest.TestCase):
    def test_ui_diff_matches_globs_and_invokes_hook_with_sanitized_env(self) -> None:
        cfg = ui_evidence.UiEvidenceConfig(
            ui_globs=("webapp/src/main/resources/templates/**/*.html", "**/*.css"),
            command=("node", "scripts/capture-ui.mjs"),
        )
        changed = [
            "webapp/src/main/java/FooService.java",
            "webapp/src/main/resources/templates/checkout/form.html",
        ]
        self.assertTrue(ui_evidence.should_run_ui_evidence(changed, cfg.ui_globs))
        self.assertTrue(ui_evidence.shouldRunUiEvidence(changed, cfg.ui_globs))

        calls: list[dict] = []

        def fake_runner(cmd, cwd, env, timeout):
            calls.append({"cmd": list(cmd), "env": dict(env), "timeout": timeout})
            return (
                0,
                json.dumps(
                    {
                        "screenshots": [
                            "artifacts/ui/happy-path.png",
                            "artifacts/ui/error-state.png",
                        ]
                    }
                ),
                "",
            )

        res = ui_evidence.run_ui_evidence_hook(changed, cfg, runner=fake_runner)
        self.assertTrue(res.invoked)
        self.assertTrue(res.ok)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["env"].get("FORMANN_UI_LOCALHOST_ONLY"), "1")
        # Ensure no GitHub/Slack/cloud credentials leak into hook env
        for key in calls[0]["env"]:
            self.assertFalse(key.startswith("GH_"))
            self.assertFalse(key.startswith("GITHUB_"))
            self.assertFalse(key.startswith("SLACK_"))
        self.assertEqual(
            res.screenshots,
            ("artifacts/ui/happy-path.png", "artifacts/ui/error-state.png"),
        )

        # Attach captured screenshots into PROOF.json and Proof Card
        doc = proof.produce_proof(
            issue_ref="#50",
            conventions_ok=True,
            tests_passed=10,
            tests_total=10,
            review_checks=proof.ReviewChecks(code="PASS", security="PASS", a11y="PASS"),
            ui_screenshots=res.screenshots,
        )
        self.assertEqual(doc.status, "PROVEN")
        self.assertEqual(
            doc.evidence.ui_screenshots,
            ("artifacts/ui/happy-path.png", "artifacts/ui/error-state.png"),
        )
        card = proof.render_proof_card(doc)
        self.assertIn("`artifacts/ui/happy-path.png`", card)
        self.assertIn("`artifacts/ui/error-state.png`", card)

    def test_backend_and_doc_only_diff_skips_ui_hook_with_zero_invocations(self) -> None:
        cfg = ui_evidence.UiEvidenceConfig(
            ui_globs=ui_evidence.DEFAULT_UI_GLOBS,
            command=("npx", "playwright", "test"),
        )
        changed = [
            "webapp/src/main/java/OrderService.java",
            "webapp/src/test/java/OrderServiceTest.java",
            "README.md",
        ]
        self.assertFalse(ui_evidence.should_run_ui_evidence(changed, cfg.ui_globs))

        invoked = False

        def failing_if_called(cmd, cwd, env, timeout):
            nonlocal invoked
            invoked = True
            return 1, "", "should never be called"

        res = ui_evidence.run_ui_evidence_hook(changed, cfg, runner=failing_if_called)
        self.assertFalse(invoked)
        self.assertFalse(res.invoked)
        self.assertTrue(res.ok)
        self.assertEqual(res.screenshots, ())

    def test_consolidated_review_checks_propagate_to_proof_and_refuse_proven_on_fail(self) -> None:
        # Clean consolidated review (a11y SKIPPED on backend-only change)
        parsed = proof.parse_review_checks(
            "Verification summary: checked code and security.\n"
            "review_checks: code=PASS security=PASS a11y=SKIPPED\n"
        )
        self.assertEqual(
            parsed,
            proof.ReviewChecks(code="PASS", security="PASS", a11y="SKIPPED"),
        )
        doc_ok = proof.produce_proof(
            issue_ref="#50",
            conventions_ok=True,
            tests_passed=5,
            tests_total=5,
            review_checks=parsed,
        )
        self.assertEqual(doc_ok.status, "PROVEN")
        self.assertEqual(doc_ok.review_verdict, "PASS")
        card = proof.render_proof_card(doc_ok)
        self.assertIn("code `PASS` · security `PASS` · a11y `SKIPPED`", card)

        # Security FAIL forces FAILED even if caller passed review_verdict="PASS"
        doc_sec_fail = proof.produce_proof(
            issue_ref="#50",
            conventions_ok=True,
            tests_passed=5,
            tests_total=5,
            review_verdict="PASS",
            review_checks=proof.ReviewChecks(code="PASS", security="FAIL", a11y="PASS"),
        )
        self.assertEqual(doc_sec_fail.status, "FAILED")
        self.assertEqual(doc_sec_fail.review_verdict, "FAIL")

        # Accessibility FAIL refuses PROVEN in validate_proof too
        tampered = doc_sec_fail.to_dict()
        tampered["status"] = "PROVEN"
        tampered["review_verdict"] = "PASS"
        tampered["review_checks"] = {"code": "PASS", "security": "PASS", "a11y": "FAIL"}
        errors = proof.validate_proof(tampered)
        self.assertTrue(any("review_checks.a11y" in e for e in errors))

    def test_hook_failure_reports_error_cleanly(self) -> None:
        cfg = ui_evidence.UiEvidenceConfig(
            ui_globs=("**/*.tsx",),
            command=("npm", "run", "ui:evidence"),
        )
        res = ui_evidence.run_ui_evidence_hook(
            ["src/App.tsx"],
            cfg,
            runner=lambda *_: (1, "", "localhost:3000 connection refused"),
        )
        self.assertTrue(res.invoked)
        self.assertFalse(res.ok)
        self.assertIn("connection refused", res.error)


if __name__ == "__main__":
    unittest.main()
