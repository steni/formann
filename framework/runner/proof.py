#!/usr/bin/env python3
"""
Sandbox Proof Producer (#49).

Runs inside the zero-credential Docker Sandbox Runner (no GitHub credentials,
no external network). Validates mandatory deterministic checks (conventions,
tests, review verdict), emits a schema-validated PROOF.json, a concise
30-second Proof Card (PROOF_CARD.md), and a collapsed forensic Audit Trail
(AUDIT_TRAIL.md).

Consistent with .out-of-scope/per-issue-human-gate.md, non-empty
human_criteria_remaining[] is faithfully recorded in PROOF.json without
blocking Formann's internal per-issue `done` transition — it gates PR
auto-merge in the Outer Host instead.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


VALID_STATUSES = frozenset({"PROVEN", "FAILED"})
VALID_REVIEW_VERDICTS = frozenset({"PASS", "FAIL", "UNCERTAIN"})
VALID_CHECK_VERDICTS = frozenset({"PASS", "FAIL", "UNCERTAIN", "SKIPPED"})
MAX_MERMAID_NODES = 10

# Matches Mermaid node identifiers in edges (A --> B, A[Label] --> B(Label))
# or standalone node definitions (A[Label], B{Decision}).
_MERMAID_EDGE_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_-]*)(?:\s*[\[\(\{<].*?[\]\)\}>])?\s*"
    r"(?:-->|---|-\.->|==>|--[^>]*-->)\s*"
    r"(?:\|[^|]*\|\s*)?([A-Za-z_][A-Za-z0-9_-]*)"
)
_MERMAID_NODE_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_-]*)\s*[\[\(\{<]"
)
_MERMAID_KEYWORDS = frozenset(
    {
        "graph",
        "flowchart",
        "sequenceDiagram",
        "stateDiagram",
        "stateDiagram-v2",
        "subgraph",
        "end",
        "style",
        "classDef",
        "class",
        "click",
        "linkStyle",
        "direction",
    }
)


@dataclass(frozen=True)
class TestSummary:
    passed: int
    total: int
    added: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "passed": self.passed,
            "total": self.total,
            "added": self.added,
        }


@dataclass(frozen=True)
class BugRepro:
    before: str
    after: str
    test_name: str

    def to_dict(self) -> dict[str, str]:
        return {
            "before": self.before,
            "after": self.after,
            "test_name": self.test_name,
        }


@dataclass(frozen=True)
class ProofEvidence:
    bug_repro: BugRepro | None = None
    mermaid_diagram: str | None = None
    ui_screenshots: tuple[str, ...] = ()
    tier2_risk_bound: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ui_screenshots": list(self.ui_screenshots),
        }
        if self.bug_repro is not None:
            out["bug_repro"] = self.bug_repro.to_dict()
        if self.mermaid_diagram is not None:
            out["mermaid_diagram"] = self.mermaid_diagram
        if self.tier2_risk_bound is not None:
            out["tier2_risk_bound"] = self.tier2_risk_bound
        return out


@dataclass(frozen=True)
class ReviewChecks:
    code: str = "PASS"
    security: str = "PASS"
    a11y: str = "PASS"

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "security": self.security,
            "a11y": self.a11y,
        }

    def consolidated_verdict(self) -> str:
        vals = (self.code, self.security, self.a11y)
        if "FAIL" in vals:
            return "FAIL"
        if "UNCERTAIN" in vals:
            return "UNCERTAIN"
        return "PASS"


@dataclass(frozen=True)
class ProofDocument:
    issue_ref: str
    status: str
    conventions_ok: bool
    tests: TestSummary
    review_verdict: str
    human_criteria_remaining: tuple[str, ...] = ()
    evidence: ProofEvidence = field(default_factory=ProofEvidence)
    review_checks: ReviewChecks | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "issue_ref": self.issue_ref,
            "status": self.status,
            "conventions_ok": self.conventions_ok,
            "tests": self.tests.to_dict(),
            "review_verdict": self.review_verdict,
            "human_criteria_remaining": list(self.human_criteria_remaining),
            "evidence": self.evidence.to_dict(),
        }
        if self.review_checks is not None:
            out["review_checks"] = self.review_checks.to_dict()
        return out


class ProofValidationError(ValueError):
    """Raised when a PROOF.json payload fails schema or gate invariants."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def count_mermaid_nodes(diagram: str) -> int:
    """Count distinct Mermaid node identifiers in a diagram."""
    nodes: set[str] = set()
    for raw_line in diagram.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("%%"):
            continue
        first_token = line.split()[0]
        if first_token in _MERMAID_KEYWORDS:
            continue
        edge_match = _MERMAID_EDGE_RE.match(line)
        if edge_match:
            src, dst = edge_match.group(1), edge_match.group(2)
            if src not in _MERMAID_KEYWORDS:
                nodes.add(src)
            if dst not in _MERMAID_KEYWORDS:
                nodes.add(dst)
            continue
        node_match = _MERMAID_NODE_RE.match(line)
        if node_match:
            ident = node_match.group(1)
            if ident not in _MERMAID_KEYWORDS:
                nodes.add(ident)
    return len(nodes)


