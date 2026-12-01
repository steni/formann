"""Pure, zero-I/O RADAR Policy Engine and deterministic anti-gaming gate (#51).

Classifies `(diff, changed_files, proof, trust_config)` into one of:
  - DRAFT
  - TIER1_BATCH_MERGE
  - TIER1_AUTO_MERGE
  - TIER2_HUMAN_EYE

Enforces:
  1. Proof Verification Gate (status == PROVEN, conventions_ok, tests passing, review PASS)
  2. Remaining `[human]` acceptance criteria -> TIER2_HUMAN_EYE (PR merge gate only;
     never blocks Formann's internal per-issue `done` transition)
  3. Path-based Tier-2 locks (money/billing, word-boundary auth/security,
     ci/gate-config, public-copy/legal)
  4. Deterministic anti-gaming diff checks (newly skipped tests, linter
     suppressions, large net test deletions)
  5. Trust Ladder flag (`AUTO_MERGE_TIER1`, default False / 0)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from server.core.verbs import ChangedFile


TIER_DRAFT = "DRAFT"
TIER1_BATCH_MERGE = "TIER1_BATCH_MERGE"
TIER1_AUTO_MERGE = "TIER1_AUTO_MERGE"
TIER2_HUMAN_EYE = "TIER2_HUMAN_EYE"


# Deterministic Tier-2 path patterns (mandatory human eye, never auto-merged)
TIER2_PATH_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "money/billing",
        re.compile(
            r"(stripe|vipps|billing|payment|checkout|subscription|invoice|pricing|voucher)",
            re.IGNORECASE,
        ),
    ),
    (
        "auth/security",
        re.compile(
            r"(security|(?:^|[/_\-.])auth(?:entication|oriz|z|n|[/_\-.]|$)|oauth|jwt|csrf|cors|session|password|secret|encrypt|crypto|permission|authorities)",
            re.IGNORECASE,
        ),
    ),
    (
        "ci/gate-config",
        re.compile(
            r"(^\.github/workflows/|^\.circleci/|^runner/manifest|^\.formann/|check-conventions)",
            re.IGNORECASE,
        ),
    ),
    (
        "public-copy/legal",
        re.compile(
            r"(salespage|sales-page|landing|legal|privacy|terms)",
            re.IGNORECASE,
        ),
    ),
)

# Deterministic anti-gaming patterns on ADDED lines in a PR diff
ANTI_GAMING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "skipped test added",
        re.compile(
            r"^\+(?!\+\+).*(?:@Disabled\b|@Ignore\b|@unittest\.skip\b|pytest\.mark\.skip|\b(?:it|test|describe)\.skip\s*\(|\bx(?:it|describe)\s*\()"
        ),
    ),
    (
        "linter/check suppression added",
        re.compile(
            r"^\+(?!\+\+).*(?://\s*NOSONAR\b|@SuppressWarnings\b|#\s*noqa\b|#\s*type:\s*ignore\b|eslint-disable\b|checkstyle:off\b)"
        ),
    ),
)

TEST_FILE_PATTERN = re.compile(
    r"(Test\.java$|Tests\.java$|\.test\.[jt]sx?$|\.spec\.[jt]sx?$|_test\.py$|test_.*\.py$|\.bats$)"
)


@dataclass(frozen=True)
class TrustConfig:
    """Trust Ladder configuration. `auto_merge_tier1` defaults strictly to False (Phase 1)."""

    auto_merge_tier1: bool = False


@dataclass(frozen=True)
class TierEvaluation:
    tier: str
    reasons: tuple[str, ...] = ()
    anti_gaming_flags: tuple[str, ...] = ()
    tier2_paths: tuple[str, ...] = ()

    @property
    def is_tier1(self) -> bool:
        return self.tier in (TIER1_BATCH_MERGE, TIER1_AUTO_MERGE)

    @property
    def may_auto_merge(self) -> bool:
        return self.tier == TIER1_AUTO_MERGE


def _normalize_files(
    changed_files: Sequence[ChangedFile | dict[str, Any] | str],
) -> list[ChangedFile]:
    out: list[ChangedFile] = []
    for item in changed_files or ():
        if isinstance(item, ChangedFile):
            out.append(item)
        elif isinstance(item, dict):
            out.append(
                ChangedFile(
                    path=str(item.get("path") or ""),
                    additions=int(item.get("additions") or 0),
                    deletions=int(item.get("deletions") or 0),
                )
            )
        else:
            out.append(ChangedFile(path=str(item)))
    return out


def detect_tier2_paths(
    changed_files: Sequence[ChangedFile | dict[str, Any] | str],
) -> list[str]:
    """Return human-readable Tier-2 path-lock reasons for any high-risk file touched."""
    reasons: list[str] = []
    seen: set[str] = set()
    for f in _normalize_files(changed_files):
        for label, pat in TIER2_PATH_RULES:
            if label not in seen and pat.search(f.path):
                seen.add(label)
                reasons.append(f"{label} ({f.path})")
    return reasons


def scan_diff_anti_gaming(
    diff_text: str,
    changed_files: Sequence[ChangedFile | dict[str, Any] | str] = (),
) -> list[str]:
    """Deterministic scan for skipped tests, linter suppressions, or large net test deletions."""
    flags: list[str] = []
    seen: set[str] = set()

    for line in (diff_text or "").splitlines():
        for label, pat in ANTI_GAMING_PATTERNS:
            if label not in seen and pat.search(line):
                seen.add(label)
                flags.append(label)

    for f in _normalize_files(changed_files):
        if TEST_FILE_PATTERN.search(f.path) and f.deletions >= 10 and f.deletions > f.additions:
            msg = f"net test deletion in {Path(f.path).name} (+{f.additions}/-{f.deletions})"
            if msg not in seen:
                seen.add(msg)
                flags.append(msg)

    return flags


def _check_proof_gate(proof: dict[str, Any] | None) -> list[str]:
    """Return reasons why PROOF.json does not satisfy Tier-1 requirements."""
    if not proof or not isinstance(proof, dict):
        return ["missing PROOF.json"]

    reasons: list[str] = []
    if proof.get("status") != "PROVEN":
        reasons.append(f"proof status={proof.get('status', 'UNKNOWN')}")
    if proof.get("conventions_ok") is not True:
        reasons.append("conventions failed")

    tests = proof.get("tests") or {}
    if isinstance(tests, dict):
        passed = tests.get("passed", 0)
        total = tests.get("total", 0)
        if not isinstance(passed, int) or not isinstance(total, int) or passed < total:
            reasons.append(f"tests failing ({passed}/{total})")

    verdict = proof.get("review_verdict")
    if verdict != "PASS":
        reasons.append(f"review={verdict or 'NONE'}")

    review_checks = proof.get("review_checks")
    if isinstance(review_checks, dict):
        for dim in ("code", "security", "a11y"):
            val = review_checks.get(dim)
            if val in ("FAIL", "UNCERTAIN"):
                reasons.append(f"{dim} review={val}")

    human_remaining = proof.get("human_criteria_remaining") or []
    if human_remaining:
        reasons.append(f"human criteria remaining ({len(human_remaining)})")

    return reasons


def evaluate_tier(
    diff: str,
    changed_files: Sequence[ChangedFile | dict[str, Any] | str],
    proof: dict[str, Any] | None,
    trust_config: TrustConfig | None = None,
    *,
    is_draft: bool = False,
) -> TierEvaluation:
    """Pure deterministic RADAR classifier returning tier outcome + exact reason pills."""
    if is_draft:
        return TierEvaluation(tier=TIER_DRAFT)

    cfg = trust_config if trust_config is not None else TrustConfig()
    reasons: list[str] = []

    reasons.extend(_check_proof_gate(proof))

    tier2_paths = detect_tier2_paths(changed_files)
    reasons.extend(tier2_paths)

    anti_gaming_flags = scan_diff_anti_gaming(diff, changed_files)
    if anti_gaming_flags:
        reasons.append("anti-gaming: " + ", ".join(anti_gaming_flags))

    if reasons:
        return TierEvaluation(
            tier=TIER2_HUMAN_EYE,
            reasons=tuple(reasons),
            anti_gaming_flags=tuple(anti_gaming_flags),
            tier2_paths=tuple(tier2_paths),
        )

    if cfg.auto_merge_tier1:
        return TierEvaluation(tier=TIER1_AUTO_MERGE)

    return TierEvaluation(tier=TIER1_BATCH_MERGE)


# Alias matching the brief's camelCase interface name
evaluateTier = evaluate_tier
