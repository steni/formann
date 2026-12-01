"""Pure, zero-I/O ChatPolicy for Formann Board Threads (#60).

Validates Board Thread keys against a strict allowlist (preventing path traversal),
builds thread system context and quick-action chips, and enforces the non-negotiable
disallowed code-editing tools list on every Board Thread turn.
"""

from __future__ import annotations

import re

from server.core.verbs import BoardState, QuickActionChip, ThreadContext


DISALLOWED_CHAT_TOOLS: tuple[str, ...] = ("Edit", "Write", "NotebookEdit")

THREAD_KEY_RE = re.compile(
    r"^(general|issue:[1-9][0-9]*|pr:[1-9][0-9]*|runner:[A-Za-z0-9._-]+)$"
)

_BASE_SYSTEM_POLICY = (
    "You are Formann running inside a shared Outer Host Board Thread. "
    "You may read the codebase, diffs, and logs, run Formann skills "
    "(/triage, /grill-with-docs, /to-prd, /to-issues), update issue tracker state, "
    "and execute explicit maintainer-requested PR actions. "
    "You must NEVER edit, commit, or push code directly — implementation stays in "
    "the Sandbox Runner."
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
    return "\n".join(lines)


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
        parts = [_BASE_SYSTEM_POLICY, f"Thread key: {valid_key}"]
        if summary:
            parts.append(summary)

        if valid_key == "general":
            return ThreadContext(
                key=valid_key,
                title="Ask Formann",
                system_context="\n\n".join(parts),
                chips=GENERAL_CHIPS,
                disallowed_tools=DISALLOWED_CHAT_TOOLS,
            )

        return ThreadContext(
            key=valid_key,
            title=f"Thread {valid_key}",
            system_context="\n\n".join(parts),
            chips=GENERAL_CHIPS,
            disallowed_tools=DISALLOWED_CHAT_TOOLS,
        )


def build_thread_context(
    key: str,
    board_state: BoardState | None = None,
) -> ThreadContext:
    return ChatPolicy.build_thread_context(key, board_state)
