"""Pure, zero-I/O ChatPolicy for Formann Board Threads (#60, #61).

Validates Board Thread keys against a strict allowlist (preventing path traversal),
builds card-aware thread system context and tailored quick-action chips for
`general`, `issue:<N>`, `pr:<N>`, and `runner:<host>`, and enforces the
non-negotiable disallowed code-editing tools list on every Board Thread turn.
"""

from __future__ import annotations

import re

from server.core.verbs import (
    BoardState,
    ClassifiedPr,
    IssueRef,
    QuickActionChip,
    RunnerStatus,
    ThreadContext,
)


DISALLOWED_CHAT_TOOLS: tuple[str, ...] = ("Edit", "Write", "NotebookEdit")

# The agent reads issue and pull request text that a Dispatch wrote, so whatever
# is listed here that text can ask for. `gh` is therefore named command by
# command: reading, commenting and tracker edits. Merging, the raw API (which
# writes refs), workflows, releases, secrets and credentials are left out.
ALLOWED_CHAT_TOOLS: tuple[str, ...] = (
    "Read",
    "Grep",
    "Glob",
    "Bash(gh issue *)",
    "Bash(gh label list*)",
    "Bash(gh pr view *)",
    "Bash(gh pr list*)",
    "Bash(gh pr diff *)",
    "Bash(gh pr checks *)",
    "Bash(gh pr status*)",
    "Bash(gh pr comment *)",
    "Bash(gh run list*)",
    "Bash(gh run view *)",
    "Bash(gh search *)",
    "Bash(git status*)",
    "Bash(git log*)",
    "Bash(git diff*)",
    "Bash(git show*)",
    "Bash(git branch*)",
    "Bash(tail *)",
    "Bash(head *)",
    "Bash(ls *)",
    "Bash(cat *)",
)

THREAD_KEY_RE = re.compile(
    r"^(general|issue:[1-9][0-9]*|pr:[1-9][0-9]*|runner:[A-Za-z0-9._-]+)$"
)

_BASE_SYSTEM_POLICY = (
    "You are Formann running inside a shared Outer Host Board Thread. "
    "You may read the codebase, diffs, and logs, run Formann skills "
    "(/triage, /grill-with-docs, /to-prd, /to-issues), update issue tracker state, "
    "and comment on pull requests. "
    "You must NEVER edit, commit, or push code directly — implementation stays in "
    "the Sandbox Runner. You cannot merge a pull request: a person merges, or the "
    "Outer Host does when the feature is opted in."
)

GENERAL_CHIPS: tuple[QuickActionChip, ...] = (
    QuickActionChip(
        label="Summarize the Board",
        prompt="Give me a concise summary of what currently needs attention on the Board.",
    ),
    QuickActionChip(
        label="What should I do first?",
        prompt="Prioritize the current Board items and recommend the top next action.",
    ),
)


class InvalidThreadKeyError(ValueError):
    """Raised when a Board Thread key violates the strict allowlist."""


class ThreadBusyError(RuntimeError):
    """Raised when a Board Thread already has an active turn in flight."""


def validate_thread_key(key: str) -> str:
    """Validate and return a canonical Board Thread key, rejecting malformed or traversal keys."""
    if not isinstance(key, str):
        raise InvalidThreadKeyError(f"Invalid thread key type: {type(key).__name__}")
    if not THREAD_KEY_RE.match(key):
        raise InvalidThreadKeyError(f"Invalid Board Thread key: {key!r}")
    # Defense-in-depth against path traversal or dot-segments inside runner:<host>
    if ".." in key or "/" in key or "\\" in key:
        raise InvalidThreadKeyError(f"Path traversal rejected in Board Thread key: {key!r}")
    if key.startswith("runner:."):
        raise InvalidThreadKeyError(f"Leading dot rejected in runner thread key: {key!r}")
    return key