def _mandatory_gates_pass(data: dict[str, Any]) -> tuple[bool, list[str]]:
    """Return (all_pass, failure_reasons) for mandatory deterministic gates."""
    reasons: list[str] = []
    if data.get("conventions_ok") is not True:
        reasons.append("conventions_ok is not true")

    tests = data.get("tests")
    if isinstance(tests, dict):
        passed = tests.get("passed")
        total = tests.get("total")
        if isinstance(passed, int) and isinstance(total, int):
            if total > 0 and passed < total:
                reasons.append(f"tests failing ({passed}/{total} passed)")
            elif passed > total:
                reasons.append(f"tests.passed ({passed}) exceeds tests.total ({total})")

    if data.get("review_verdict") != "PASS":
        reasons.append(f"review_verdict is {data.get('review_verdict')!r}, expected 'PASS'")

    checks = data.get("review_checks")
    if isinstance(checks, dict):
        for dim in ("code", "security", "a11y"):
            val = checks.get(dim)
            if val in ("FAIL", "UNCERTAIN"):
                reasons.append(f"review_checks.{dim} is {val!r}")

    return (len(reasons) == 0), reasons


def validate_proof(proof: ProofDocument | dict[str, Any]) -> list[str]:
    """Validate schema and gate invariants. Returns a list of error strings (empty = valid)."""
    data = proof.to_dict() if isinstance(proof, ProofDocument) else proof
    errors: list[str] = []

    if not isinstance(data, dict):
        return ["proof must be a JSON object"]

    required = (
        "issue_ref",
        "status",
        "conventions_ok",
        "tests",
        "review_verdict",
        "human_criteria_remaining",
        "evidence",
    )
    for key in required:
        if key not in data:
            errors.append(f"missing required field: {key}")

    allowed_top = set(required) | {"review_checks"}
    extra_top = sorted(set(data.keys()) - allowed_top)
    if extra_top:
        errors.append(f"unexpected top-level fields: {', '.join(extra_top)}")

    if "issue_ref" in data:
        if not isinstance(data["issue_ref"], str) or not data["issue_ref"].strip():
            errors.append("issue_ref must be a non-empty string")

    if "status" in data and data["status"] not in VALID_STATUSES:
        errors.append(f"status must be one of {sorted(VALID_STATUSES)}")

    if "conventions_ok" in data and not isinstance(data["conventions_ok"], bool):
        errors.append("conventions_ok must be a boolean")

    if "tests" in data:
        tests = data["tests"]
        if not isinstance(tests, dict):
            errors.append("tests must be an object")
        else:
            for tk in ("passed", "total", "added"):
                if tk not in tests:
                    errors.append(f"tests missing required field: {tk}")
                elif not isinstance(tests[tk], int) or isinstance(tests[tk], bool) or tests[tk] < 0:
                    errors.append(f"tests.{tk} must be a non-negative integer")
            extra_t = sorted(set(tests.keys()) - {"passed", "total", "added"})
            if extra_t:
                errors.append(f"tests has unexpected fields: {', '.join(extra_t)}")
            if (
                isinstance(tests.get("passed"), int)
                and not isinstance(tests.get("passed"), bool)
                and isinstance(tests.get("total"), int)
                and not isinstance(tests.get("total"), bool)
                and tests["passed"] > tests["total"]
            ):
                errors.append("tests.passed cannot exceed tests.total")

    if "review_verdict" in data and data["review_verdict"] not in VALID_REVIEW_VERDICTS:
        errors.append(f"review_verdict must be one of {sorted(VALID_REVIEW_VERDICTS)}")

    if "review_checks" in data and data["review_checks"] is not None:
        rc = data["review_checks"]
        if not isinstance(rc, dict):
            errors.append("review_checks must be an object")
        else:
            for dim in ("code", "security", "a11y"):
                if dim not in rc:
                    errors.append(f"review_checks missing required field: {dim}")
                elif rc[dim] not in VALID_CHECK_VERDICTS:
                    errors.append(
                        f"review_checks.{dim} must be one of {sorted(VALID_CHECK_VERDICTS)}"
                    )
            extra_rc = sorted(set(rc.keys()) - {"code", "security", "a11y"})
            if extra_rc:
                errors.append(f"review_checks has unexpected fields: {', '.join(extra_rc)}")

    if "human_criteria_remaining" in data:
        hcr = data["human_criteria_remaining"]
        if not isinstance(hcr, list) or not all(isinstance(x, str) and x.strip() for x in hcr):
            errors.append("human_criteria_remaining must be a list of non-empty strings")

    if "evidence" in data:
        ev = data["evidence"]
        if not isinstance(ev, dict):
            errors.append("evidence must be an object")
        else:
            allowed_ev = {"bug_repro", "mermaid_diagram", "ui_screenshots", "tier2_risk_bound"}
            extra_ev = sorted(set(ev.keys()) - allowed_ev)
            if extra_ev:
                errors.append(f"evidence has unexpected fields: {', '.join(extra_ev)}")

            if "ui_screenshots" not in ev:
                errors.append("evidence missing required field: ui_screenshots")
            else:
                shots = ev["ui_screenshots"]
                if not isinstance(shots, list) or not all(
                    isinstance(x, str) and x.strip() for x in shots
                ):
                    errors.append("evidence.ui_screenshots must be a list of non-empty strings")

            bug = ev.get("bug_repro")
            if bug is not None:
                if not isinstance(bug, dict):
                    errors.append("evidence.bug_repro must be an object or null")
                else:
                    for bk in ("before", "after", "test_name"):
                        if not isinstance(bug.get(bk), str) or not str(bug.get(bk)).strip():
                            errors.append(f"evidence.bug_repro.{bk} must be a non-empty string")
                    extra_b = sorted(set(bug.keys()) - {"before", "after", "test_name"})
                    if extra_b:
                        errors.append(f"evidence.bug_repro has unexpected fields: {', '.join(extra_b)}")

            mermaid = ev.get("mermaid_diagram")
            if mermaid is not None:
                if not isinstance(mermaid, str) or not mermaid.strip():
                    errors.append("evidence.mermaid_diagram must be a non-empty string or null")
                else:
                    node_count = count_mermaid_nodes(mermaid)
                    if node_count > MAX_MERMAID_NODES:
                        errors.append(
                            f"evidence.mermaid_diagram has {node_count} nodes (max {MAX_MERMAID_NODES})"
                        )

            risk = ev.get("tier2_risk_bound")
            if risk is not None and (not isinstance(risk, str) or not risk.strip()):
                errors.append("evidence.tier2_risk_bound must be a non-empty string or null")

    # Hard gate invariant: PROVEN is refused if any mandatory gate failed
    if data.get("status") == "PROVEN":
        gates_ok, gate_reasons = _mandatory_gates_pass(data)
        if not gates_ok:
            errors.append(
                "cannot mark status PROVEN when mandatory gates fail: " + "; ".join(gate_reasons)
            )

    return errors


