"""Host Orchestrator state machine (#51, #55, #56).

Drives all Outer Host finish-line transitions strictly through the abstract
Verb interfaces in `OuterHostBindings` — never calling GitHub, Slack, or HTTP
directly.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any, Sequence

from server.core.policy import (
    TIER1_AUTO_MERGE,
    TIER1_BATCH_MERGE,
    TIER2_HUMAN_EYE,
    TIER_DRAFT,
    TierEvaluation,
    TrustConfig,
    evaluate_tier,
)
from server.core.verbs import (
    ArchivedFeatureReceipt,
    AutoMergedReceipt,
    BoardState,
    ChangedFile,
    ClassifiedPr,
    DiagnosisResult,
    FeatureRef,
    HealthAlert,
    IssueRef,
    MergeResult,
    OuterHostBindings,
    ProposalIngestResult,
    PublishedPr,
    RunnerStatus,
    SkillMetadata,
)


PRIORITY_KEYWORDS = re.compile(
    r"(#121|\bpeter\b|salgsmaskin|pixel|funnel|checkout|sequence|email|vipps|stripe|error page|500)",
    re.IGNORECASE,
)
SECURITY_KEYWORDS = re.compile(
    r"(secret|compromise|xss|csrf|sql injection|security|origin|script|auth|token|encrypt)",
    re.IGNORECASE,
)


@dataclass
class PublishOutcome:
    pr: PublishedPr
    evaluation: TierEvaluation
    merge_result: MergeResult | None = None
    auto_merged_receipt: AutoMergedReceipt | None = None


@dataclass
class TickOutcome:
    board_state: BoardState
    auto_merged: list[AutoMergedReceipt] = field(default_factory=list)
    archived_features: list[ArchivedFeatureReceipt] = field(default_factory=list)
    diagnoses: list[DiagnosisResult] = field(default_factory=list)
    surface_result: dict[str, Any] = field(default_factory=dict)


_TERMINAL_CLOSE_REASONS = frozenset({"COMPLETED", "NOT_PLANNED"})


def is_feature_ready_to_archive(
    feature: FeatureRef,
    *,
    open_pr_heads: frozenset[str] = frozenset(),
) -> bool:
    """True iff every work item in the feature is terminal and its PR has merged with no open follow-up PR."""
    if not feature.slug:
        return False
    if "formann:archived" in feature.parent_labels:
        return False
    if feature.merged_pr_number is None:
        return False
    if feature.has_open_pr or feature.slug in open_pr_heads:
        return False
    if feature.has_more_sub_issues:
        return False

    has_status_label = any(lbl.startswith("formann:status:") for lbl in feature.parent_labels)
    if feature.parent_state == "OPEN" and has_status_label:
        return False

    if feature.sub_issues:
        all_terminal = all(
            sub.state == "CLOSED" and sub.state_reason in _TERMINAL_CLOSE_REASONS
            for sub in feature.sub_issues
        )
        return all_terminal

    # Single-issue work-item parent: only archive once the parent itself is already closed.
    is_work_item_parent = any(
        lbl.startswith("formann:type:") or lbl.startswith("formann:category:")
        for lbl in feature.parent_labels
    )
    return feature.parent_state == "CLOSED" and is_work_item_parent


class HostOrchestrator:
    """Finish-line state machine speaking strictly through `OuterHostBindings`."""

    def __init__(
        self,
        bindings: OuterHostBindings,
        trust_config: TrustConfig | None = None,
    ) -> None:
        self.bindings = bindings
        self.trust_config = trust_config if trust_config is not None else TrustConfig()
        self._auto_merged_by_date: dict[str, list[AutoMergedReceipt]] = {}

    def auto_merged_for_date(self, date_iso: str) -> tuple[AutoMergedReceipt, ...]:
        return tuple(self._auto_merged_by_date.get(date_iso, ()))

    def publish_and_classify(
        self,
        *,
        branch: str,
        title: str,
        proof: dict[str, Any],
        proof_card: str,
        audit_trail: str = "",
        diff: str = "",
        changed_files: Sequence[ChangedFile | dict[str, Any] | str] = (),
        base: str = "main",
        is_draft: bool = False,
        now_utc: dt.datetime | None = None,
    ) -> PublishOutcome:
        """Publish a verified branch via `publish_proof`, evaluate RADAR tier, and auto-merge iff TIER1_AUTO_MERGE."""
        now = now_utc or dt.datetime.now(dt.timezone.utc)
        evaluation = evaluate_tier(
            diff=diff,
            changed_files=changed_files,
            proof=proof,
            trust_config=self.trust_config,
            is_draft=is_draft,
        )
        pr = self.bindings.forge.publish_proof(
            branch,
            proof_card,
            audit_trail=audit_trail,
            title=title,
            base=base,
            draft=is_draft,
        )

        merge_result: MergeResult | None = None
        receipt: AutoMergedReceipt | None = None

        # Hard safety invariant: ONLY TIER1_AUTO_MERGE ever auto-merges; TIER2_HUMAN_EYE never does.
        if evaluation.tier == TIER1_AUTO_MERGE and self.trust_config.auto_merge_tier1:
            merge_result = self.bindings.forge.merge_work(
                pr.number,
                tier=evaluation.tier,
                reasons=evaluation.reasons,
            )
            if merge_result.merged:
                receipt = AutoMergedReceipt(
                    number=pr.number,
                    title=title,
                    url=pr.url,
                    merged_at=now.isoformat(),
                )
                day = now.date().isoformat()
                self._auto_merged_by_date.setdefault(day, []).append(receipt)

        return PublishOutcome(
            pr=pr,
            evaluation=evaluation,
            merge_result=merge_result,
            auto_merged_receipt=receipt,
        )

    def run_tick(
        self,
        *,
        alerts: Sequence[HealthAlert] = (),
        runners: Sequence[RunnerStatus] = (),
        now_utc: dt.datetime | None = None,
    ) -> TickOutcome:
        """Execute one deterministic Outer Host tick across PRs, issues, diagnostics, and Board."""
        now = now_utc or dt.datetime.now(dt.timezone.utc)
        today_iso = now.date().isoformat()

        # 1. Classify open PRs and auto-merge Tier-1 when AUTO_MERGE_TIER1=1
        open_prs = self.bindings.forge.list_open_prs()
        tier1_batch: list[ClassifiedPr] = []
        tier2_eye: list[ClassifiedPr] = []
        draft_count = 0
        newly_auto_merged: list[AutoMergedReceipt] = []

        for pr in open_prs:
            diff_text = "" if pr.is_draft else self.bindings.forge.get_pr_diff(pr.number)
            ev = evaluate_tier(
                diff=diff_text,
                changed_files=pr.files,
                proof=pr.proof,
                trust_config=self.trust_config,
                is_draft=pr.is_draft,
            )
            if ev.tier == TIER_DRAFT:
                draft_count += 1
                continue
            if ev.tier == TIER1_AUTO_MERGE and self.trust_config.auto_merge_tier1:
                mr = self.bindings.forge.merge_work(
                    pr.number,
                    tier=ev.tier,
                    reasons=ev.reasons,
                )
                if mr.merged:
                    receipt = AutoMergedReceipt(
                        number=pr.number,
                        title=pr.title,
                        url=pr.url,
                        merged_at=now.isoformat(),
                    )
                    self._auto_merged_by_date.setdefault(today_iso, []).append(receipt)
                    newly_auto_merged.append(receipt)
                    continue
                # If merge failed (e.g., merge conflict), surface in Tier 2
                tier2_eye.append(
                    ClassifiedPr(
                        number=pr.number,
                        title=pr.title,
                        url=pr.url,
                        tier=TIER2_HUMAN_EYE,
                        reasons=(f"auto-merge failed: {mr.reason or 'unknown'}",),
                    )
                )
                continue
            if ev.tier == TIER1_BATCH_MERGE:
                tier1_batch.append(
                    ClassifiedPr(
                        number=pr.number,
                        title=pr.title,
                        url=pr.url,
                        tier=ev.tier,
                    )
                )
            else:
                tier2_eye.append(
                    ClassifiedPr(
                        number=pr.number,
                        title=pr.title,
                        url=pr.url,
                        tier=TIER2_HUMAN_EYE,
                        reasons=ev.reasons,
                        anti_gaming_flags=ev.anti_gaming_flags,
                    )
                )

        # 1b. Auto-archive completed Formann features whose PR has merged (no hanging parents)
        archived_features: list[ArchivedFeatureReceipt] = []
        list_unarchived = getattr(self.bindings.forge, "list_unarchived_features", None)
        archive_fn = getattr(self.bindings.forge, "archive_feature", None)
        if callable(list_unarchived) and callable(archive_fn):
            open_pr_heads = frozenset(
                pr.head_ref
                for pr in open_prs
                if pr.number not in {r.number for r in newly_auto_merged}
            )
            try:
                candidates = list_unarchived()
            except Exception:
                candidates = []
            for feat in candidates:
                if not is_feature_ready_to_archive(feat, open_pr_heads=open_pr_heads):
                    continue
                try:
                    if archive_fn(feat, now_utc=now):
                        archived_features.append(
                            ArchivedFeatureReceipt(
                                parent_number=feat.parent_number,
                                slug=feat.slug,
                                merged_pr_number=int(feat.merged_pr_number or 0),
                                archived_at=now.isoformat(),
                            )
                        )
                except Exception:
                    # Graceful degradation: archiving errors never break Board rendering
                    pass

        # 2. Optional bounded 1-shot diagnosis ONLY for unknown runner stops
        diagnoses: list[DiagnosisResult] = []
        if self.bindings.diagnostics is not None:
            for alert in alerts:
                if not alert.known_failure and alert.run_id:
                    try:
                        diag = self.bindings.diagnostics.diagnose_unknown_stop(
                            alert.run_id,
                            alert.log_tail,
                        )
                        if diag is not None:
                            diagnoses.append(diag)
                    except Exception:
                        # Graceful degradation: diagnostic errors never block Board rendering
                        pass

        # 3. Collect needs-triage & Returned-to-Human issues
        triage_issues = self.bindings.forge.list_issues("formann:status:needs-triage")
        security_items: list[IssueRef] = []
        priority_items: list[IssueRef] = []
        explore_items: list[IssueRef] = []

        for iss in triage_issues:
            lbls = set(iss.labels)
            is_bug = "formann:category:bug" in lbls
            is_afk = "formann:type:afk" in lbls or "AFK" in lbls
            is_hitl = "formann:type:hitl" in lbls
            if is_bug and is_hitl and SECURITY_KEYWORDS.search(iss.title):
                security_items.append(iss)
            elif is_bug or PRIORITY_KEYWORDS.search(iss.title):
                priority_items.append(iss)
            elif is_afk:
                explore_items.append(iss)

        returned_seen: set[int] = set()
        returned_items: list[IssueRef] = []
        for lbl in ("formann:status:ready-for-human", "formann:status:blocked"):
            for iss in self.bindings.forge.list_issues(lbl):
                if iss.number not in returned_seen:
                    returned_seen.add(iss.number)
                    returned_items.append(iss)

        watchdog_errors = tuple(
            a for a in alerts if a.severity == "error" and not a.key.startswith("gh:pr-ci-fail:")
        )

        board_state = BoardState(
            generated_at=now.isoformat(),
            repo=self.bindings.repo,
            runners=tuple(runners),
            watchdog_errors=watchdog_errors,
            security_issues=tuple(security_items[:3]),
            returned_to_human=tuple(returned_items[:5]),
            tier1_batch_ready=tuple(tier1_batch),
            tier2_human_eye=tuple(tier2_eye),
            auto_merged_today=self.auto_merged_for_date(today_iso),
            draft_count=draft_count,
            triage_priority=tuple(priority_items[:3]),
            triage_explore=tuple(explore_items[:1]),
            diagnoses=tuple(diagnoses),
        )

        surface_res: dict[str, Any] = {}
        if self.bindings.board_notifier is not None:
            surface_res = self.bindings.board_notifier.surface_for_human(
                board_state,
                alerts,
                now,
            )

        return TickOutcome(
            board_state=board_state,
            auto_merged=newly_auto_merged,
            archived_features=archived_features,
            diagnoses=diagnoses,
            surface_result=surface_res,
        )

    def ingest_proposals(
        self,
        proposals: Sequence[dict[str, Any]],
        *,
        run_id: str,
    ) -> ProposalIngestResult:
        if self.bindings.proposal_inbox is None:
            raise RuntimeError("ProposalInboxBinding not configured")
        return self.bindings.proposal_inbox.ingest_proposal(proposals, run_id=run_id)

    def list_skills(self) -> list[SkillMetadata]:
        if self.bindings.skills is None:
            raise RuntimeError("SkillsBinding not configured")
        return self.bindings.skills.serve_skills()
