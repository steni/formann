"""Abstract Verb contracts and shared domain types for the Outer Host (#51).

Core logic speaks strictly through these Protocols. Concrete implementations
live in `server/bindings/` and can be swapped without changing core policy.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Iterator, Protocol, Sequence, runtime_checkable


@dataclass(frozen=True)
class ChangedFile:
    path: str
    additions: int = 0
    deletions: int = 0


@dataclass(frozen=True)
class PullRequestRef:
    number: int
    title: str
    url: str
    head_ref: str
    head_sha: str = ""
    is_draft: bool = False
    files: tuple[ChangedFile, ...] = ()
    proof: dict[str, Any] | None = None
    ci_checks: tuple[dict[str, Any], ...] = ()
    comments: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class IssueRef:
    number: int
    title: str
    url: str
    labels: tuple[str, ...] = ()
    updated_at: str = ""
    diagnosis: "DiagnosisResult | None" = None


@dataclass(frozen=True)
class PublishedPr:
    number: int
    url: str
    branch: str
    created: bool


@dataclass(frozen=True)
class MergeResult:
    ref: str
    merged: bool
    reason: str = ""


@dataclass(frozen=True)
class HealthAlert:
    key: str
    severity: str  # "warn" | "error"
    title: str
    detail: str
    action: str
    run_id: str = ""
    known_failure: bool = True
    log_tail: str = ""


@dataclass(frozen=True)
class DiagnosisResult:
    run_id: str
    hypothesis: str
    next_step: str
    cached: bool = False


@dataclass(frozen=True)
class ClassifiedPr:
    number: int
    title: str
    url: str
    tier: str
    reasons: tuple[str, ...] = ()
    anti_gaming_flags: tuple[str, ...] = ()
    is_draft: bool = False


@dataclass(frozen=True)
class AutoMergedReceipt:
    number: int
    title: str
    url: str
    merged_at: str


@dataclass(frozen=True)
class FeatureWorkItem:
    number: int
    state: str  # "OPEN" | "CLOSED"
    state_reason: str = ""  # "COMPLETED" | "NOT_PLANNED" | ""


@dataclass(frozen=True)
class FeatureRef:
    parent_number: int
    slug: str
    title: str
    parent_state: str = "OPEN"  # "OPEN" | "CLOSED"
    parent_labels: tuple[str, ...] = ()
    sub_issues: tuple[FeatureWorkItem, ...] = ()
    has_more_sub_issues: bool = False
    merged_pr_number: int | None = None
    has_open_pr: bool = False


@dataclass(frozen=True)
class ArchivedFeatureReceipt:
    parent_number: int
    slug: str
    merged_pr_number: int
    archived_at: str


@dataclass(frozen=True)
class RunnerStatus:
    host: str
    state: str  # "working" | "idle" | "down" | "unreachable"
    feature: str = ""
    issue_ref: str = ""
    stage: str = ""
    elapsed_minutes: int | None = None
    detail: str = ""


@dataclass(frozen=True)
class BoardState:
    generated_at: str
    repo: str
    runners: tuple[RunnerStatus, ...] = ()
    watchdog_errors: tuple[HealthAlert, ...] = ()
    security_issues: tuple[IssueRef, ...] = ()
    returned_to_human: tuple[IssueRef, ...] = ()
    tier1_batch_ready: tuple[ClassifiedPr, ...] = ()
    tier2_human_eye: tuple[ClassifiedPr, ...] = ()
    auto_merged_today: tuple[AutoMergedReceipt, ...] = ()
    draft_count: int = 0
    triage_priority: tuple[IssueRef, ...] = ()
    triage_explore: tuple[IssueRef, ...] = ()
    diagnoses: tuple[DiagnosisResult, ...] = ()


@dataclass(frozen=True)
class ProposalIngestResult:
    accepted: tuple[IssueRef, ...] = ()
    deduplicated: tuple[str, ...] = ()
    rejected: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class SkillMetadata:
    name: str
    uri: str
    description: str
    version: str = "1.0.0"


@dataclass(frozen=True)
class SkillDocument:
    uri: str
    mime_type: str
    text: str


@dataclass(frozen=True)
class QuickActionChip:
    label: str
    prompt: str


@dataclass(frozen=True)
class ThreadContext:
    key: str
    title: str
    system_context: str
    chips: tuple[QuickActionChip, ...] = ()
    disallowed_tools: tuple[str, ...] = ("Edit", "Write", "NotebookEdit")


@dataclass(frozen=True)
class ChatMessage:
    role: str  # "user" | "assistant" | "system"
    text: str
    timestamp: str = ""


@dataclass(frozen=True)
class BoardThread:
    key: str
    title: str = ""
    session_id: str = ""
    messages: tuple[ChatMessage, ...] = ()
    chips: tuple[QuickActionChip, ...] = ()
    busy: bool = False
    updated_at: str = ""


@dataclass(frozen=True)
class ChatStreamEvent:
    event: str  # "delta" | "tool" | "done" | "error" | "status"
    data: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ForgeBinding(Protocol):
    """Concrete forge realizing `publish_proof`, `merge_work`, and PR/issue queries."""

    def publish_proof(
        self,
        branch: str,
        proof_card: str,
        *,
        audit_trail: str = "",
        title: str = "",
        base: str = "main",
        draft: bool = False,
    ) -> PublishedPr: ...

    def merge_work(
        self, ref: str | int, *, tier: str, reasons: Sequence[str] = (), head_sha: str = ""
    ) -> MergeResult: ...

    def list_open_prs(self) -> list[PullRequestRef]: ...

    def get_pr_diff(self, pr_number: int) -> str | None: ...

    def auto_merge_opted_in(self, head_ref: str) -> bool: ...

    def list_issues(self, label: str) -> list[IssueRef]: ...

    def create_needs_triage_issue(
        self,
        *,
        title: str,
        body: str,
        category: str,
        source: str,
        idempotency_key: str,
    ) -> IssueRef: ...


@runtime_checkable
class BoardNotifierBinding(Protocol):
    """Concrete surfacing layer realizing `surface_for_human`."""

    def surface_for_human(
        self,
        board_state: BoardState,
        alerts: Sequence[HealthAlert],
        now_utc: dt.datetime,
    ) -> dict[str, Any]: ...


@runtime_checkable
class ProposalInboxBinding(Protocol):
    """Concrete intake layer realizing `ingest_proposal`."""

    def ingest_proposal(
        self,
        proposals: Sequence[dict[str, Any]],
        *,
        run_id: str,
    ) -> ProposalIngestResult: ...


@runtime_checkable
class SkillsBinding(Protocol):
    """Concrete MCP/skill registry realizing `serve_skills`."""

    def serve_skills(self) -> list[SkillMetadata]: ...

    def read_skill_resource(self, uri: str) -> SkillDocument: ...


@runtime_checkable
class DiagnosticProvider(Protocol):
    """Bounded 1-shot read-only diagnostic provider for unknown runner stops."""

    def diagnose_unknown_stop(self, run_id: str, log_tail: str) -> DiagnosisResult | None: ...


@runtime_checkable
class ChatBinding(Protocol):
    """Concrete Board Thread chat binding realizing interactive read-only threads."""

    def get_thread(self, key: str) -> BoardThread: ...

    def send_message(self, key: str, text: str) -> Iterator[ChatStreamEvent]: ...

    def reset_thread(self, key: str) -> None: ...


@dataclass
class OuterHostBindings:
    """Bundle of swappable Bindings injected into HostOrchestrator."""

    forge: ForgeBinding
    board_notifier: BoardNotifierBinding | None = None
    proposal_inbox: ProposalInboxBinding | None = None
    skills: SkillsBinding | None = None
    diagnostics: DiagnosticProvider | None = None
    chat: ChatBinding | None = None
    repo: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
