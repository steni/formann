"""A Board Thread's agent reads and comments; it cannot merge, write refs or reach credentials.

The agent runs on the host with the maintainer's `gh`, and reads issue and pull
request text that a Dispatch wrote. Whatever it is allowed to run, a line of
that text can ask it to run.
"""

from __future__ import annotations

import unittest

from server.core.chat_policy import ALLOWED_CHAT_TOOLS


def allowed(command: str) -> bool:
    """Whether a `Bash(<prefix>*)` entry of the allowlist covers the command."""
    for tool in ALLOWED_CHAT_TOOLS:
        if tool.startswith("Bash(") and tool.endswith("*)"):
            if command.startswith(tool[len("Bash(") : -len("*)")]):
                return True
    return False


class TestChatTools(unittest.TestCase):
    def test_it_may_read_issues_pull_requests_and_runs_and_comment(self) -> None:
        for command in (
            "gh issue view 12",
            "gh issue list --label formann:status:needs-triage",
            "gh issue comment 12 --body hello",
            "gh issue edit 12 --add-label formann:status:ready-for-agent",
            "gh pr view 7",
            "gh pr list",
            "gh pr diff 7",
            "gh pr checks 7",
            "gh pr comment 7 --body hello",
            "gh run view 99 --log-failed",
            "git log --oneline -5",
        ):
            with self.subTest(command=command):
                self.assertTrue(allowed(command))

    def test_it_may_not_merge_write_refs_or_reach_credentials(self) -> None:
        for command in (
            "gh pr merge 7 --squash",
            "gh pr merge 7 --admin",
            "gh api -X POST repos/o/r/git/refs -f ref=refs/formann/auto-merge/x -f sha=abc",
            "gh api graphql -f query=...",
            "gh auth token",
            "gh secret set X",
            "gh workflow run deploy.yml",
            "gh release create v1",
            "gh repo delete o/r --yes",
            "gh ssh-key add key.pub",
            "git push origin HEAD:refs/formann/auto-merge/x",
        ):
            with self.subTest(command=command):
                self.assertFalse(allowed(command))

    def test_no_entry_allows_every_gh_command(self) -> None:
        self.assertNotIn("Bash(gh *)", ALLOWED_CHAT_TOOLS)
        self.assertFalse(any(t.startswith("Bash(gh") and t in ("Bash(gh*)", "Bash(gh pr *)") for t in ALLOWED_CHAT_TOOLS))


if __name__ == "__main__":
    unittest.main()
