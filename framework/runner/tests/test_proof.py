#!/usr/bin/env python3
"""Tests for the Sandbox Proof Producer (#49)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNNER_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RUNNER_DIR))

import proof  # noqa: E402


class TestProofProducer(unittest.TestCase):
    def test_valid_proven_document_emits_all_three_artifacts(self) -> None:
        doc = proof.produce_proof(
            issue_ref="#49",
            conventions_ok=True,
            tests_passed=12,
            tests_total=12,
            tests_added=4,
            review_verdict="PASS",
            human_criteria_remaining=[],
        )
        self.assertEqual(doc.status, "PROVEN")
        self.assertEqual(proof.validate_proof(doc), [])

        with tempfile.TemporaryDirectory() as tmp:
            out = proof.emit_proof_artifacts(
                Path(tmp),
                doc,
                runner_log="[12:00:00] #49 implement -> done",
                review_output="Verification summary: clean",
                test_output="12 tests, 0 failures",
            )
            self.assertTrue(out["proof_json"].is_file())
            self.assertTrue(out["proof_card"].is_file())
            self.assertTrue(out["audit_trail"].is_file())

            loaded = json.loads(out["proof_json"].read_text(encoding="utf-8"))
            self.assertEqual(loaded["status"], "PROVEN")
            self.assertEqual(loaded["tests"], {"passed": 12, "total": 12, "added": 4})
            self.assertEqual(proof.validate_proof(loaded), [])

            card = out["proof_card"].read_text(encoding="utf-8")
            self.assertIn("## Proof Card — `#49` [PROVEN]", card)
            self.assertIn("Conventions `PASS`", card)
            self.assertIn("12/12 passed (+4 added)", card)

            audit = out["audit_trail"].read_text(encoding="utf-8")
            self.assertIn("<details>", audit)
            self.assertIn("<summary>Audit Trail", audit)
            self.assertIn("Verification summary: clean", audit)
            self.assertIn("12 tests, 0 failures", audit)

    def test_failing_conventions_refuses_proven(self) -> None:
        doc = proof.produce_proof(
            issue_ref="#49",
            conventions_ok=False,
            tests_passed=10,
            tests_total=10,
            review_verdict="PASS",
        )
        self.assertEqual(doc.status, "FAILED")

        tampered = doc.to_dict()
        tampered["status"] = "PROVEN"
        errors = proof.validate_proof(tampered)
        self.assertTrue(any("cannot mark status PROVEN" in e for e in errors))

    def test_failing_tests_refuses_proven(self) -> None:
        doc = proof.produce_proof(
            issue_ref="#49",
            conventions_ok=True,
            tests_passed=9,
            tests_total=10,
            review_verdict="PASS",
        )
        self.assertEqual(doc.status, "FAILED")

        tampered = doc.to_dict()
        tampered["status"] = "PROVEN"
        errors = proof.validate_proof(tampered)
        self.assertTrue(any("tests failing" in e for e in errors))

    def test_non_pass_review_verdict_refuses_proven(self) -> None:
        for verdict in ("FAIL", "UNCERTAIN"):
            doc = proof.produce_proof(
                issue_ref="#49",
                conventions_ok=True,
                tests_passed=5,
                tests_total=5,
                review_verdict=verdict,
            )
            self.assertEqual(doc.status, "FAILED")
            tampered = doc.to_dict()
            tampered["status"] = "PROVEN"
            errors = proof.validate_proof(tampered)
            self.assertTrue(any("review_verdict" in e for e in errors))

    def test_human_criteria_remaining_recorded_without_blocking_proven_status(self) -> None:
        # Per .out-of-scope/per-issue-human-gate.md: [human] criteria do NOT block
        # per-issue done / PROVEN status — they gate PR auto-merge in the Outer Host.
        doc = proof.produce_proof(
            issue_ref="#49",
            conventions_ok=True,
            tests_passed=8,
            tests_total=8,
            review_verdict="PASS",
            human_criteria_remaining=["Confirm visual spacing on mobile viewport"],
        )
        self.assertEqual(doc.status, "PROVEN")
        self.assertEqual(
            doc.human_criteria_remaining,
            ("Confirm visual spacing on mobile viewport",),
        )
        card = proof.render_proof_card(doc)
        self.assertIn("Pending `[human]` Verification", card)
        self.assertIn("Confirm visual spacing on mobile viewport", card)

    def test_proof_card_renders_bug_repro_mermaid_and_tier2_risk_bound(self) -> None:
        diagram = "flowchart LR\n  Sandbox --> ProofJson\n  ProofJson --> OuterHost\n  OuterHost --> Board"
        doc = proof.produce_proof(
            issue_ref="#49",
            conventions_ok=True,
            tests_passed=14,
            tests_total=14,
            tests_added=2,
            review_verdict="PASS",
            bug_repro=proof.BugRepro(
                before="Empty payload caused KeyError",
                after="Empty payload returns structured validation error",
                test_name="TestProofProducer.test_schema_rejects_missing_fields",
            ),
            mermaid_diagram=diagram,
            ui_screenshots=["artifacts/happy.png", "artifacts/error.png"],
            tier2_risk_bound="Touches billing adapter; bounded by idempotent dry-run guard.",
        )
        card = proof.render_proof_card(doc)
        self.assertIn("### Bug Reproduction (`Before → After`)", card)
        self.assertIn("Empty payload caused KeyError", card)
        self.assertIn("`TestProofProducer.test_schema_rejects_missing_fields`", card)
        self.assertIn("```mermaid", card)
        self.assertIn("Sandbox --> ProofJson", card)
        self.assertIn("### UI Evidence (`localhost`)", card)
        self.assertIn("`artifacts/happy.png`", card)
        self.assertIn("> **Tier-2 Risk Bound:** Touches billing adapter", card)

    def test_mermaid_diagram_over_10_nodes_rejected(self) -> None:
        edges = "\n".join(f"  N{i} --> N{i + 1}" for i in range(11))
        diagram = f"flowchart LR\n{edges}"
        self.assertGreater(proof.count_mermaid_nodes(diagram), 10)
        with self.assertRaises(proof.ProofValidationError):
            proof.produce_proof(
                issue_ref="#49",
                conventions_ok=True,
                tests_passed=1,
                tests_total=1,
                review_verdict="PASS",
                mermaid_diagram=diagram,
            )

    def test_schema_rejects_missing_and_extra_fields(self) -> None:
        errors = proof.validate_proof({"issue_ref": "#49"})
        self.assertTrue(any("missing required field: status" in e for e in errors))

        valid = proof.produce_proof(
            issue_ref="#49",
            conventions_ok=True,
            tests_passed=1,
            tests_total=1,
            review_verdict="PASS",
        ).to_dict()
        valid["unexpected_key"] = True
        errors2 = proof.validate_proof(valid)
        self.assertTrue(any("unexpected top-level fields" in e for e in errors2))

    def test_cli_emit_and_validate_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inp = tmp_path / "input.json"
            inp.write_text(
                json.dumps(
                    {
                        "issue_ref": "#49",
                        "conventions_ok": True,
                        "tests": {"passed": 3, "total": 3, "added": 1},
                        "review_verdict": "PASS",
                        "human_criteria_remaining": [],
                        "evidence": {"ui_screenshots": []},
                    }
                ),
                encoding="utf-8",
            )
            out_dir = tmp_path / "out"
            res = subprocess.run(
                [
                    sys.executable,
                    str(RUNNER_DIR / "proof.py"),
                    "emit",
                    "--out-dir",
                    str(out_dir),
                    "--input-json",
                    str(inp),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("EMITTED status=PROVEN", res.stdout)

            val = subprocess.run(
                [sys.executable, str(RUNNER_DIR / "proof.py"), "validate", str(out_dir / "PROOF.json")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(val.returncode, 0, msg=val.stderr)
            self.assertIn("VALID", val.stdout)


if __name__ == "__main__":
    unittest.main()