# Alias matching the brief's camelCase interface name
validateProof = validate_proof


def produce_proof(
    *,
    issue_ref: str,
    conventions_ok: bool,
    tests_passed: int,
    tests_total: int,
    tests_added: int = 0,
    review_verdict: str | None = None,
    review_checks: ReviewChecks | None = None,
    human_criteria_remaining: list[str] | tuple[str, ...] = (),
    bug_repro: BugRepro | None = None,
    mermaid_diagram: str | None = None,
    ui_screenshots: list[str] | tuple[str, ...] = (),
    tier2_risk_bound: str | None = None,
) -> ProofDocument:
    """Build and validate a ProofDocument, refusing PROVEN if any mandatory gate fails."""
    tests = TestSummary(passed=tests_passed, total=tests_total, added=tests_added)
    evidence = ProofEvidence(
        bug_repro=bug_repro,
        mermaid_diagram=mermaid_diagram,
        ui_screenshots=tuple(ui_screenshots),
        tier2_risk_bound=tier2_risk_bound,
    )
    effective_verdict = review_verdict
    if effective_verdict is None:
        effective_verdict = (
            review_checks.consolidated_verdict() if review_checks is not None else "UNCERTAIN"
        )
    elif review_checks is not None:
        # Never allow a PASS top-level verdict if any sub-check failed or is uncertain
        sub_verdict = review_checks.consolidated_verdict()
        if sub_verdict == "FAIL":
            effective_verdict = "FAIL"
        elif sub_verdict == "UNCERTAIN" and effective_verdict == "PASS":
            effective_verdict = "UNCERTAIN"

    gates_ok = (
        conventions_ok is True
        and tests_total >= 0
        and tests_passed == tests_total
        and effective_verdict == "PASS"
    )
    status = "PROVEN" if gates_ok else "FAILED"

    doc = ProofDocument(
        issue_ref=issue_ref,
        status=status,
        conventions_ok=conventions_ok,
        tests=tests,
        review_verdict=effective_verdict,
        human_criteria_remaining=tuple(human_criteria_remaining),
        evidence=evidence,
        review_checks=review_checks,
    )
    errors = validate_proof(doc)
    if errors:
        raise ProofValidationError(errors)
    return doc