def _summarize_board(board_state: BoardState | None) -> str:
    if board_state is None:
        return ""
    lines = [f"Repository: {board_state.repo}" if board_state.repo else "Repository: (unspecified)"]
    if board_state.generated_at:
        lines.append(f"Board snapshot: {board_state.generated_at}")
    lines.append(
        "Counts: "
        f"{len(board_state.runners)} runners, "
        f"{len(board_state.watchdog_errors)} alerts, "
        f"{len(board_state.returned_to_human)} returned-to-human, "
        f"{len(board_state.security_issues)} security, "
        f"{len(board_state.tier1_batch_ready)} Tier-1 PRs, "
        f"{len(board_state.tier2_human_eye)} Tier-2 PRs, "
        f"{len(board_state.triage_priority)} needs-triage."
    )
    if board_state.runners:
        lines.append("Active Runners:")
        for r in board_state.runners:
            extra = " ".join(p for p in (r.feature, r.issue_ref, r.stage) if p)
            lines.append(f"  - {r.host}: {r.state}" + (f" ({extra})" if extra else f" — {r.detail}" if r.detail else ""))
    if board_state.watchdog_errors:
        lines.append("Health Alerts:")
        for e in board_state.watchdog_errors:
            lines.append(f"  - [{e.severity}] {e.title}: {e.detail}")
    if board_state.returned_to_human:
        lines.append("Returned to Human:")
        for iss in board_state.returned_to_human:
            lines.append(f"  - #{iss.number} {iss.title}")
    if board_state.security_issues:
        lines.append("Security HITL:")
        for iss in board_state.security_issues:
            lines.append(f"  - #{iss.number} {iss.title}")
    if board_state.tier2_human_eye:
        lines.append("Tier-2 PRs (Human Eye):")
        for pr in board_state.tier2_human_eye:
            reasons = f" [{', '.join(pr.reasons)}]" if pr.reasons else ""
            lines.append(f"  - PR #{pr.number} {pr.title}{reasons}")
    if board_state.tier1_batch_ready:
        lines.append("Tier-1 PRs (Batch Merge Ready):")
        for pr in board_state.tier1_batch_ready:
            lines.append(f"  - PR #{pr.number} {pr.title}")
    if board_state.triage_priority:
        lines.append("Needs Triage:")
        for iss in board_state.triage_priority:
            lines.append(f"  - #{iss.number} {iss.title}")
    return "\n".join(lines)


def _find_issue(board_state: BoardState | None, number: int) -> tuple[str, IssueRef] | None:
    if board_state is None:
        return None
    for category, seq in (
        ("returned", board_state.returned_to_human),
        ("security", board_state.security_issues),
        ("triage", board_state.triage_priority),
        ("triage", board_state.triage_explore),
    ):
        for iss in seq:
            if iss.number == number:
                return category, iss
    return None


def _find_pr(board_state: BoardState | None, number: int) -> ClassifiedPr | None:
    if board_state is None:
        return None
    for pr in (*board_state.tier1_batch_ready, *board_state.tier2_human_eye):
        if pr.number == number:
            return pr
    return None


def _find_runner(board_state: BoardState | None, host: str) -> RunnerStatus | None:
    if board_state is None:
        return None
    for r in board_state.runners:
        if r.host == host:
            return r
    return None


def _build_issue_context(
    valid_key: str,
    number: int,
    board_state: BoardState | None,
    base_parts: list[str],
) -> ThreadContext:
    found = _find_issue(board_state, number)
    if found is None:
        chips = (
            QuickActionChip(label="Run /triage", prompt=f"/triage #{number}"),
            QuickActionChip(
                label="Why did the runner stop?",
                prompt=f"Check issue #{number} and explain its current status or why the runner stopped.",
            ),
        )
        return ThreadContext(
            key=valid_key,
            title=f"Issue #{number}",
            system_context="\n\n".join(base_parts + [f"Issue: #{number}"]),
            chips=chips,
            disallowed_tools=DISALLOWED_CHAT_TOOLS,
        )

    category, iss = found
    details = [
        f"Issue: #{iss.number} — {iss.title}",
        f"URL: {iss.url}",
        f"Labels: {', '.join(iss.labels) if iss.labels else '(none)'}",
        f"Board lane: {category}",
    ]
    if iss.diagnosis is not None:
        details.append(
            f"1-shot diagnosis ({iss.diagnosis.run_id}): "
            f"{iss.diagnosis.hypothesis} Next step: {iss.diagnosis.next_step}"
        )

    if category in {"returned", "security"}:
        chips = (
            QuickActionChip(
                label="Why did the runner stop?",
                prompt=f"Why did the runner stop on issue #{iss.number}? Summarize the root cause and diagnosis.",
            ),
            QuickActionChip(
                label="Send back to runner",
                prompt=f"Help me clarify the missing decision for issue #{iss.number} and move it back to ready-for-agent once I confirm.",
            ),
        )
    else:
        chips = (
            QuickActionChip(
                label="Run /triage",
                prompt=f"/triage #{iss.number}",
            ),
            QuickActionChip(
                label="Grill this idea",
                prompt=f"/grill-with-docs on issue #{iss.number}: {iss.title}",
            ),
        )

    return ThreadContext(
        key=valid_key,
        title=f"Issue #{iss.number} — {iss.title}",
        system_context="\n\n".join(base_parts + ["\n".join(details)]),
        chips=chips,
        disallowed_tools=DISALLOWED_CHAT_TOOLS,
    )


