"""Board & Notifier Binding (`surface_for_human`) and deterministic runner health checks (#53).

Graduates the second-brain watchdog prototype into `steni/formann/server/`:
  - Deterministic runner health checks (zero LLM tokens): runner liveness,
    stalled dispatches, abort markers, repeated-failure stop rule (>= 2),
    and unknown stop detection.
  - Atomic, self-contained, auto-refreshing HTML Board with strict XSS escaping,
    Returned-to-Human cards, 1-click Copy Batch Merge, Tier-2 reason pills,
    Auto-Merged Today receipt, and 1-click Copy `/triage #<n>`.
  - Concise 1-line deduplicated Slack nudges linking to the Board (silent on
    healthy runs; fires only on urgent interrupts or the weekday pre-lunch window).
"""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Collection, Sequence
from zoneinfo import ZoneInfo

from server.core.verbs import (
    AutoMergedReceipt,
    BoardState,
    ClassifiedPr,
    DiagnosisResult,
    HealthAlert,
    IssueRef,
    RunnerStatus,
)


HOST_PROBE_SCRIPT = r"""
set -u
STATE_DIR="$1"
STALL_SECS="$2"
NOW="$(date +%s)"

if pgrep -f 'run-the-queue' >/dev/null 2>&1; then
  echo "ALIVE=1"
else
  echo "ALIVE=0"
fi

if [ ! -d "$STATE_DIR" ]; then
  echo "STATE_MISSING=1"
  exit 0
fi
echo "STATE_MISSING=0"

if [ -d "$STATE_DIR/aborted" ]; then
  find "$STATE_DIR/aborted" -type f 2>/dev/null | while read -r f; do
    rel="${f#$STATE_DIR/aborted/}"
    echo "ABORT=$rel"
  done
fi

if pgrep -f 'claude' >/dev/null 2>&1; then
  newest=""
  for f in $(ls -t "$STATE_DIR"/runs/*/*/*.stdout.jsonl 2>/dev/null | head -10); do
    rundir="$(dirname "$(dirname "$f")")"
    if [ ! -f "$rundir/SUMMARY.md" ]; then
      newest="$f"
      break
    fi
  done
  if [ -n "$newest" ] && [ -f "$newest" ]; then
    mtime="$(stat -c %Y "$newest" 2>/dev/null || stat -f %m "$newest" 2>/dev/null || echo "$NOW")"
    age=$(( NOW - mtime ))
    echo "INFLIGHT_FILE=$newest"
    echo "INFLIGHT_AGE=$age"
  fi
fi

# Active dispatch detection (who is working on what right now)
if [ -f "$STATE_DIR/dispatch.cid" ] && pgrep -f 'docker run.*dispatch\.cid' >/dev/null 2>&1; then
  echo "ACTIVE_DISPATCH=1"
  cid_mtime="$(stat -c %Y "$STATE_DIR/dispatch.cid" 2>/dev/null || stat -f %m "$STATE_DIR/dispatch.cid" 2>/dev/null || echo "$NOW")"
  echo "ACTIVE_ELAPSED=$(( NOW - cid_mtime ))"
  if [ -f "$STATE_DIR/service.log" ]; then
    feat="$(grep -E 'runner: (claimed|took over the stale claim on) ' "$STATE_DIR/service.log" 2>/dev/null | tail -1 | sed -E 's/.*refs\/formann\/claims\/([^)]+).*/\1/; s/.*runner: claimed ([^ ]+) on .*/\1/')"
    [ -n "$feat" ] && echo "ACTIVE_FEATURE=$feat"
    start_line="$(grep -E '\] [^ ]+ [^ ]+ → starting' "$STATE_DIR/service.log" 2>/dev/null | tail -1)"
    if [ -n "$start_line" ]; then
      iss="$(printf '%s\n' "$start_line" | sed -E 's/.*\] ([^ ]+) ([^ ]+) → starting.*/\1/')"
      stg="$(printf '%s\n' "$start_line" | sed -E 's/.*\] ([^ ]+) ([^ ]+) → starting.*/\2/')"
      [ -n "$iss" ] && echo "ACTIVE_ISSUE=$iss"
      [ -n "$stg" ] && echo "ACTIVE_STAGE=$stg"
    fi
  fi
fi

for sp in $(ls -dt "$STATE_DIR"/runs/*/SUMMARY.md 2>/dev/null | head -3); do
  rid="$(basename "$(dirname "$sp")")"
  awk -v rid="$rid" -F'|' '
    /^\|[ ]*#[0-9]+[ ]*\|/ {
      ref=$2; out=$3;
      gsub(/^[ \t]+|[ \t]+$/,"",ref);
      gsub(/^[ \t]+|[ \t]+$/,"",out);
      if (out ~ /blocked|gate-failed|FAIL|aborted|exhausted|preflight-abort/) {
        print "FAILROW=" rid "|" ref "|" out
      }
    }
  ' "$sp"
done
"""


@dataclass(frozen=True)
class RunnerHostSpec:
    label: str
    ssh_target: str  # "local" or user@host
    state_dir: str


def parse_hosts_spec(spec: str) -> list[RunnerHostSpec]:
    hosts: list[RunnerHostSpec] = []
    for entry in (h.strip() for h in (spec or "").split(",") if h.strip()):
        parts = entry.split("|")
        if len(parts) == 3:
            hosts.append(RunnerHostSpec(parts[0].strip(), parts[1].strip(), parts[2].strip()))
    return hosts


ProbeRunner = Callable[[RunnerHostSpec, int], tuple[int, str, str]]


def default_probe_runner(host: RunnerHostSpec, stall_secs: int) -> tuple[int, str, str]:
    try:
        if host.ssh_target == "local":
            p = subprocess.run(
                ["bash", "-c", HOST_PROBE_SCRIPT, "_", host.state_dir, str(stall_secs)],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        else:
            p = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=6",
                    host.ssh_target,
                    "bash",
                    "-s",
                    "--",
                    host.state_dir,
                    str(stall_secs),
                ],
                input=HOST_PROBE_SCRIPT,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"Timed out connecting to {host.ssh_target}"
    except FileNotFoundError as exc:
        return 127, "", str(exc)


