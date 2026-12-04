"""GitHub Forge Binding for the Outer Host (#52).

Implements `ForgeBinding` (`publish_proof`, `merge_work`, PR/issue queries,
and `needs-triage` issue creation) using the `git` and `gh` CLIs via an
injectable command runner so contract tests run with zero live network calls.
"""

from __future__ import annotations

import datetime as dt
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
    FeatureRef,
    FeatureWorkItem,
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
    """Parse `AUTO_MERGE_TIER1` from env; strictly defaults to False (0 / Phase 1).

    `AUTO_MERGE_PROTECTED_PATHS` is the consumer's comma-separated list of regular
    expressions for paths that are never auto-mergeable.
    """
    source = os.environ if env is None else env
    raw = str(source.get("AUTO_MERGE_TIER1", "0")).strip().lower()
    protected = tuple(
        pattern.strip()
        for pattern in str(source.get("AUTO_MERGE_PROTECTED_PATHS", "")).split(",")
        if pattern.strip()
    )
    return TrustConfig(
        auto_merge_tier1=raw in {"1", "true", "yes", "on"},
        protected_paths=protected,
    )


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


_FEATURE_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_SHA_RE = re.compile(r"[0-9a-f]{6,64}")
_OPT_IN_PARENT_RE = re.compile(r"^parent: #([1-9][0-9]*)\s*$", re.MULTILINE)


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
        head_sha: str = "",
    ) -> MergeResult:
        """Squash-merge an approved Tier-1 PR at `head_sha`; refuse TIER2_HUMAN_EYE, non-Tier-1 PRs and a missing sha.

        The merge is pinned to the sha that was classified, so a push after
        classification is refused by the forge and never merged unseen.
        """
        ref_str = str(ref)
        if tier == TIER2_HUMAN_EYE or tier not in (TIER1_BATCH_MERGE, TIER1_AUTO_MERGE):
            detail = "; ".join(reasons) if reasons else f"tier={tier}"
            return MergeResult(
                ref=ref_str,
                merged=False,
                reason=f"Refused to merge non-Tier-1 PR ({detail})",
            )

        if not head_sha:
            return MergeResult(
                ref=ref_str,
                merged=False,
                reason="Refused to merge without the classified head sha",
            )

        rc, _, err = self._run(
            ["gh", "pr", "merge", ref_str, "--repo", self.repo, "--squash", "--match-head-commit", head_sha],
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
                "number,title,url,headRefName,headRefOid,isDraft,body,files,statusCheckRollup,comments",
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
                    head_sha=str(pr.get("headRefOid") or ""),
                    is_draft=bool(pr.get("isDraft", False)),
                    files=files,
                    proof=extract_embedded_proof(str(pr.get("body") or "")),
                    ci_checks=tuple(pr.get("statusCheckRollup") or ()),
                    comments=tuple(pr.get("comments") or ()),
                )
            )
        return result

    def get_pr_diff(self, pr_number: int) -> str | None:
        """The pull request's diff, or None when it could not be read."""
        rc, out, _ = self._run(
            ["gh", "pr", "diff", str(pr_number), "--repo", self.repo],
            25,
        )
        return out if rc == 0 else None

    def auto_merge_opted_in(self, head_ref: str) -> bool:
        """Whether the feature whose branch is `head_ref` holds an Auto-merge opt-in (ADR-0015).

        The opt-in is the exact ref `refs/formann/auto-merge/<feature>` on the
        remote, and it belongs to the parent it was granted for: the issue its
        commit names must be this slug's feature parent and not archived, or
        the ref is one an earlier feature of the slug left behind. A head that
        is not a feature slug, a missing ref and anything that cannot be read
        all answer False.
        """
        if not _FEATURE_SLUG_RE.fullmatch(head_ref or ""):
            return False
        ref = f"refs/formann/auto-merge/{head_ref}"
        rc, out, _ = self._run(["git", "ls-remote", self.remote, ref], 20)
        if rc != 0:
            return False
        shas = [
            line.split("\t", 1)[0]
            for line in (out or "").splitlines()
            if line.split("\t", 1)[1:] == [ref]
        ]
        if not shas or not _SHA_RE.fullmatch(shas[0]):
            return False

        rc, message, _ = self._run(
            ["gh", "api", f"repos/{self.repo}/git/commits/{shas[0]}", "--jq", ".message"], 20
        )
        if rc != 0:
            return False
        granted_for = _OPT_IN_PARENT_RE.search(message or "")
        if granted_for is None:
            return False

        rc, out, _ = self._run(
            ["gh", "issue", "view", granted_for.group(1), "--repo", self.repo, "--json", "labels"], 20
        )
        if rc != 0:
            return False
        try:
            labels = {str(label.get("name") or "") for label in json.loads(out or "{}").get("labels") or ()}
        except (ValueError, AttributeError):
            return False
        return (
            "formann:feature" in labels
            and f"formann:slug:{head_ref}" in labels
            and "formann:archived" not in labels
        )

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

    def list_unarchived_features(self) -> list[FeatureRef]:
        """List open unarchived `formann:feature` parents, resolving merged PRs for all-terminal candidates."""
        if "/" not in self.repo:
            return []
        owner, name = self.repo.split("/", 1)
        query = (
            "query($owner:String!,$name:String!,$cursor:String){"
            "repository(owner:$owner,name:$name){"
            'issues(labels:["formann:feature"],states:[OPEN],first:100,after:$cursor){'
            "pageInfo{hasNextPage endCursor}"
            "nodes{"
            "number title state "
            "labels(first:30){nodes{name}}"
            "subIssues(first:100){pageInfo{hasNextPage} nodes{number state stateReason}}"
            "}}}}"
        )

        raw_nodes: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):  # hard cap: 2,000 open feature parents
            cmd = [
                "gh",
                "api",
                "graphql",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
                "-f",
                f"query={query}",
            ]
            if cursor:
                cmd.extend(["-F", f"cursor={cursor}"])
            rc, out, err = self._run(cmd, 25)
            if rc != 0:
                raise RuntimeError(f"gh api graphql list_unarchived_features failed: {err or rc}")
            payload = json.loads(out or "{}")
            issues_conn = ((payload.get("data") or {}).get("repository") or {}).get("issues") or {}
            nodes = issues_conn.get("nodes") or []
            if isinstance(nodes, list):
                raw_nodes.extend(nodes)
            page_info = issues_conn.get("pageInfo") or {}
            if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
                break
            cursor = str(page_info["endCursor"])

        features: list[FeatureRef] = []
        for node in raw_nodes:
            labels = tuple(
                str(lbl.get("name") or "")
                for lbl in ((node.get("labels") or {}).get("nodes") or [])
                if lbl.get("name")
            )
            if "formann:archived" in labels:
                continue
            slug = next(
                (lbl[len("formann:slug:") :] for lbl in labels if lbl.startswith("formann:slug:")),
                "",
            )
            if not slug:
                continue

            sub_conn = node.get("subIssues") or {}
            has_more_subs = bool((sub_conn.get("pageInfo") or {}).get("hasNextPage", False))
            sub_items = tuple(
                FeatureWorkItem(
                    number=int(s["number"]),
                    state=str(s.get("state") or ""),
                    state_reason=str(s.get("stateReason") or ""),
                )
                for s in (sub_conn.get("nodes") or [])
            )

            has_status_label = any(lbl.startswith("formann:status:") for lbl in labels)
            all_subs_terminal = (
                bool(sub_items)
                and not has_more_subs
                and not has_status_label
                and all(
                    s.state == "CLOSED" and s.state_reason in ("COMPLETED", "NOT_PLANNED")
                    for s in sub_items
                )
            )

            merged_pr_number: int | None = None
            has_open_pr = False
            if all_subs_terminal:
                rc, out, _ = self._run(
                    [
                        "gh",
                        "pr",
                        "list",
                        "--repo",
                        self.repo,
                        "--head",
                        slug,
                        "--state",
                        "all",
                        "--json",
                        "number,state",
                        "--limit",
                        "10",
                    ],
                    20,
                )
                if rc == 0:
                    prs = json.loads(out or "[]")
                    has_open_pr = any(str(p.get("state") or "") == "OPEN" for p in prs)
                    merged_nums = [
                        int(p["number"])
                        for p in prs
                        if str(p.get("state") or "") == "MERGED" and p.get("number") is not None
                    ]
                    if merged_nums:
                        merged_pr_number = max(merged_nums)

            features.append(
                FeatureRef(
                    parent_number=int(node["number"]),
                    slug=slug,
                    title=str(node.get("title") or ""),
                    parent_state=str(node.get("state") or "OPEN"),
                    parent_labels=labels,
                    sub_issues=sub_items,
                    has_more_sub_issues=has_more_subs,
                    merged_pr_number=merged_pr_number,
                    has_open_pr=has_open_pr,
                )
            )
        return features

    def archive_feature(
        self,
        feature: FeatureRef,
        *,
        now_utc: dt.datetime | None = None,
    ) -> bool:
        """Execute BINDING.md's two-step archive: close completed first, then add `formann:archived`."""
        parent = str(feature.parent_number)
        rc, _, _ = self._run(
            ["gh", "issue", "close", parent, "--repo", self.repo, "--reason", "completed"],
            20,
        )
        if rc != 0:
            return False
        rc, _, _ = self._run(
            ["gh", "issue", "edit", parent, "--repo", self.repo, "--add-label", "formann:archived"],
            20,
        )
        if rc != 0:
            return False

        # Best-effort audit note on the archived parent (failure does not undo archive).
        day = (now_utc or dt.datetime.now(dt.timezone.utc)).date().isoformat()
        pr_clause = f" after PR #{feature.merged_pr_number} merged" if feature.merged_pr_number else ""
        body = (
            f"### Note — {day}\n\n"
            "> *This was generated by AI during outer-host sweep.*\n\n"
            f"Archived automatically{pr_clause} and all slices reached terminal state."
        )
        self._run(
            ["gh", "issue", "comment", parent, "--repo", self.repo, "--body", body],
            20,
        )
        return True
