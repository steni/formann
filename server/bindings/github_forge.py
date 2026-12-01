"""GitHub Forge Binding for the Outer Host (#52).

Implements `ForgeBinding` (`publish_proof`, `merge_work`, PR/issue queries,
and `needs-triage` issue creation) using the `git` and `gh` CLIs via an
injectable command runner so contract tests run with zero live network calls.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any, Callable, Mapping, Sequence

from server.core.policy import (
    TIER1_AUTO_MERGE,
    TIER1_BATCH_MERGE,
    TIER2_HUMAN_EYE,
    TrustConfig,
)
from server.core.verbs import (
    ChangedFile,
    IssueRef,
    MergeResult,
    PublishedPr,
    PullRequestRef,
)


CmdRunner = Callable[[Sequence[str], int], tuple[int, str, str]]

_PROOF_MARKER_START = "<!-- FORMANN_PROOF_JSON:"
_PROOF_MARKER_END = ":END_FORMANN_PROOF_JSON -->"
_PR_NUMBER_FROM_URL_RE = re.compile(r"/pull/(\d+)\b")
_ISSUE_NUMBER_FROM_URL_RE = re.compile(r"/issues/(\d+)\b")


def default_cmd_runner(cmd: Sequence[str], timeout: int = 25) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except FileNotFoundError as exc:
        return 127, "", str(exc)


def trust_config_from_env(env: Mapping[str, str] | None = None) -> TrustConfig:
    """Parse `AUTO_MERGE_TIER1` from env; strictly defaults to False (0 / Phase 1)."""
    source = os.environ if env is None else env
    raw = str(source.get("AUTO_MERGE_TIER1", "0")).strip().lower()
    return TrustConfig(auto_merge_tier1=raw in {"1", "true", "yes", "on"})


def compose_pr_body(
    proof_card: str,
    audit_trail: str = "",
    proof_json: dict[str, Any] | None = None,
) -> str:
    """Place the 30-second Proof Card at the top and the collapsed Audit Trail beneath it."""
    parts = [proof_card.strip()]
    if audit_trail.strip():
        trail = audit_trail.strip()
        if not trail.startswith("<details"):
            trail = (
                "<details>\n"
                "<summary>Audit Trail (forensic logs &amp; detailed review)</summary>\n\n"
                f"{trail}\n\n"
                "</details>"
            )
        parts.append(trail)
    if proof_json is not None:
        encoded = json.dumps(proof_json, sort_keys=True, separators=(",", ":"))
        parts.append(f"{_PROOF_MARKER_START}{encoded}{_PROOF_MARKER_END}")
    return "\n\n".join(parts) + "\n"


def extract_embedded_proof(body: str) -> dict[str, Any] | None:
    """Extract an embedded PROOF.json payload from a PR body, if present."""
    if not body or _PROOF_MARKER_START not in body:
        return None
    start = body.index(_PROOF_MARKER_START) + len(_PROOF_MARKER_START)
    end = body.find(_PROOF_MARKER_END, start)
    if end == -1:
        return None
    try:
        parsed = json.loads(body[start:end])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


class GitHubForgeBinding:
    """Concrete GitHub Forge Binding realizing `publish_proof` and `merge_work`."""

    def __init__(
        self,
        repo: str,
        *,
        remote: str = "origin",
        cmd_runner: CmdRunner = default_cmd_runner,
    ) -> None:
        self.repo = repo
        self.remote = remote
        self._run = cmd_runner

    def publish_proof(
        self,
        branch: str,
        proof_card: str,
        *,
        audit_trail: str = "",
        title: str = "",
        base: str = "main",
        draft: bool = False,
        proof_json: dict[str, Any] | None = None,
    ) -> PublishedPr:
        """Push the verified branch and create or update its GitHub PR with the Proof Card on top."""
        rc, _, err = self._run(["git", "push", "-u", self.remote, branch], 30)
        if rc != 0:
            raise RuntimeError(f"git push failed for {branch}: {err or rc}")

        body = compose_pr_body(proof_card, audit_trail, proof_json=proof_json)

        # Check for an existing open PR for this branch
        rc, out, err = self._run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                self.repo,
                "--head",
                branch,
                "--state",
                "open",
                "--json",
                "number,url",
                "--limit",
                "1",
            ],
            20,
        )
        if rc != 0:
            raise RuntimeError(f"gh pr list failed: {err or rc}")

        existing = json.loads(out or "[]")
        if existing:
            pr_num = int(existing[0]["number"])
            pr_url = str(existing[0]["url"])
            edit_cmd = [
                "gh",
                "pr",
                "edit",
                str(pr_num),
                "--repo",
                self.repo,
                "--body",
                body,
            ]
            if title:
                edit_cmd.extend(["--title", title])
            rc, _, err = self._run(edit_cmd, 20)
            if rc != 0:
                raise RuntimeError(f"gh pr edit #{pr_num} failed: {err or rc}")
            return PublishedPr(number=pr_num, url=pr_url, branch=branch, created=False)

        create_cmd = [
            "gh",
            "pr",
            "create",
            "--repo",
            self.repo,
            "--head",
            branch,
            "--base",
            base,
            "--title",
            title or branch,
            "--body",
            body,
        ]
        if draft:
            create_cmd.append("--draft")

        rc, out, err = self._run(create_cmd, 25)
        if rc != 0:
            raise RuntimeError(f"gh pr create failed: {err or rc}")

        pr_url = out.splitlines()[-1].strip() if out else ""
        m = _PR_NUMBER_FROM_URL_RE.search(pr_url)
        pr_num = int(m.group(1)) if m else 0
        return PublishedPr(number=pr_num, url=pr_url, branch=branch, created=True)

    def merge_work(
        self,
        ref: str | int,
        *,
        tier: str,
        reasons: Sequence[str] = (),
    ) -> MergeResult:
        """Squash-merge an approved Tier-1 PR; strictly refuse TIER2_HUMAN_EYE or non-Tier-1 PRs."""
        ref_str = str(ref)
        if tier == TIER2_HUMAN_EYE or tier not in (TIER1_BATCH_MERGE, TIER1_AUTO_MERGE):
            detail = "; ".join(reasons) if reasons else f"tier={tier}"
            return MergeResult(
                ref=ref_str,
                merged=False,
                reason=f"Refused to merge non-Tier-1 PR ({detail})",
            )

        rc, _, err = self._run(
            ["gh", "pr", "merge", ref_str, "--repo", self.repo, "--squash"],
            25,
        )
        if rc != 0:
            return MergeResult(ref=ref_str, merged=False, reason=err or f"gh pr merge exited {rc}")
        return MergeResult(ref=ref_str, merged=True)

    def list_open_prs(self) -> list[PullRequestRef]:
        rc, out, err = self._run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                self.repo,
                "--state",
                "open",
                "--json",
                "number,title,url,headRefName,isDraft,body,files,statusCheckRollup,comments",
                "--limit",
                "30",
            ],
            25,
        )
        if rc != 0:
            raise RuntimeError(f"gh pr list failed: {err or rc}")

        raw_prs = json.loads(out or "[]")
        result: list[PullRequestRef] = []
        for pr in raw_prs:
            files = tuple(
                ChangedFile(
                    path=str(f.get("path") or ""),
                    additions=int(f.get("additions") or 0),
                    deletions=int(f.get("deletions") or 0),
                )
                for f in (pr.get("files") or [])
            )
            result.append(
                PullRequestRef(
                    number=int(pr["number"]),
                    title=str(pr.get("title") or ""),
                    url=str(pr.get("url") or ""),
                    head_ref=str(pr.get("headRefName") or ""),
                    is_draft=bool(pr.get("isDraft", False)),
                    files=files,
                    proof=extract_embedded_proof(str(pr.get("body") or "")),
                    ci_checks=tuple(pr.get("statusCheckRollup") or ()),
                    comments=tuple(pr.get("comments") or ()),
                )
            )
        return result

    def get_pr_diff(self, pr_number: int) -> str:
        rc, out, _ = self._run(
            ["gh", "pr", "diff", str(pr_number), "--repo", self.repo],
            25,
        )
        return out if rc == 0 else ""

    def list_issues(self, label: str) -> list[IssueRef]:
        rc, out, err = self._run(
            [
                "gh",
                "issue",
                "list",
                "--repo",
                self.repo,
                "--state",
                "open",
                "--label",
                label,
                "--json",
                "number,title,url,labels,updatedAt",
                "--limit",
                "30",
            ],
            20,
        )
        if rc != 0:
            raise RuntimeError(f"gh issue list failed: {err or rc}")
        raw = json.loads(out or "[]")
        return [
            IssueRef(
                number=int(iss["number"]),
                title=str(iss.get("title") or ""),
                url=str(iss.get("url") or ""),
                labels=tuple(str(l.get("name") or "") for l in (iss.get("labels") or [])),
                updated_at=str(iss.get("updatedAt") or ""),
            )
            for iss in raw
        ]

    def create_needs_triage_issue(
        self,
        *,
        title: str,
        body: str,
        category: str,
        source: str,
        idempotency_key: str,
    ) -> IssueRef:
        """Create an issue strictly in `formann:status:needs-triage` (never `ready-for-agent`)."""
        labels = [
            "formann:status:needs-triage",
            f"formann:category:{category}",
            f"formann:source:{source}",
        ]
        cmd = [
            "gh",
            "issue",
            "create",
            "--repo",
            self.repo,
            "--title",
            title,
            "--body",
            f"{body.strip()}\n\n<!-- idempotency_key:{idempotency_key} -->\n",
        ]
        for lbl in labels:
            cmd.extend(["--label", lbl])
        rc, out, err = self._run(cmd, 25)
        if rc != 0:
            raise RuntimeError(f"gh issue create failed: {err or rc}")
        url = out.splitlines()[-1].strip() if out else ""
        m = _ISSUE_NUMBER_FROM_URL_RE.search(url)
        num = int(m.group(1)) if m else 0
        return IssueRef(number=num, title=title, url=url, labels=tuple(labels))