def render_proof_card(proof: ProofDocument | dict[str, Any]) -> str:
    """Render a concise 30-second Proof Card in Markdown."""
    data = proof.to_dict() if isinstance(proof, ProofDocument) else proof
    errors = validate_proof(data)
    if errors:
        raise ProofValidationError(errors)

    status_badge = "PROVEN" if data["status"] == "PROVEN" else "FAILED"
    conv_badge = "PASS" if data["conventions_ok"] else "FAIL"
    tests = data["tests"]
    tests_str = f"{tests['passed']}/{tests['total']} passed"
    if tests["added"]:
        tests_str += f" (+{tests['added']} added)"

    # 3-line receipt
    review_summary = f"`{data['review_verdict']}`"
    if data.get("review_checks"):
        rc = data["review_checks"]
        review_summary += (
            f" (code `{rc['code']}` · security `{rc['security']}` · a11y `{rc['a11y']}`)"
        )
    lines = [
        f"## Proof Card — `{data['issue_ref']}` [{status_badge}]",
        "",
        f"- **Status:** `{status_badge}`",
        f"- **Verification Gate:** Conventions `{conv_badge}` · Tests `{tests_str}` · Review {review_summary}",
        f"- **Human Criteria Remaining:** `{len(data['human_criteria_remaining'])}`",
    ]

    ev = data["evidence"]

    if ev.get("tier2_risk_bound"):
        lines.extend(
            [
                "",
                f"> **Tier-2 Risk Bound:** {ev['tier2_risk_bound']}",
            ]
        )

    if ev.get("bug_repro"):
        br = ev["bug_repro"]
        lines.extend(
            [
                "",
                "### Bug Reproduction (`Before → After`)",
                f"- **Before:** {br['before']}",
                f"- **After:** {br['after']}",
                f"- **Test:** `{br['test_name']}`",
            ]
        )

    if ev.get("mermaid_diagram"):
        lines.extend(
            [
                "",
                "### Data Flow",
                "```mermaid",
                ev["mermaid_diagram"].strip(),
                "```",
            ]
        )

    if ev.get("ui_screenshots"):
        lines.extend(["", "### UI Evidence (`localhost`)"])
        for shot in ev["ui_screenshots"]:
            lines.append(f"- `{shot}`")

    if data["human_criteria_remaining"]:
        lines.extend(["", "### Pending `[human]` Verification (PR Merge Gate)"])
        for crit in data["human_criteria_remaining"]:
            lines.append(f"- [ ] {crit}")

    return "\n".join(lines) + "\n"