def collect_runner_health_and_status(
    hosts: Sequence[RunnerHostSpec],
    *,
    stall_minutes: int = 25,
    probe_runner: ProbeRunner = default_probe_runner,
) -> tuple[list[HealthAlert], list[RunnerStatus]]:
    """Deterministic runner health & live-activity probe (zero LLM calls)."""
    alerts: list[HealthAlert] = []
    runners: list[RunnerStatus] = []
    stall_secs = stall_minutes * 60

    for host in hosts:
        rc, stdout, stderr = probe_runner(host, stall_secs)
        if rc == 124:
            detail = stderr or f"Timed out connecting to {host.ssh_target}"
            alerts.append(
                HealthAlert(
                    key=f"host:unreachable:{host.label}",
                    severity="warn",
                    title=f"Runner host `{host.label}` unreachable (SSH timeout)",
                    detail=detail,
                    action="Check Tailscale or host power.",
                    known_failure=True,
                )
            )
            runners.append(RunnerStatus(host=host.label, state="unreachable", detail="SSH timeout"))
            continue
        if rc != 0:
            detail = (stderr.strip() or f"exit {rc}")[:200]
            alerts.append(
                HealthAlert(
                    key=f"host:unreachable:{host.label}",
                    severity="warn",
                    title=f"Runner host `{host.label}` probe failed",
                    detail=detail,
                    action=f"Check SSH access to `{host.ssh_target}`.",
                    known_failure=True,
                )
            )
            runners.append(RunnerStatus(host=host.label, state="unreachable", detail=detail))
            continue

        alive = False
        state_missing = False
        aborts: list[str] = []
        inflight_file = ""
        inflight_age = 0
        fail_counts: dict[str, list[str]] = {}
        unknown_stops: list[tuple[str, str, str]] = []
        active_dispatch = False
        active_feature = ""
        active_issue = ""
        active_stage = ""
        active_elapsed: int | None = None

        for line in stdout.splitlines():
            if line == "ALIVE=1":
                alive = True
            elif line == "STATE_MISSING=1":
                state_missing = True
            elif line.startswith("ABORT="):
                aborts.append(line.split("=", 1)[1])
            elif line.startswith("INFLIGHT_FILE="):
                inflight_file = line.split("=", 1)[1]
            elif line.startswith("INFLIGHT_AGE="):
                try:
                    inflight_age = int(line.split("=", 1)[1])
                except ValueError:
                    inflight_age = 0
            elif line.startswith("FAILROW="):
                parts = line.split("=", 1)[1].split("|", 2)
                if len(parts) == 3:
                    rid, ref, out = parts
                    fail_counts.setdefault(ref, []).append(f"{rid}: {out}")
            elif line.startswith("UNKNOWN_STOP="):
                parts = line.split("=", 1)[1].split("|", 2)
                if len(parts) >= 2:
                    rid = parts[0]
                    detail = parts[1]
                    log_tail = parts[2] if len(parts) == 3 else ""
                    unknown_stops.append((rid, detail, log_tail))
            elif line == "ACTIVE_DISPATCH=1":
                active_dispatch = True
            elif line.startswith("ACTIVE_FEATURE="):
                active_feature = line.split("=", 1)[1].strip()
            elif line.startswith("ACTIVE_ISSUE="):
                active_issue = line.split("=", 1)[1].strip()
            elif line.startswith("ACTIVE_STAGE="):
                active_stage = line.split("=", 1)[1].strip()
            elif line.startswith("ACTIVE_ELAPSED="):
                try:
                    active_elapsed = max(0, int(line.split("=", 1)[1]) // 60)
                except ValueError:
                    active_elapsed = None

        if not alive:
            alerts.append(
                HealthAlert(
                    key=f"host:runner-down:{host.label}",
                    severity="error",
                    title=f"Formann runner down on `{host.label}`",
                    detail="`run-the-queue` is not running.",
                    action=f"Restart runner on `{host.label}`.",
                    known_failure=True,
                )
            )
            runners.append(
                RunnerStatus(
                    host=host.label,
                    state="down",
                    detail="`run-the-queue` is not running",
                )
            )
        elif active_dispatch:
            runners.append(
                RunnerStatus(
                    host=host.label,
                    state="working",
                    feature=active_feature,
                    issue_ref=active_issue,
                    stage=active_stage,
                    elapsed_minutes=active_elapsed,
                )
            )
        else:
            runners.append(
                RunnerStatus(
                    host=host.label,
                    state="idle",
                    detail="Alive — watching queue",
                )
            )

        if state_missing:
            continue

        for rel in aborts:
            alerts.append(
                HealthAlert(
                    key=f"host:abort:{host.label}:{rel}",
                    severity="warn",
                    title=f"Abort marker parking `{rel}` on `{host.label}`",
                    detail=f"File `{host.state_dir}/aborted/{rel}` parks this issue.",
                    action=f"Inspect last run log, then `rm {host.state_dir}/aborted/{rel}` to resume.",
                    known_failure=True,
                )
            )

        if inflight_file and inflight_age >= stall_secs:
            mins = inflight_age // 60
            alerts.append(
                HealthAlert(
                    key=f"host:stalled:{host.label}:{Path(inflight_file).name}",
                    severity="error",
                    title=f"Stalled Formann dispatch on `{host.label}` ({mins}m silent)",
                    detail=f"`claude` is alive, but `{inflight_file}` has no output for {mins}m.",
                    action=f"Inspect runner log on `{host.label}`.",
                    known_failure=True,
                )
            )

        for ref, entries in fail_counts.items():
            if len(entries) >= 2:
                alerts.append(
                    HealthAlert(
                        key=f"host:repeat-fail:{host.label}:{ref}",
                        severity="error",
                        title=f"Repeated failure ({len(entries)}x) for {ref} on `{host.label}`",
                        detail="; ".join(entries[:3]),
                        action="Stop retrying — inspect root cause before unblocking.",
                        known_failure=True,
                    )
                )

        for rid, detail, log_tail in unknown_stops:
            alerts.append(
                HealthAlert(
                    key=f"host:unknown-stop:{host.label}:{rid}",
                    severity="error",
                    title=f"Unknown runner stop on `{host.label}` ({rid})",
                    detail=detail,
                    action="Review 1-shot diagnosis on the Board.",
                    run_id=rid,
                    known_failure=False,
                    log_tail=log_tail,
                )
            )

    return alerts, runners


def collect_runner_health(
    hosts: Sequence[RunnerHostSpec],
    *,
    stall_minutes: int = 25,
    probe_runner: ProbeRunner = default_probe_runner,
) -> list[HealthAlert]:
    """Deterministic runner health probe (zero LLM calls)."""
    alerts, _ = collect_runner_health_and_status(
        hosts,
        stall_minutes=stall_minutes,
        probe_runner=probe_runner,
    )
    return alerts


# Alias matching the brief's camelCase interface name
collectRunnerHealth = collect_runner_health


GhApiRunner = Callable[[list[str]], tuple[int, str, str]]


def _default_gh_api_runner(args: list[str]) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return p.returncode, p.stdout, p.stderr
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        return 127, "", str(exc)


def _parse_claim_commit_message(message: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in (message or "").splitlines():
        if ": " in line:
            k, v = line.split(": ", 1)
            key = k.strip().lower()
            if key in {"machine", "run", "formann", "heartbeat"}:
                fields[key] = v.strip()
    return fields


def collect_remote_claim_runners(
    repo: str,
    *,
    now_utc: dt.datetime | None = None,
    stale_after_seconds: int = 1800,
    gh_runner: GhApiRunner = _default_gh_api_runner,
) -> list[RunnerStatus]:
    """Read active `refs/formann/claims/*` from GitHub so ANY claim-holding runner appears on the Board."""
    if not repo:
        return []
    rc, stdout, _ = gh_runner(["api", f"repos/{repo}/git/matching-refs/formann/claims/"])
    if rc != 0 or not stdout.strip():
        return []
    try:
        refs = json.loads(stdout)
    except json.JSONDecodeError:
        return []
    if not isinstance(refs, list):
        return []

    now = now_utc or dt.datetime.now(dt.timezone.utc)
    prefix = "refs/formann/claims/"
    claimed: list[RunnerStatus] = []

    for item in refs:
        if not isinstance(item, dict):
            continue
        ref_name = str(item.get("ref") or "")
        if not ref_name.startswith(prefix):
            continue
        feature = ref_name[len(prefix) :].strip()
        sha = str((item.get("object") or {}).get("sha") or "").strip()
        if not feature or not sha:
            continue

        c_rc, c_out, _ = gh_runner(["api", f"repos/{repo}/git/commits/{sha}"])
        if c_rc != 0 or not c_out.strip():
            continue
        try:
            commit_obj = json.loads(c_out)
        except json.JSONDecodeError:
            continue
        if not isinstance(commit_obj, dict):
            continue

        fields = _parse_claim_commit_message(str(commit_obj.get("message") or ""))
        machine = fields.get("machine") or "unknown-runner"
        hb_raw = fields.get("heartbeat") or ""
        elapsed_mins: int | None = None
        is_stale = False
        if hb_raw:
            try:
                hb_dt = dt.datetime.fromisoformat(hb_raw.replace("Z", "+00:00"))
                age_secs = max(0.0, (now - hb_dt).total_seconds())
                elapsed_mins = int(age_secs // 60)
                is_stale = age_secs >= stale_after_seconds
            except ValueError:
                pass

        claimed.append(
            RunnerStatus(
                host=machine,
                state="working",
                feature=feature,
                stage="claim stale" if is_stale else "claimed",
                elapsed_minutes=elapsed_mins,
                detail="Remote claim on origin",
            )
        )

    return claimed


_RUNNER_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def validate_runner_host(host: str) -> str:
    """Validate a runner host name (or 'all') for safe git ref paths."""
    cleaned = (host or "").strip()
    if not cleaned or not _RUNNER_HOST_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid runner host: {host!r}")
    return cleaned


def collect_paused_runners(
    repo: str,
    *,
    gh_runner: GhApiRunner = _default_gh_api_runner,
) -> set[str]:
    """Read `refs/formann/paused/*` from GitHub and return the set of paused host names (lowercased)."""
    if not repo:
        return set()
    rc, stdout, _ = gh_runner(["api", f"repos/{repo}/git/matching-refs/formann/paused/"])
    if rc != 0 or not stdout.strip():
        return set()
    try:
        refs = json.loads(stdout)
    except json.JSONDecodeError:
        return set()
    if not isinstance(refs, list):
        return set()

    prefix = "refs/formann/paused/"
    paused: set[str] = set()
    for item in refs:
        if not isinstance(item, dict):
            continue
        ref_name = str(item.get("ref") or "")
        if ref_name.startswith(prefix):
            host = ref_name[len(prefix) :].strip().lower()
            if host:
                paused.add(host)
    return paused


def pause_runner(
    repo: str,
    host: str,
    *,
    gh_runner: GhApiRunner = _default_gh_api_runner,
) -> None:
    """Create `refs/formann/paused/<host>` on GitHub so the runner pauses cleanly (idempotent)."""
    valid_host = validate_runner_host(host)
    if not repo:
        raise ValueError("Repository is required to pause a runner")
    rc, stdout, stderr = gh_runner(["api", f"repos/{repo}/commits?per_page=1"])
    if rc != 0:
        raise RuntimeError(stderr.strip() or f"Failed to read repo HEAD commit for {repo}")
    commits = json.loads(stdout)
    if not isinstance(commits, list) or not commits or not commits[0].get("sha"):
        raise RuntimeError(f"No commits found in {repo}")
    head_sha = str(commits[0]["sha"])
    c_rc, c_out, c_err = gh_runner(
        [
            "api",
            "-X",
            "POST",
            f"repos/{repo}/git/refs",
            "-f",
            f"ref=refs/formann/paused/{valid_host}",
            "-f",
            f"sha={head_sha}",
        ]
    )
    if c_rc != 0:
        combined = f"{c_out}\n{c_err}".lower()
        if "already exists" in combined or "422" in combined:
            return
        raise RuntimeError(c_err.strip() or c_out.strip() or f"Failed to pause runner {valid_host}")


def resume_runner(
    repo: str,
    host: str,
    *,
    gh_runner: GhApiRunner = _default_gh_api_runner,
) -> None:
    """Delete `refs/formann/paused/<host>` on GitHub so the runner resumes (idempotent)."""
    valid_host = validate_runner_host(host)
    if not repo:
        raise ValueError("Repository is required to resume a runner")
    rc, out, err = gh_runner(
        [
            "api",
            "-X",
            "DELETE",
            f"repos/{repo}/git/refs/formann/paused/{valid_host}",
        ]
    )
    if rc != 0:
        combined = f"{out}\n{err}".lower()
        if "404" in combined or "not found" in combined or "does not exist" in combined:
            return
        raise RuntimeError(err.strip() or out.strip() or f"Failed to resume runner {valid_host}")


def merge_runner_statuses(
    probed: Sequence[RunnerStatus],
    remote_claims: Sequence[RunnerStatus],
    *,
    paused_hosts: Collection[str] = (),
) -> list[RunnerStatus]:
    """Merge SSH-probed runners with universal `refs/formann/claims/*` holders and pause refs."""
    paused_lower = {h.lower() for h in paused_hosts}
    all_paused = "all" in paused_lower
    claims_by_host: dict[str, RunnerStatus] = {c.host.lower(): c for c in remote_claims}
    merged: list[RunnerStatus] = []
    seen_hosts: set[str] = set()

    def _apply_pause(r: RunnerStatus) -> RunnerStatus:
        is_paused = all_paused or (r.host.lower() in paused_lower)
        if not is_paused:
            return r
        if r.state == "idle":
            return replace(r, state="paused", detail="Paused via Board")
        if r.state == "working" and "pausing" not in (r.stage or ""):
            next_stage = f"{r.stage}, pausing" if r.stage else "pausing"
            return replace(r, stage=next_stage)
        return r

    for r in probed:
        key = r.host.lower()
        seen_hosts.add(key)
        claim = claims_by_host.get(key)
        if claim is not None and r.state == "working" and not r.feature and claim.feature:
            r = replace(r, feature=claim.feature)
        merged.append(_apply_pause(r))

    for c in remote_claims:
        key = c.host.lower()
        if key not in seen_hosts:
            seen_hosts.add(key)
            merged.append(_apply_pause(c))

    return merged


def filter_new_alerts(
    alerts: Sequence[HealthAlert],
    state: dict[str, Any],
    now_ts: float,
    *,
    cooldown_hours: float = 6.0,
) -> tuple[list[HealthAlert], dict[str, Any]]:
    """Deduplicate alerts by key with cooldown; prune resolved keys immediately."""
    notified: dict[str, float] = dict(state.get("notified") or {})
    active_keys = {a.key for a in alerts}
    cooldown_secs = cooldown_hours * 3600.0

    to_send: list[HealthAlert] = []
    for a in alerts:
        last_sent = notified.get(a.key)
        if last_sent is None or (now_ts - float(last_sent) >= cooldown_secs):
            to_send.append(a)
            notified[a.key] = now_ts

    notified = {k: v for k, v in notified.items() if k in active_keys}
    next_state = dict(state)
    next_state["notified"] = notified
    next_state["last_run"] = int(now_ts)
    return to_send, next_state


def should_send_daily_nudge(
    state: dict[str, Any],
    now_utc: dt.datetime,
    *,
    enabled: bool = True,
    menu_hour: int = 11,
    tz_name: str = "Europe/Oslo",
) -> tuple[bool, str]:
    """Return (due, today_iso) for once-per-weekday pre-lunch nudge window."""
    if not enabled:
        return False, ""
    local_now = now_utc.astimezone(ZoneInfo(tz_name))
    today_iso = local_now.date().isoformat()
    if local_now.weekday() >= 5:
        return False, today_iso
    if local_now.hour < menu_hour:
        return False, today_iso
    if state.get("last_menu_date") == today_iso:
        return False, today_iso
    return True, today_iso


def format_slack_nudge(
    board_state: BoardState,
    new_alerts: Sequence[HealthAlert] = (),
    *,
    board_url: str = "",
    kind: str = "daily",
) -> str:
    """Render a concise 1-line Slack nudge linking to the Board (no multi-line walls of text)."""
    link = f" — <{board_url}|Open Board>" if board_url else ""
    if kind == "interrupt" and new_alerts:
        first = new_alerts[0].title
        extra = f" (+{len(new_alerts) - 1} more)" if len(new_alerts) > 1 else ""
        return f"🚨 *Formann* ({board_state.repo}): {first}{extra}{link}"

    parts: list[str] = []
    returned_n = len(board_state.returned_to_human) + len(board_state.watchdog_errors)
    if returned_n:
        parts.append(f"{returned_n} returned/health")
    if board_state.tier1_batch_ready:
        parts.append(f"{len(board_state.tier1_batch_ready)} Tier-1 batch")
    if board_state.auto_merged_today:
        parts.append(f"{len(board_state.auto_merged_today)} auto-merged")
    if board_state.tier2_human_eye:
        parts.append(f"{len(board_state.tier2_human_eye)} Tier-2 eye")
    if board_state.triage_priority:
        parts.append(f"{len(board_state.triage_priority)} needs-triage")

    summary = ", ".join(parts) if parts else "all green"
    return f"📋 *Formann Board* ({board_state.repo}): {summary}{link}"


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def _chat_trigger(thread_key: str, title: str, label: str = "Chat") -> str:
    return (
        f'<button type="button" class="btn small chat-trigger" '
        f'data-thread-key="{_esc(thread_key)}" '
        f'data-thread-title="{_esc(title)}" '
        f'onclick="openBoardThreadFromEl(this)">{_esc(label)}</button>'
    )


def _alert_thread_key(alert: HealthAlert) -> str:
    parts = (alert.key or "").split(":")
    if len(parts) >= 3 and parts[0] == "host" and parts[2]:
        candidate = f"runner:{parts[2]}"
        if ".." not in candidate and "/" not in candidate and "\\" not in candidate:
            return candidate
    return "general"


def render_active_runners_card_html(
    runners: Sequence[RunnerStatus],
    repo: str = "",
    *,
    paused_hosts: Collection[str] = (),
) -> str:
    """Render the Active Runners HTML card with XSS escaping, Pause/Resume controls, and Chat triggers."""
    if not runners:
        return ""
    paused_lower = {h.lower() for h in paused_hosts}
    all_paused = "all" in paused_lower
    runner_rows: list[str] = []
    for r in runners:
        host_paused = all_paused or (r.host.lower() in paused_lower) or r.state == "paused"
        if r.state == "working":
            row_cls = "row"
            pill_cls = "pill explore-pill"
            pill_txt = f"Working · {r.elapsed_minutes}m" if r.elapsed_minutes is not None else "Working"
            work_parts: list[str] = []
            if r.feature:
                work_parts.append(f"<strong>{_esc(r.feature)}</strong>")
            if r.issue_ref:
                if r.issue_ref.startswith("#") and r.issue_ref[1:].isdigit() and repo:
                    issue_url = f"https://github.com/{repo}/issues/{r.issue_ref[1:]}"
                    work_parts.append(f'<a href="{_esc(issue_url)}" target="_blank">{_esc(r.issue_ref)}</a>')
                else:
                    work_parts.append(f"<code>{_esc(r.issue_ref)}</code>")
            if r.stage:
                work_parts.append(f"({ _esc(r.stage) })")
            summary = " · ".join(work_parts) if work_parts else "Active dispatch in progress"
        elif r.state == "paused":
            row_cls = "row warn"
            pill_cls = "pill warn"
            pill_txt = "Paused"
            summary = _esc(r.detail or "Paused via Board")
        elif r.state == "idle":
            row_cls = "row"
            pill_cls = "pill ok"
            pill_txt = "Idle"
            summary = _esc(r.detail or "Alive — watching queue")
        elif r.state == "down":
            row_cls = "row danger"
            pill_cls = "pill danger"
            pill_txt = "Down"
            summary = _esc(r.detail or "Runner process not running")
        else:
            row_cls = "row warn"
            pill_cls = "pill warn"
            pill_txt = "Unreachable"
            summary = _esc(r.detail or "Host unreachable")

        pause_action = "resume" if host_paused else "pause"
        pause_label = "Resume" if host_paused else "Pause"
        pause_btn = (
            f'<button type="button" class="btn small runner-pause-btn" '
            f'data-runner-host="{_esc(r.host)}" '
            f'data-runner-action="{pause_action}" '
            f'onclick="toggleRunnerPause(this)">{pause_label}</button>'
        )

        runner_rows.append(
            f'<li class="{row_cls}"><div class="row-main"><strong>{_esc(r.host)}</strong> '
            f'<span class="sub">— {summary}</span></div>'
            f'<div class="pills"><span class="{pill_cls}">{_esc(pill_txt)}</span>'
            f'{pause_btn}'
            f'{_chat_trigger(f"runner:{r.host}", f"Runner {r.host}")}</div></li>'
        )
    all_action = "resume" if all_paused else "pause"
    all_label = "Resume All" if all_paused else "Pause All"
    return (
        '<section class="card" id="active-runners-card">'
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:14px;">'
        '<h2 style="margin:0;">Active Runners</h2>'
        f'<button type="button" class="btn small runner-pause-btn" '
        f'data-runner-host="all" data-runner-action="{all_action}" '
        f'onclick="toggleRunnerPause(this)">{all_label}</button>'
        '</div>'
        f'<ul class="list">{"".join(runner_rows)}</ul>'
        '</section>'
    )


def render_board_html(board_state: BoardState, *, tz_name: str = "Europe/Oslo") -> str:
    """Render a calm, zero-dependency, self-contained, XSS-safe HTML Formann Board."""
    repo = board_state.repo
    try:
        ts = dt.datetime.fromisoformat(board_state.generated_at).astimezone(ZoneInfo(tz_name))
        updated_str = ts.strftime("%Y-%m-%d %H:%M %Z")
    except Exception:
        updated_str = board_state.generated_at

    runners = board_state.runners
    errs = board_state.watchdog_errors
    sec = board_state.security_issues
    returned = board_state.returned_to_human
    t1 = board_state.tier1_batch_ready
    t2 = board_state.tier2_human_eye
    auto_merged = board_state.auto_merged_today
    prio = board_state.triage_priority
    expl = board_state.triage_explore
    diagnoses = board_state.diagnoses

    # Active Runners card (live status per configured host: Working / Idle / Down / Unreachable)
    runners_card_html = render_active_runners_card_html(runners, repo)

    # Slot 1: Security, Health & Returned to Human (+ bounded 1-shot diagnosis cards)
    if not errs and not sec and not returned and not diagnoses:
        slot1_html = '<div class="empty ok">All green — no runner errors, returned issues, or urgent security items.</div>'
    else:
        items: list[str] = []
        for e in errs:
            items.append(
                f'<li class="row danger"><div class="row-main"><strong>{_esc(e.title)}</strong>'
                f'<div class="sub">{_esc(e.detail)} → <em>{_esc(e.action)}</em></div></div>'
                f'<div class="pills">{_chat_trigger(_alert_thread_key(e), e.title)}</div></li>'
            )
        for diag in diagnoses:
            items.append(
                f'<li class="row warn"><div class="row-main"><strong>Returned to Human — Diagnosis ({_esc(diag.run_id)})</strong>'
                f'<div class="sub">{_esc(diag.hypothesis)} → <em>{_esc(diag.next_step)}</em></div></div>'
                f'<div class="pills"><span class="pill warn">1-shot diagnosis</span>'
                f'{_chat_trigger("general", f"Diagnosis ({diag.run_id})")}</div></li>'
            )
        for iss in returned:
            diag_html = ""
            if iss.diagnosis is not None:
                diag_html = (
                    f'<div class="sub">{_esc(iss.diagnosis.hypothesis)} '
                    f'→ <em>{_esc(iss.diagnosis.next_step)}</em></div>'
                )
            items.append(
                f'<li class="row warn"><div class="row-main"><a href="{_esc(iss.url)}" target="_blank">#{iss.number}</a> '
                f'<strong>{_esc(iss.title)}</strong>{diag_html}</div>'
                f'<div class="pills"><span class="pill warn">Returned to Human</span>'
                f'{_chat_trigger(f"issue:{iss.number}", f"Issue #{iss.number} — {iss.title}")}</div></li>'
            )
        for iss in sec:
            items.append(
                f'<li class="row danger"><div class="row-main"><a href="{_esc(iss.url)}" target="_blank">#{iss.number}</a> '
                f'<strong>{_esc(iss.title)}</strong></div>'
                f'<div class="pills"><span class="pill danger">Security HITL</span>'
                f'{_chat_trigger(f"issue:{iss.number}", f"Issue #{iss.number} — {iss.title}")}</div></li>'
            )
        slot1_html = f'<ul class="list">{"".join(items)}</ul>'

    # Slot 2a: Tier 1 Batch-Merge Ready + Auto-Merged Today receipt
    if not t1:
        t1_html = '<div class="empty">No Tier-1 PRs waiting for batch merge.</div>'
    else:
        batch_cmd = " && ".join(
            f"gh pr merge {p.number} --repo {repo} --squash" for p in t1
        )
        t1_rows = "".join(
            f'<li class="row"><div class="row-main"><a href="{_esc(p.url)}" target="_blank">#{p.number}</a> '
            f'{_esc(p.title)}</div><div class="pills"><span class="pill ok">Proven · Tier 1</span>'
            f'{_chat_trigger(f"pr:{p.number}", f"PR #{p.number} — {p.title}")}</div></li>'
            for p in t1
        )
        t1_html = (
            f'<ul class="list">{t1_rows}</ul>'
            f'<div class="cmd-box"><code id="batch-cmd">{_esc(batch_cmd)}</code>'
            f'<button class="btn primary" onclick="copyText(\'batch-cmd\', this)">Copy batch merge</button></div>'
        )

    auto_merged_html = ""
    if auto_merged:
        am_rows = "".join(
            f'<li class="row"><div class="row-main"><a href="{_esc(r.url)}" target="_blank">#{r.number}</a> '
            f'{_esc(r.title)}</div><div class="pills"><span class="pill ok">Auto-merged</span>'
            f'{_chat_trigger(f"pr:{r.number}", f"PR #{r.number} — {r.title}")}</div></li>'
            for r in auto_merged
        )
        auto_merged_html = (
            '<div class="auto-merged">'
            f'<h3>Auto-merged today ({len(auto_merged)})</h3>'
            f'<ul class="list">{am_rows}</ul>'
            '</div>'
        )

    # Slot 2b: Tier 2 Human Eye
    if not t2:
        t2_html = '<div class="empty ok">0 Tier-2 PRs waiting on human review.</div>'
    else:
        t2_rows: list[str] = []
        for p in t2:
            badges = "".join(
                f'<span class="pill warn">{_esc(r)}</span>' for r in p.reasons[:4]
            )
            t2_rows.append(
                f'<li class="row"><div class="row-main"><a href="{_esc(p.url)}" target="_blank">#{p.number}</a> '
                f'<strong>{_esc(p.title)}</strong> · <a href="{_esc(p.url)}" target="_blank">Proof Card</a></div>'
                f'<div class="pills">{badges}{_chat_trigger(f"pr:{p.number}", f"PR #{p.number} — {p.title}")}</div></li>'
            )
        t2_html = f'<ul class="list">{"".join(t2_rows)}</ul>'

    draft_note = (
        f'<div class="footnote">Draft/WIP PRs hidden from mandatory review: {board_state.draft_count}</div>'
        if board_state.draft_count
        else ""
    )

    # Slot 3: Spec / Triage Queue (strictly /triage #<n>, never bypassing triage)
    if not prio:
        prio_html = '<div class="empty ok">0 priority issues waiting — let runners stay idle.</div>'
    else:
        prio_rows: list[str] = []
        for idx, iss in enumerate(prio):
            triage_cmd = f"/triage #{iss.number}"
            cid = f"triage-cmd-{idx}"
            prio_rows.append(
                f'<li class="row"><div class="row-main"><a href="{_esc(iss.url)}" target="_blank">#{iss.number}</a> '
                f'{_esc(iss.title)}</div>'
                f'<div class="actions"><code id="{cid}" class="hidden">{_esc(triage_cmd)}</code>'
                f'<button class="btn small" onclick="copyText(\'{cid}\', this)">Copy /triage</button> '
                f'{_chat_trigger(f"issue:{iss.number}", f"Issue #{iss.number} — {iss.title}")}</div></li>'
            )
        prio_html = f'<ul class="list">{"".join(prio_rows)}</ul>'

    expl_html = ""
    if expl:
        e0 = expl[0]
        expl_cmd = f"/triage #{e0.number}"
        expl_html = (
            '<div class="explore">'
            f'<div class="row-main"><span class="pill explore-pill">EXPLORE (optional)</span> '
            f'<a href="{_esc(e0.url)}" target="_blank">#{e0.number}</a> {_esc(e0.title)}</div>'
            f'<div class="actions"><code id="explore-cmd" class="hidden">{_esc(expl_cmd)}</code>'
            '<button class="btn small" onclick="copyText(\'explore-cmd\', this)">Copy /triage</button> '
            f'{_chat_trigger(f"issue:{e0.number}", f"Issue #{e0.number} — {e0.title}")}</div>'
            '</div>'
        )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Formann Supervisor Board — {_esc(repo)}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Raleway:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {{
    /* Omumu default Brand tokens (V3.95__brand.sql + SemanticColors.java) */
    --brand-primary: #215fa6;
    --brand-primary-hover: #194b86;
    --brand-primary-container: #e4eefb;
    --brand-on-primary-container: #123a6b;
    --brand-accent: #9c432c;
    --brand-font-family: "Raleway", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    --brand-shape-small: 6px;
    --brand-shape-medium: 12px;
    --brand-shape-large: 16px;
    --brand-shape-full: 9999px;

    --surface: #f8f9fc;
    --surface-card: #ffffff;
    --surface-subtle: #f1f4f9;
    --outline: #d6dde8;
    --on-surface: #1a1c1e;
    --on-surface-muted: #5b6472;

    --ok: #198754;
    --ok-bg: #d4edda;
    --ok-text: #155724;
    --warn: #856404;
    --warn-bg: #fff3cd;
    --warn-border: #f0d78c;
    --danger: #ba1a1a;
    --danger-bg: #ffdad6;
    --danger-text: #410002;
    --danger-border: #f1b4ae;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 28px 20px; background: var(--surface); color: var(--on-surface);
    font-family: var(--brand-font-family);
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }}
  .wrap {{ max-width: 1080px; margin: 0 auto; width: 100%; }}
  header {{
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline;
    gap: 12px; margin-bottom: 22px; border-bottom: 1px solid var(--outline); padding-bottom: 14px;
  }}
  h1 {{
    margin: 0; font-size: 1.55rem; font-weight: 700; letter-spacing: -0.015em;
    color: var(--brand-primary);
  }}
  .meta {{ color: var(--on-surface-muted); font-size: 0.9rem; font-weight: 500; }}
  .stats {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
    gap: 14px; margin-bottom: 22px;
  }}
  .stat {{
    background: var(--surface-card); border: 1px solid var(--outline);
    border-radius: var(--brand-shape-medium); padding: 14px 18px;
    box-shadow: 0 1px 2px rgba(26, 28, 30, 0.04);
  }}
  .stat .num {{ font-size: 1.75rem; font-weight: 700; line-height: 1.2; color: var(--brand-primary); }}
  .stat .lbl {{ color: var(--on-surface-muted); font-size: 0.78rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-top: 4px; }}
  .stat.ok .num {{ color: var(--ok); }}
  .stat.warn .num {{ color: var(--brand-accent); }}
  .stat.danger .num {{ color: var(--danger); }}
  .grid {{ display: grid; grid-template-columns: minmax(0, 1fr); gap: 18px; }}
  .card {{
    background: var(--surface-card); border: 1px solid var(--outline);
    border-radius: var(--brand-shape-large); padding: 20px 22px;
    box-shadow: 0 1px 3px rgba(26, 28, 30, 0.05);
    min-width: 0; overflow: hidden;
  }}
  .card h2 {{
    margin: 0 0 14px; font-size: 1.05rem; font-weight: 700; color: var(--on-surface);
  }}
  .card h3 {{ margin: 16px 0 8px; font-size: 0.92rem; font-weight: 700; color: var(--ok-text); }}
  .list {{ list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 10px; }}
  .row {{
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start;
    gap: 8px 16px; padding: 11px 14px; border: 1px solid var(--outline);
    border-radius: var(--brand-shape-medium); background: var(--surface-subtle);
    min-width: 0;
  }}
  .row-main {{
    flex: 1 1 320px; min-width: 0; overflow-wrap: anywhere; word-break: break-word;
  }}
  .row.danger {{ border-color: var(--danger-border); background: #fff5f4; }}
  .row.warn {{ border-color: var(--warn-border); background: #fffdf5; }}
  a {{ color: var(--brand-primary); text-decoration: none; font-weight: 700; }}
  a:hover {{ color: var(--brand-primary-hover); text-decoration: underline; }}
  .sub {{ color: var(--on-surface-muted); font-size: 0.86rem; margin-top: 3px; }}
  .pills {{
    display: flex; flex-wrap: wrap; gap: 6px; align-items: center;
    justify-content: flex-end; max-width: 100%;
  }}
  .pill {{
    font-size: 0.76rem; padding: 3px 10px; border-radius: var(--brand-shape-full);
    font-weight: 600; line-height: 1.35;
    white-space: normal; overflow-wrap: anywhere; max-width: 100%;
  }}
  .pill.ok {{ background: var(--ok-bg); color: var(--ok-text); border: 1px solid rgba(25, 135, 84, 0.25); }}
  .pill.warn {{ background: var(--warn-bg); color: var(--warn); border: 1px solid var(--warn-border); }}
  .pill.danger {{ background: var(--danger-bg); color: var(--danger-text); border: 1px solid var(--danger-border); }}
  .pill.explore-pill {{ background: var(--brand-primary-container); color: var(--brand-on-primary-container); border: 1px solid rgba(33, 95, 166, 0.25); }}
  .empty {{ color: var(--on-surface-muted); font-size: 0.92rem; padding: 4px 2px; }}
  .empty.ok {{ color: var(--ok-text); font-weight: 500; }}
  .cmd-box {{
    margin-top: 12px; display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
    background: var(--surface-subtle); border: 1px solid var(--outline);
    border-radius: var(--brand-shape-medium); padding: 10px 12px; max-width: 100%;
  }}
  .cmd-box code {{
    flex: 1 1 240px; min-width: 0; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 0.82rem; color: var(--on-surface); overflow-x: auto; white-space: nowrap;
  }}
  .actions {{ flex-shrink: 0; }}
  .btn {{
    background: var(--surface-card); color: var(--brand-primary);
    border: 1px solid var(--brand-primary); border-radius: var(--brand-shape-small);
    padding: 6px 12px; font-family: inherit; font-size: 0.82rem; font-weight: 600; cursor: pointer;
  }}
  .btn:hover {{ background: var(--brand-primary-container); }}
  .btn.primary {{ background: var(--brand-primary); color: #ffffff; }}
  .btn.primary:hover {{ background: var(--brand-primary-hover); }}
  .btn.small {{ padding: 4px 10px; font-size: 0.78rem; }}
  .hidden {{ display: none; }}
  .explore {{
    margin-top: 12px; padding: 11px 14px; border: 1px dashed rgba(33, 95, 166, 0.45);
    border-radius: var(--brand-shape-medium); display: flex; flex-wrap: wrap;
    justify-content: space-between; align-items: center; gap: 10px;
    background: var(--brand-primary-container);
  }}
  .footnote {{ margin-top: 10px; color: var(--on-surface-muted); font-size: 0.84rem; }}
  .header-right {{ display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }}
  .drawer-backdrop {{
    position: fixed; inset: 0; background: rgba(26, 28, 30, 0.35);
    z-index: 900; opacity: 0; pointer-events: none; transition: opacity 0.18s ease;
  }}
  .drawer-backdrop.open {{ opacity: 1; pointer-events: auto; }}
  .drawer {{
    position: fixed; top: 0; right: 0; height: 100vh; width: min(520px, 100vw);
    background: var(--surface-card); border-left: 1px solid var(--outline);
    box-shadow: -8px 0 28px rgba(26, 28, 30, 0.14);
    z-index: 950; display: flex; flex-direction: column;
    transform: translateX(100%); transition: transform 0.2s ease, width 0.2s ease;
  }}
  .drawer.open {{ transform: translateX(0); }}
  .drawer.fullscreen {{ width: 100vw; border-left: none; }}
  .drawer-header {{
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 14px 18px; border-bottom: 1px solid var(--outline);
    background: var(--surface);
  }}
  .drawer-title-wrap {{ min-width: 0; flex: 1; }}
  .drawer-title {{ margin: 0; font-size: 1.05rem; font-weight: 700; color: var(--brand-primary); }}
  .drawer-key {{ font-size: 0.76rem; color: var(--on-surface-muted); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
  .drawer-controls {{ display: flex; align-items: center; gap: 6px; flex-shrink: 0; }}
  .drawer-chips {{
    display: flex; flex-wrap: wrap; gap: 6px; padding: 10px 18px;
    border-bottom: 1px solid var(--outline); background: var(--surface-subtle);
  }}
  .drawer-chips:empty {{ display: none; }}
  .chip {{
    background: var(--surface-card); color: var(--brand-on-primary-container);
    border: 1px solid rgba(33, 95, 166, 0.3); border-radius: var(--brand-shape-full);
    padding: 4px 11px; font-family: inherit; font-size: 0.78rem; font-weight: 600; cursor: pointer;
  }}
  .chip:hover {{ background: var(--brand-primary-container); }}
  .drawer-status {{
    padding: 8px 18px; font-size: 0.82rem; font-weight: 600;
    color: var(--warn); background: var(--warn-bg); border-bottom: 1px solid var(--warn-border);
  }}
  .drawer-status:empty {{ display: none; }}
  .drawer-messages {{
    flex: 1; overflow-y: auto; padding: 16px 18px;
    display: flex; flex-direction: column; gap: 12px;
  }}
  .msg {{
    max-width: 92%; padding: 10px 13px; border-radius: var(--brand-shape-medium);
    font-size: 0.9rem; white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-word;
  }}
  .msg.user {{
    align-self: flex-end; background: var(--brand-primary); color: #ffffff;
  }}
  .msg.assistant {{
    align-self: flex-start; background: var(--surface-subtle);
    border: 1px solid var(--outline); color: var(--on-surface);
  }}
  .msg.error {{
    align-self: flex-start; background: var(--danger-bg);
    border: 1px solid var(--danger-border); color: var(--danger-text);
  }}
  .drawer-form {{
    display: flex; gap: 8px; padding: 12px 18px; border-top: 1px solid var(--outline);
    background: var(--surface);
  }}
  .drawer-input {{
    flex: 1; min-width: 0; resize: none; padding: 8px 10px;
    border: 1px solid var(--outline); border-radius: var(--brand-shape-small);
    font-family: inherit; font-size: 0.9rem; color: var(--on-surface); background: var(--surface-card);
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Formann Supervisor Board</h1>
    <div class="header-right">
      <div class="meta">{_esc(repo)} · Updated {_esc(updated_str)} · Live updates</div>
      <button type="button" class="btn" id="refresh-board-btn" onclick="triggerBoardRefresh(this)">Refresh</button>
      <button type="button" class="btn primary" id="ask-formann-btn" data-thread-key="general" onclick="openBoardThread('general', 'Ask Formann')">Ask Formann</button>
    </div>
  </header>

  <section class="stats">
    <div class="stat {'danger' if (errs or sec or returned or diagnoses) else 'ok'}">
      <div class="num">{len(errs) + len(sec) + len(returned)}</div>
      <div class="lbl">Alerts &amp; Returned</div>
    </div>
    <div class="stat ok">
      <div class="num">{len(t1)}</div>
      <div class="lbl">Tier-1 Batch Merge</div>
    </div>
    <div class="stat {'warn' if t2 else 'ok'}">
      <div class="num">{len(t2)}</div>
      <div class="lbl">Tier-2 Human Eye</div>
    </div>
    <div class="stat">
      <div class="num">{len(prio)}</div>
      <div class="lbl">Needs Triage</div>
    </div>
  </section>

  <div class="grid">
    {runners_card_html}

    <section class="card">
      <h2>[1] Alerts, Security &amp; Returned to Human (Tier 2)</h2>
      {slot1_html}
    </section>

    <section class="card">
      <h2>[2a] Tier 1 — Batch-Merge Ready ({len(t1)})</h2>
      {t1_html}
      {auto_merged_html}
    </section>

    <section class="card">
      <h2>[2b] Tier 2 — Human Eye Required ({len(t2)})</h2>
      {t2_html}
      {draft_note}
    </section>

    <section class="card">
      <h2>[3] Spec / Triage Queue (Formann <code>needs-triage</code>)</h2>
      {prio_html}
      {expl_html}
    </section>
  </div>
</div>

<div id="drawer-backdrop" class="drawer-backdrop" onclick="closeBoardThread()"></div>
<aside id="board-thread-drawer" class="drawer" aria-hidden="true" aria-label="Board Thread">
  <div class="drawer-header">
    <div class="drawer-title-wrap">
      <h2 id="drawer-title" class="drawer-title">Ask Formann</h2>
      <div id="drawer-key" class="drawer-key">general</div>
    </div>
    <div class="drawer-controls">
      <button type="button" class="btn small" id="drawer-reset-btn" onclick="resetBoardThread()">Reset</button>
      <button type="button" class="btn small" id="drawer-fullscreen-btn" aria-pressed="false" onclick="toggleDrawerFullscreen()">Expand</button>
      <button type="button" class="btn small" id="drawer-close-btn" onclick="closeBoardThread()">Close</button>
    </div>
  </div>
  <div id="drawer-chips" class="drawer-chips"></div>
  <div id="drawer-status" class="drawer-status" role="status"></div>
  <div id="drawer-messages" class="drawer-messages"></div>
  <form id="drawer-form" class="drawer-form" onsubmit="submitBoardMessage(event)">
    <textarea id="drawer-input" class="drawer-input" rows="2" placeholder="Ask Formann (read-only code, skills, triage, PR review)..." required></textarea>
    <button type="submit" class="btn primary" id="drawer-send-btn">Send</button>
  </form>
</aside>

<script>
function copyText(id, btn) {{
  const text = document.getElementById(id).textContent;
  const flash = () => {{
    const prev = btn.textContent;
    btn.textContent = 'Copied!';
    setTimeout(() => btn.textContent = prev, 1500);
  }};
  if (navigator.clipboard && window.isSecureContext) {{
    navigator.clipboard.writeText(text).then(flash).catch(() => fallbackCopy(text, flash));
  }} else {{
    fallbackCopy(text, flash);
  }}
}}
function fallbackCopy(text, onDone) {{
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.style.position = 'fixed';
  ta.style.top = '-9999px';
  document.body.appendChild(ta);
  ta.select();
  try {{ document.execCommand('copy'); onDone(); }} finally {{ document.body.removeChild(ta); }}
}}

let activeThreadKey = 'general';
let threadStreaming = false;

function setDrawerStatus(text) {{
  const el = document.getElementById('drawer-status');
  if (el) el.textContent = text || '';
}}

function appendMessageBubble(role, text) {{
  const list = document.getElementById('drawer-messages');
  const div = document.createElement('div');
  div.className = 'msg ' + role;
  div.textContent = text || '';
  list.appendChild(div);
  list.scrollTop = list.scrollHeight;
  return div;
}}

function renderThreadMessages(messages) {{
  const list = document.getElementById('drawer-messages');
  list.textContent = '';
  if (!messages || !messages.length) {{
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = 'No messages yet. Pick a quick action or ask Formann below.';
    list.appendChild(empty);
    return;
  }}
  for (const m of messages) {{
    appendMessageBubble(m.role === 'user' ? 'user' : 'assistant', m.text || '');
  }}
}}

function renderThreadChips(chips) {{
  const box = document.getElementById('drawer-chips');
  box.textContent = '';
  for (const c of (chips || [])) {{
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'chip';
    btn.textContent = c.label || '';
    btn.addEventListener('click', () => sendBoardMessage(c.prompt || c.label || ''));
    box.appendChild(btn);
  }}
}}

function openBoardThreadFromEl(el) {{
  const key = el.getAttribute('data-thread-key') || 'general';
  const title = el.getAttribute('data-thread-title') || key;
  openBoardThread(key, title);
}}

async function openBoardThread(key, title) {{
  activeThreadKey = key || 'general';
  const drawer = document.getElementById('board-thread-drawer');
  const backdrop = document.getElementById('drawer-backdrop');
  document.getElementById('drawer-title').textContent = title || activeThreadKey;
  document.getElementById('drawer-key').textContent = activeThreadKey;
  setDrawerStatus('');
  drawer.classList.add('open');
  drawer.setAttribute('aria-hidden', 'false');
  backdrop.classList.add('open');
  try {{
    const resp = await fetch('/api/threads/' + encodeURIComponent(activeThreadKey));
    const data = await resp.json();
    if (!resp.ok) {{
      setDrawerStatus(data.error || ('Failed to load thread (' + resp.status + ')'));
      return;
    }}
    if (data.title) document.getElementById('drawer-title').textContent = data.title;
    renderThreadMessages(data.messages || []);
    renderThreadChips(data.chips || []);
  }} catch (err) {{
    setDrawerStatus('Unable to load Board Thread: ' + String(err));
  }}
}}

function closeBoardThread() {{
  const drawer = document.getElementById('board-thread-drawer');
  const backdrop = document.getElementById('drawer-backdrop');
  drawer.classList.remove('open');
  drawer.setAttribute('aria-hidden', 'true');
  backdrop.classList.remove('open');
}}

function toggleDrawerFullscreen() {{
  const drawer = document.getElementById('board-thread-drawer');
  const btn = document.getElementById('drawer-fullscreen-btn');
  const isFull = drawer.classList.toggle('fullscreen');
  btn.textContent = isFull ? 'Collapse' : 'Expand';
  btn.setAttribute('aria-pressed', isFull ? 'true' : 'false');
}}

async function resetBoardThread() {{
  setDrawerStatus('');
  try {{
    const resp = await fetch('/api/threads/' + encodeURIComponent(activeThreadKey) + '/reset', {{
      method: 'POST',
    }});
    const data = await resp.json();
    if (resp.status === 409) {{
      setDrawerStatus(data.error || 'Thread is currently busy');
      return;
    }}
    if (!resp.ok) {{
      setDrawerStatus(data.error || ('Failed to reset thread (' + resp.status + ')'));
      return;
    }}
    renderThreadMessages(data.messages || []);
    renderThreadChips(data.chips || []);
  }} catch (err) {{
    setDrawerStatus('Unable to reset thread: ' + String(err));
  }}
}}

async function refreshBoardCards() {{
  try {{
    const resp = await fetch('/?t=' + Date.now(), {{ cache: 'no-store' }});
    if (!resp.ok) return;
    const htmlText = await resp.text();
    const doc = new DOMParser().parseFromString(htmlText, 'text/html');
    const newMeta = doc.querySelector('.meta');
    const curMeta = document.querySelector('.meta');
    if (newMeta && curMeta) curMeta.replaceWith(newMeta);
    const newStats = doc.querySelector('.stats');
    const curStats = document.querySelector('.stats');
    if (newStats && curStats) curStats.replaceWith(newStats);
    const newGrid = doc.querySelector('.grid');
    const curGrid = document.querySelector('.grid');
    if (newGrid && curGrid) curGrid.replaceWith(newGrid);
  }} catch (_err) {{
    // Best-effort in-place refresh without closing the open drawer
  }}
}}

function applyRunnersCardHtml(cardHtml) {{
  if (!cardHtml) return;
  const doc = new DOMParser().parseFromString(cardHtml, 'text/html');
  const newCard = doc.getElementById('active-runners-card');
  if (!newCard) return;
  const curCard = document.getElementById('active-runners-card');
  if (curCard) {{
    curCard.replaceWith(newCard);
    return;
  }}
  const grid = document.querySelector('.grid');
  if (grid) grid.prepend(newCard);
}}

async function toggleRunnerPause(btn) {{
  const host = btn.getAttribute('data-runner-host') || '';
  const action = btn.getAttribute('data-runner-action') || 'pause';
  if (!host) return;
  const prev = btn.textContent;
  btn.disabled = true;
  btn.textContent = action === 'pause' ? 'Pausing...' : 'Resuming...';
  try {{
    const resp = await fetch('/api/runners/' + encodeURIComponent(host) + '/' + action, {{
      method: 'POST',
    }});
    const data = await resp.json();
    if (resp.ok && data.html) {{
      applyRunnersCardHtml(data.html);
      return;
    }}
  }} catch (_err) {{
  }}
  btn.disabled = false;
  btn.textContent = prev;
}}

async function triggerBoardRefresh(btn) {{
  const prev = btn ? btn.textContent : '';
  if (btn) {{ btn.disabled = true; btn.textContent = 'Refreshing...'; }}
  try {{
    const resp = await fetch('/api/board/refresh', {{ method: 'POST' }});
    if (resp.ok) await refreshBoardCards();
  }} catch (_err) {{
  }} finally {{
    if (btn) {{ btn.disabled = false; btn.textContent = prev || 'Refresh'; }}
  }}
}}

(function subscribeBoardUpdates() {{
  if (typeof EventSource !== 'undefined') {{
    const es = new EventSource('/api/board/events');
    es.addEventListener('board_updated', () => refreshBoardCards());
    es.addEventListener('runners_updated', (ev) => {{
      try {{
        const payload = JSON.parse(ev.data || '{{}}');
        if (payload.html) applyRunnersCardHtml(payload.html);
      }} catch (_e) {{}}
    }});
  }}
  setInterval(refreshBoardCards, 300000);
}})();

function submitBoardMessage(ev) {{
  ev.preventDefault();
  const input = document.getElementById('drawer-input');
  const text = (input.value || '').trim();
  if (!text) return;
  input.value = '';
  sendBoardMessage(text);
}}

async function sendBoardMessage(text) {{
  const cleaned = (text || '').trim();
  if (!cleaned || threadStreaming) return;
  threadStreaming = true;
  setDrawerStatus('');
  const list = document.getElementById('drawer-messages');
  if (list.firstElementChild && list.firstElementChild.classList.contains('empty')) {{
    list.textContent = '';
  }}
  const userBubble = appendMessageBubble('user', cleaned);
  const assistantBubble = appendMessageBubble('assistant', '');
  const sendBtn = document.getElementById('drawer-send-btn');
  sendBtn.disabled = true;

  try {{
    const resp = await fetch('/api/threads/' + encodeURIComponent(activeThreadKey) + '/messages', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ text: cleaned }}),
    }});
    if (!resp.ok) {{
      let errMsg = 'Request failed (' + resp.status + ')';
      try {{
        const errData = await resp.json();
        if (errData && errData.error) errMsg = errData.error;
      }} catch (_e) {{}}
      if (resp.status === 409) {{
        userBubble.remove();
        assistantBubble.remove();
        setDrawerStatus(errMsg);
        return;
      }}
      assistantBubble.className = 'msg error';
      assistantBubble.textContent = errMsg;
      setDrawerStatus(errMsg);
      return;
    }}

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (true) {{
      const {{ value, done }} = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, {{ stream: true }});
      const frames = buffer.split('\\n\\n');
      buffer = frames.pop() || '';
      for (const frame of frames) {{
        let evName = 'message';
        let dataStr = '';
        for (const line of frame.split('\\n')) {{
          if (line.startsWith('event:')) evName = line.slice(6).trim();
          else if (line.startsWith('data:')) dataStr += line.slice(5).trim();
        }}
        if (!dataStr) continue;
        let payload = {{}};
        try {{ payload = JSON.parse(dataStr); }} catch (_e) {{}}
        if (evName === 'delta' && payload.text) {{
          assistantBubble.textContent += payload.text;
          list.scrollTop = list.scrollHeight;
        }} else if (evName === 'done') {{
          refreshBoardCards();
        }} else if (evName === 'error') {{
          assistantBubble.className = 'msg error';
          assistantBubble.textContent = payload.error || 'Stream error';
          setDrawerStatus(payload.error || 'Stream error');
        }}
      }}
    }}
  }} catch (err) {{
    assistantBubble.className = 'msg error';
    assistantBubble.textContent = 'Connection error: ' + String(err);
  }} finally {{
    threadStreaming = false;
    sendBtn.disabled = false;
  }}
}}
</script>
</body>
</html>
"""


# Alias matching the brief's camelCase interface name
renderBoardHtml = render_board_html


def write_board_html(board_state: BoardState, out_path: Path, *, tz_name: str = "Europe/Oslo") -> Path:
    """Atomically write the rendered HTML Board to out_path."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_text(render_board_html(board_state, tz_name=tz_name), encoding="utf-8")
    os.replace(tmp_path, out_path)
    return out_path


def _serialize_issue(iss: IssueRef) -> dict[str, Any]:
    return {
        "number": iss.number,
        "title": iss.title,
        "url": iss.url,
        "labels": list(iss.labels),
        "updated_at": iss.updated_at,
        "diagnosis": (
            {
                "run_id": iss.diagnosis.run_id,
                "hypothesis": iss.diagnosis.hypothesis,
                "next_step": iss.diagnosis.next_step,
                "cached": iss.diagnosis.cached,
            }
            if iss.diagnosis is not None
            else None
        ),
    }


def _deserialize_issue(raw: dict[str, Any]) -> IssueRef:
    d = raw.get("diagnosis")
    diag = (
        DiagnosisResult(
            run_id=str(d.get("run_id") or ""),
            hypothesis=str(d.get("hypothesis") or ""),
            next_step=str(d.get("next_step") or ""),
            cached=bool(d.get("cached", False)),
        )
        if isinstance(d, dict)
        else None
    )
    return IssueRef(
        number=int(raw["number"]),
        title=str(raw.get("title") or ""),
        url=str(raw.get("url") or ""),
        labels=tuple(str(x) for x in (raw.get("labels") or [])),
        updated_at=str(raw.get("updated_at") or ""),
        diagnosis=diag,
    )


def write_board_state_json(board_state: BoardState, out_path: Path) -> Path:
    """Atomically persist the structured BoardState JSON snapshot beside board.html."""
    payload = {
        "generated_at": board_state.generated_at,
        "repo": board_state.repo,
        "draft_count": board_state.draft_count,
        "runners": [
            {
                "host": r.host,
                "state": r.state,
                "feature": r.feature,
                "issue_ref": r.issue_ref,
                "stage": r.stage,
                "elapsed_minutes": r.elapsed_minutes,
                "detail": r.detail,
            }
            for r in board_state.runners
        ],
        "watchdog_errors": [
            {
                "key": e.key,
                "severity": e.severity,
                "title": e.title,
                "detail": e.detail,
                "action": e.action,
                "run_id": e.run_id,
                "known_failure": e.known_failure,
            }
            for e in board_state.watchdog_errors
        ],
        "security_issues": [_serialize_issue(i) for i in board_state.security_issues],
        "returned_to_human": [_serialize_issue(i) for i in board_state.returned_to_human],
        "tier1_batch_ready": [
            {
                "number": p.number,
                "title": p.title,
                "url": p.url,
                "tier": p.tier,
                "reasons": list(p.reasons),
                "anti_gaming_flags": list(p.anti_gaming_flags),
                "is_draft": p.is_draft,
            }
            for p in board_state.tier1_batch_ready
        ],
        "tier2_human_eye": [
            {
                "number": p.number,
                "title": p.title,
                "url": p.url,
                "tier": p.tier,
                "reasons": list(p.reasons),
                "anti_gaming_flags": list(p.anti_gaming_flags),
                "is_draft": p.is_draft,
            }
            for p in board_state.tier2_human_eye
        ],
        "auto_merged_today": [
            {
                "number": r.number,
                "title": r.title,
                "url": r.url,
                "merged_at": r.merged_at,
            }
            for r in board_state.auto_merged_today
        ],
        "triage_priority": [_serialize_issue(i) for i in board_state.triage_priority],
        "triage_explore": [_serialize_issue(i) for i in board_state.triage_explore],
        "diagnoses": [
            {
                "run_id": d.run_id,
                "hypothesis": d.hypothesis,
                "next_step": d.next_step,
                "cached": d.cached,
            }
            for d in board_state.diagnoses
        ],
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp_path, out_path)
    return out_path


def read_board_state_json(snapshot_path: Path) -> BoardState | None:
    """Load the latest structured BoardState JSON snapshot if present and valid."""
    if not snapshot_path.is_file():
        return None
    try:
        raw = json.loads(snapshot_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        return BoardState(
            generated_at=str(raw.get("generated_at") or ""),
            repo=str(raw.get("repo") or ""),
            draft_count=int(raw.get("draft_count") or 0),
            runners=tuple(
                RunnerStatus(
                    host=str(r.get("host") or ""),
                    state=str(r.get("state") or "idle"),
                    feature=str(r.get("feature") or ""),
                    issue_ref=str(r.get("issue_ref") or ""),
                    stage=str(r.get("stage") or ""),
                    elapsed_minutes=r.get("elapsed_minutes"),
                    detail=str(r.get("detail") or ""),
                )
                for r in (raw.get("runners") or [])
                if isinstance(r, dict)
            ),
            watchdog_errors=tuple(
                HealthAlert(
                    key=str(e.get("key") or ""),
                    severity=str(e.get("severity") or "warn"),
                    title=str(e.get("title") or ""),
                    detail=str(e.get("detail") or ""),
                    action=str(e.get("action") or ""),
                    run_id=str(e.get("run_id") or ""),
                    known_failure=bool(e.get("known_failure", True)),
                )
                for e in (raw.get("watchdog_errors") or [])
                if isinstance(e, dict)
            ),
            security_issues=tuple(
                _deserialize_issue(i) for i in (raw.get("security_issues") or []) if isinstance(i, dict)
            ),
            returned_to_human=tuple(
                _deserialize_issue(i) for i in (raw.get("returned_to_human") or []) if isinstance(i, dict)
            ),
            tier1_batch_ready=tuple(
                ClassifiedPr(
                    number=int(p["number"]),
                    title=str(p.get("title") or ""),
                    url=str(p.get("url") or ""),
                    tier=str(p.get("tier") or ""),
                    reasons=tuple(str(x) for x in (p.get("reasons") or [])),
                    anti_gaming_flags=tuple(str(x) for x in (p.get("anti_gaming_flags") or [])),
                    is_draft=bool(p.get("is_draft", False)),
                )
                for p in (raw.get("tier1_batch_ready") or [])
                if isinstance(p, dict)
            ),
            tier2_human_eye=tuple(
                ClassifiedPr(
                    number=int(p["number"]),
                    title=str(p.get("title") or ""),
                    url=str(p.get("url") or ""),
                    tier=str(p.get("tier") or ""),
                    reasons=tuple(str(x) for x in (p.get("reasons") or [])),
                    anti_gaming_flags=tuple(str(x) for x in (p.get("anti_gaming_flags") or [])),
                    is_draft=bool(p.get("is_draft", False)),
                )
                for p in (raw.get("tier2_human_eye") or [])
                if isinstance(p, dict)
            ),
            auto_merged_today=tuple(
                AutoMergedReceipt(
                    number=int(r["number"]),
                    title=str(r.get("title") or ""),
                    url=str(r.get("url") or ""),
                    merged_at=str(r.get("merged_at") or ""),
                )
                for r in (raw.get("auto_merged_today") or [])
                if isinstance(r, dict)
            ),
            triage_priority=tuple(
                _deserialize_issue(i) for i in (raw.get("triage_priority") or []) if isinstance(i, dict)
            ),
            triage_explore=tuple(
                _deserialize_issue(i) for i in (raw.get("triage_explore") or []) if isinstance(i, dict)
            ),
            diagnoses=tuple(
                DiagnosisResult(
                    run_id=str(d.get("run_id") or ""),
                    hypothesis=str(d.get("hypothesis") or ""),
                    next_step=str(d.get("next_step") or ""),
                    cached=bool(d.get("cached", False)),
                )
                for d in (raw.get("diagnoses") or [])
                if isinstance(d, dict)
            ),
        )
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


SlackSender = Callable[[str], bool]


def default_slack_sender(text: str) -> bool:
    token = os.environ.get("SLACK_BOT_TOKEN", "")
    channel = os.environ.get("SLACK_CHANNEL_ID") or os.environ.get("SLACK_STEN_USER_ID", "")
    if not token or not channel:
        return False
    payload = json.dumps({"channel": channel, "text": text, "unfurl_links": False}).encode("utf-8")
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok"))
    except urllib.error.URLError:
        return False


class BoardNotifierBinding:
    """Concrete `surface_for_human` binding rendering the HTML Board and sending 1-line Slack nudges."""

    def __init__(
        self,
        *,
        board_path: Path,
        state_path: Path,
        board_url: str = "",
        tz_name: str = "Europe/Oslo",
        cooldown_hours: float = 6.0,
        menu_enabled: bool = True,
        menu_hour: int = 11,
        slack_sender: SlackSender = default_slack_sender,
    ) -> None:
        self.board_path = board_path
        self.state_path = state_path
        self.board_url = board_url
        self.tz_name = tz_name
        self.cooldown_hours = cooldown_hours
        self.menu_enabled = menu_enabled
        self.menu_hour = menu_hour
        self._send_slack = slack_sender

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.is_file():
            try:
                return json.loads(self.state_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        return {"notified": {}}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def surface_for_human(
        self,
        board_state: BoardState,
        alerts: Sequence[HealthAlert],
        now_utc: dt.datetime,
    ) -> dict[str, Any]:
        """Atomically update the HTML Board and emit at most a 1-line Slack nudge when warranted."""
        state = self._load_state()
        now_ts = now_utc.timestamp()

        # Merge persisted same-day Auto-Merged Today receipts with any newly merged PRs
        today_local = now_utc.astimezone(ZoneInfo(self.tz_name)).date().isoformat()
        persisted_by_date: dict[str, list[dict[str, Any]]] = dict(state.get("auto_merged_by_date") or {})
        existing_entries = persisted_by_date.get(today_local) or []
        by_num: dict[int, AutoMergedReceipt] = {}
        for item in existing_entries:
            num = int(item["number"])
            by_num[num] = AutoMergedReceipt(
                number=num,
                title=str(item.get("title") or ""),
                url=str(item.get("url") or ""),
                merged_at=str(item.get("merged_at") or ""),
            )
        for receipt in board_state.auto_merged_today:
            by_num[receipt.number] = receipt

        combined_receipts = tuple(by_num.values())
        effective_board_state = replace(board_state, auto_merged_today=combined_receipts)

        written_path = write_board_html(effective_board_state, self.board_path, tz_name=self.tz_name)
        write_board_state_json(effective_board_state, self.board_path.with_suffix(".json"))

        new_alerts, next_state = filter_new_alerts(
            alerts,
            state,
            now_ts,
            cooldown_hours=self.cooldown_hours,
        )
        # Keep only today's date-keyed receipts in state (calm daily receipt)
        next_state["auto_merged_by_date"] = {
            today_local: [
                {
                    "number": r.number,
                    "title": r.title,
                    "url": r.url,
                    "merged_at": r.merged_at,
                }
                for r in combined_receipts
            ]
        }

        sent_messages: list[str] = []

        if new_alerts:
            msg = format_slack_nudge(
                effective_board_state,
                new_alerts,
                board_url=self.board_url,
                kind="interrupt",
            )
            if self._send_slack(msg):
                sent_messages.append(msg)

        menu_due, today_iso = should_send_daily_nudge(
            next_state,
            now_utc,
            enabled=self.menu_enabled,
            menu_hour=self.menu_hour,
            tz_name=self.tz_name,
        )
        if menu_due:
            msg = format_slack_nudge(
                effective_board_state,
                (),
                board_url=self.board_url,
                kind="daily",
            )
            if self._send_slack(msg):
                sent_messages.append(msg)
                next_state["last_menu_date"] = today_iso

        self._save_state(next_state)
        return {
            "board_path": str(written_path),
            "new_alert_count": len(new_alerts),
            "auto_merged_today_count": len(combined_receipts),
            "slack_messages_sent": sent_messages,
        }