def _build_pr_context(
    valid_key: str,
    number: int,
    board_state: BoardState | None,
    base_parts: list[str],
) -> ThreadContext:
    pr = _find_pr(board_state, number)
    chips = (
        QuickActionChip(
            label="Explain the risk",
            prompt=f"Explain the risk, changed files, and RADAR classification for PR #{number}.",
        ),
        QuickActionChip(
            label="Inspect Proof Card",
            prompt=f"Inspect the Proof Card and test evidence for PR #{number}.",
        ),
        QuickActionChip(
            label="Squash-merge this PR",
            prompt=f"Verify PR #{number} is clean and squash-merge it now.",
        ),
    )

    if pr is None:
        return ThreadContext(
            key=valid_key,
            title=f"PR #{number}",
            system_context="\n\n".join(base_parts + [f"Pull Request: #{number}"]),
            chips=chips,
            disallowed_tools=DISALLOWED_CHAT_TOOLS,
        )

    details = [
        f"Pull Request: #{pr.number} — {pr.title}",
        f"URL: {pr.url}",
        f"RADAR Tier: {pr.tier}",
        f"Reason pills: {', '.join(pr.reasons) if pr.reasons else '(none)'}",
    ]
    if pr.anti_gaming_flags:
        details.append(f"Anti-gaming flags: {', '.join(pr.anti_gaming_flags)}")

    return ThreadContext(
        key=valid_key,
        title=f"PR #{pr.number} — {pr.title}",
        system_context="\n\n".join(base_parts + ["\n".join(details)]),
        chips=chips,
        disallowed_tools=DISALLOWED_CHAT_TOOLS,
    )


def _build_runner_context(
    valid_key: str,
    host: str,
    board_state: BoardState | None,
    base_parts: list[str],
) -> ThreadContext:
    runner = _find_runner(board_state, host)
    chips = (
        QuickActionChip(
            label="What is it doing right now?",
            prompt=f"What is runner {host} doing right now? Summarize its active feature, issue, and stage.",
        ),
        QuickActionChip(
            label="Tail recent runner log",
            prompt=f"Tail and summarize the recent runner log for host {host}.",
        ),
    )

    if runner is None:
        return ThreadContext(
            key=valid_key,
            title=f"Runner {host}",
            system_context="\n\n".join(base_parts + [f"Runner host: {host}"]),
            chips=chips,
            disallowed_tools=DISALLOWED_CHAT_TOOLS,
        )

    details = [
        f"Runner host: {runner.host}",
        f"State: {runner.state}",
    ]
    if runner.feature:
        details.append(f"Active feature: {runner.feature}")
    if runner.issue_ref:
        details.append(f"Active issue: {runner.issue_ref}")
    if runner.stage:
        details.append(f"Active stage: {runner.stage}")
    if runner.elapsed_minutes is not None:
        details.append(f"Elapsed: {runner.elapsed_minutes}m")
    if runner.detail:
        details.append(f"Detail: {runner.detail}")

    return ThreadContext(
        key=valid_key,
        title=f"Runner {runner.host} ({runner.state})",
        system_context="\n\n".join(base_parts + ["\n".join(details)]),
        chips=chips,
        disallowed_tools=DISALLOWED_CHAT_TOOLS,
    )


class ChatPolicy:
    """Pure policy namespace for Board Thread validation, context, and tool restrictions."""

    DISALLOWED_CHAT_TOOLS: tuple[str, ...] = DISALLOWED_CHAT_TOOLS

    @staticmethod
    def validate_thread_key(key: str) -> str:
        return validate_thread_key(key)

    @staticmethod
    def disallowed_tools_flag() -> str:
        return ",".join(DISALLOWED_CHAT_TOOLS)

    @staticmethod
    def build_thread_context(
        key: str,
        board_state: BoardState | None = None,
    ) -> ThreadContext:
        valid_key = validate_thread_key(key)
        summary = _summarize_board(board_state)
        base_parts = [_BASE_SYSTEM_POLICY, f"Thread key: {valid_key}"]
        if summary:
            base_parts.append(summary)

        if valid_key == "general":
            return ThreadContext(
                key=valid_key,
                title="Ask Formann",
                system_context="\n\n".join(base_parts),
                chips=GENERAL_CHIPS,
                disallowed_tools=DISALLOWED_CHAT_TOOLS,
            )

        if valid_key.startswith("issue:"):
            return _build_issue_context(valid_key, int(valid_key.split(":", 1)[1]), board_state, base_parts)

        if valid_key.startswith("pr:"):
            return _build_pr_context(valid_key, int(valid_key.split(":", 1)[1]), board_state, base_parts)

        if valid_key.startswith("runner:"):
            return _build_runner_context(valid_key, valid_key.split(":", 1)[1], board_state, base_parts)

        return ThreadContext(
            key=valid_key,
            title=f"Thread {valid_key}",
            system_context="\n\n".join(base_parts),
            chips=GENERAL_CHIPS,
            disallowed_tools=DISALLOWED_CHAT_TOOLS,
        )


def build_thread_context(
    key: str,
    board_state: BoardState | None = None,
) -> ThreadContext:
    return ChatPolicy.build_thread_context(key, board_state)