# Alias matching the brief's camelCase interface name
renderProofCard = render_proof_card


def render_audit_trail(
    *,
    runner_log: str = "",
    review_output: str = "",
    test_output: str = "",
) -> str:
    """Render a collapsed forensic Audit Trail keeping raw logs secondary to the Proof Card."""
    sections: list[str] = []
    if review_output.strip():
        sections.append(f"### Detailed Review Output\n\n{review_output.strip()}")
    if test_output.strip():
        sections.append(f"### Test Output\n\n```text\n{test_output.strip()}\n```")
    if runner_log.strip():
        sections.append(f"### Runner Log\n\n```text\n{runner_log.strip()}\n```")
    if not sections:
        sections.append("_No forensic log output captured._")

    body = "\n\n".join(sections)
    return (
        "<details>\n"
        "<summary>Audit Trail (forensic logs &amp; detailed review)</summary>\n\n"
        f"{body}\n\n"
        "</details>\n"
    )


def _atomic_write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
    return path


def emit_proof_artifacts(
    output_dir: Path,
    proof: ProofDocument | dict[str, Any],
    *,
    runner_log: str = "",
    review_output: str = "",
    test_output: str = "",
) -> dict[str, Path]:
    """Atomically write PROOF.json, PROOF_CARD.md, and AUDIT_TRAIL.md to output_dir."""
    data = proof.to_dict() if isinstance(proof, ProofDocument) else proof
    errors = validate_proof(data)
    if errors:
        raise ProofValidationError(errors)

    proof_json_path = _atomic_write(
        output_dir / "PROOF.json",
        json.dumps(data, indent=2, sort_keys=True) + "\n",
    )
    proof_card_path = _atomic_write(
        output_dir / "PROOF_CARD.md",
        render_proof_card(data),
    )
    audit_trail_path = _atomic_write(
        output_dir / "AUDIT_TRAIL.md",
        render_audit_trail(
            runner_log=runner_log,
            review_output=review_output,
            test_output=test_output,
        ),
    )
    return {
        "proof_json": proof_json_path,
        "proof_card": proof_card_path,
        "audit_trail": audit_trail_path,
    }


_REVIEW_CHECKS_RE = re.compile(
    r"review_checks:\s*code=(PASS|FAIL|UNCERTAIN|SKIPPED)\s+"
    r"security=(PASS|FAIL|UNCERTAIN|SKIPPED)\s+"
    r"a11y=(PASS|FAIL|UNCERTAIN|SKIPPED)",
    re.IGNORECASE,
)


def parse_review_checks(review_text: str) -> ReviewChecks | None:
    """Extract structured code/security/a11y check verdicts from review output."""
    matches = list(_REVIEW_CHECKS_RE.finditer(review_text or ""))
    if not matches:
        return None
    last = matches[-1]
    return ReviewChecks(
        code=last.group(1).upper(),
        security=last.group(2).upper(),
        a11y=last.group(3).upper(),
    )


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Formann Sandbox Proof Producer")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate", help="Validate a PROOF.json file")
    p_val.add_argument("path", type=Path)

    p_card = sub.add_parser("render-card", help="Render PROOF_CARD.md from a PROOF.json file")
    p_card.add_argument("path", type=Path)

    p_emit = sub.add_parser("emit", help="Emit PROOF.json, PROOF_CARD.md, and AUDIT_TRAIL.md")
    p_emit.add_argument("--out-dir", type=Path, required=True)
    p_emit.add_argument("--input-json", type=Path, required=True)
    p_emit.add_argument("--runner-log", type=Path, default=None)
    p_emit.add_argument("--review-output", type=Path, default=None)
    p_emit.add_argument("--test-output", type=Path, default=None)

    args = parser.parse_args(argv)

    if args.cmd == "validate":
        data = json.loads(args.path.read_text(encoding="utf-8"))
        errors = validate_proof(data)
        if errors:
            for e in errors:
                print(f"INVALID: {e}", file=sys.stderr)
            return 1
        print("VALID")
        return 0

    if args.cmd == "render-card":
        data = json.loads(args.path.read_text(encoding="utf-8"))
        try:
            sys.stdout.write(render_proof_card(data))
        except ProofValidationError as exc:
            print(f"INVALID: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.cmd == "emit":
        raw = json.loads(args.input_json.read_text(encoding="utf-8"))
        ev = raw.get("evidence") or {}
        bug_raw = ev.get("bug_repro")
        bug = (
            BugRepro(
                before=bug_raw["before"],
                after=bug_raw["after"],
                test_name=bug_raw["test_name"],
            )
            if isinstance(bug_raw, dict)
            else None
        )
        tests_raw = raw.get("tests") or {}
        rc_raw = raw.get("review_checks")
        review_checks = (
            ReviewChecks(
                code=rc_raw["code"],
                security=rc_raw["security"],
                a11y=rc_raw["a11y"],
            )
            if isinstance(rc_raw, dict)
            else None
        )
        doc = produce_proof(
            issue_ref=raw["issue_ref"],
            conventions_ok=bool(raw["conventions_ok"]),
            tests_passed=int(tests_raw.get("passed", 0)),
            tests_total=int(tests_raw.get("total", 0)),
            tests_added=int(tests_raw.get("added", 0)),
            review_verdict=raw.get("review_verdict"),
            review_checks=review_checks,
            human_criteria_remaining=raw.get("human_criteria_remaining") or [],
            bug_repro=bug,
            mermaid_diagram=ev.get("mermaid_diagram"),
            ui_screenshots=ev.get("ui_screenshots") or [],
            tier2_risk_bound=ev.get("tier2_risk_bound"),
        )
        emit_proof_artifacts(
            args.out_dir,
            doc,
            runner_log=args.runner_log.read_text(encoding="utf-8") if args.runner_log and args.runner_log.is_file() else "",
            review_output=args.review_output.read_text(encoding="utf-8") if args.review_output and args.review_output.is_file() else "",
            test_output=args.test_output.read_text(encoding="utf-8") if args.test_output and args.test_output.is_file() else "",
        )
        print(f"EMITTED status={doc.status} dir={args.out_dir}")
        return 0 if doc.status == "PROVEN" else 2

    return 1


if __name__ == "__main__":
    raise SystemExit(_cli())
