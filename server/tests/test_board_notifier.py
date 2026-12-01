"""Tests for Board & Notifier Binding, deterministic runner health, XSS escaping & systemd installer (#53)."""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from server.bindings.board_notifier import (
    BoardNotifierBinding,
    RunnerHostSpec,
    collect_paused_runners,
    collect_remote_claim_runners,
    collect_runner_health,
    collect_runner_health_and_status,
    collectRunnerHealth,
    filter_new_alerts,
    format_slack_nudge,
    merge_runner_statuses,
    pause_runner,
    render_active_runners_card_html,
    render_board_html,
    renderBoardHtml,
    resume_runner,
    should_send_daily_nudge,
    validate_runner_host,
    write_board_html,
)
from server.core.verbs import (
    AutoMergedReceipt,
    BoardState,
    ClassifiedPr,
    DiagnosisResult,
    HealthAlert,
    IssueRef,
    RunnerStatus,
)


REPO_ROOT = Path(__file__).resolve().parents[2]


class TestBoardNotifierBinding(unittest.TestCase):
    def test_deterministic_health_checks_detect_down_stalled_abort_and_repeat_failures(self) -> None:
        hosts = [RunnerHostSpec(label="smia", ssh_target="local", state_dir="/tmp/state")]

        fake_output = "\n".join(
            [
                "ALIVE=0",
                "STATE_MISSING=0",
                "ABORT=outer-host/49",
                "INFLIGHT_FILE=/tmp/state/runs/r1/49/49-implement.stdout.jsonl",
                "INFLIGHT_AGE=2100",
                "FAILROW=r1|#49|gate-failed",
                "FAILROW=r2|#49|gate-failed",
            ]
        )

        alerts = collectRunnerHealth(hosts, stall_minutes=25, probe_runner=lambda *_: (0, fake_output, ""))
        keys = {a.key for a in alerts}
        self.assertIn("host:runner-down:smia", keys)
        self.assertIn("host:abort:smia:outer-host/49", keys)
        self.assertIn("host:stalled:smia:49-implement.stdout.jsonl", keys)
        self.assertIn("host:repeat-fail:smia:#49", keys)
        self.assertEqual(len(collect_runner_health(hosts, probe_runner=lambda *_: (0, "ALIVE=1\nSTATE_MISSING=0\n", ""))), 0)

    def test_runner_status_working_idle_down_unreachable_and_board_card(self) -> None:
        hosts = [
            RunnerHostSpec(label="smia", ssh_target="local", state_dir="/tmp/state"),
            RunnerHostSpec(label="omumu.local", ssh_target="steni@100.107.99.65", state_dir="/tmp/state"),
            RunnerHostSpec(label="down-box", ssh_target="local", state_dir="/tmp/state"),
            RunnerHostSpec(label="offline-box", ssh_target="steni@100.99.99.99", state_dir="/tmp/state"),
        ]

        def fake_probe(host: RunnerHostSpec, _stall: int) -> tuple[int, str, str]:
            if host.label == "smia":
                return (
                    0,
                    "\n".join(
                        [
                            "ALIVE=1",
                            "STATE_MISSING=0",
                            "ACTIVE_DISPATCH=1",
                            "ACTIVE_FEATURE=skills-over-mcp",
                            "ACTIVE_ISSUE=#2494",
                            "ACTIVE_STAGE=implement",
                            "ACTIVE_ELAPSED=1080",
                        ]
                    ),
                    "",
                )
            if host.label == "omumu.local":
                return (0, "ALIVE=1\nSTATE_MISSING=0\n", "")
            if host.label == "down-box":
                return (0, "ALIVE=0\nSTATE_MISSING=0\n", "")
            return (124, "", "timeout")

        alerts, runners = collect_runner_health_and_status(hosts, probe_runner=fake_probe)
        by_host = {r.host: r for r in runners}
        self.assertEqual(by_host["smia"].state, "working")
        self.assertEqual(by_host["smia"].feature, "skills-over-mcp")
        self.assertEqual(by_host["smia"].issue_ref, "#2494")
        self.assertEqual(by_host["smia"].stage, "implement")
        self.assertEqual(by_host["smia"].elapsed_minutes, 18)
        self.assertEqual(by_host["omumu.local"].state, "idle")
        self.assertEqual(by_host["down-box"].state, "down")
        self.assertEqual(by_host["offline-box"].state, "unreachable")
        self.assertTrue(any(a.key == "host:runner-down:down-box" for a in alerts))

        html_out = render_board_html(
            BoardState(
                generated_at="2026-12-01T13:25:00+00:00",
                repo="omumuas/omumu",
                runners=tuple(runners),
            )
        )
        self.assertIn("Active Runners", html_out)
        self.assertIn("Working · 18m", html_out)
        self.assertIn("skills-over-mcp", html_out)
        self.assertIn("https://github.com/omumuas/omumu/issues/2494", html_out)
        self.assertIn(">Idle<", html_out)
        self.assertIn(">Down<", html_out)
        self.assertIn(">Unreachable<", html_out)

    def test_host_probe_script_parses_stale_claim_takeover_feature(self) -> None:
        from server.bindings.board_notifier import HOST_PROBE_SCRIPT

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            (state_dir / "service.log").write_text(
                "\n".join(
                    [
                        "[17:37:58] runner: claimed request-log on origin (refs/formann/claims/request-log)",
                        "[15:42:27] runner: took over the stale claim on guided-conversations (GLT-C1K9D7HQT0.local's heartbeat is older than 1800s) on origin (refs/formann/claims/guided-conversations)",
                        "[15:42:46] #2505 implement → starting",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            # Extract feature using the same grep/sed pipeline from HOST_PROBE_SCRIPT
            self.assertIn("took over the stale claim on", HOST_PROBE_SCRIPT)
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'grep -E \'runner: (claimed|took over the stale claim on) \' "$1/service.log" | tail -1 | sed -E \'s/.*refs\\/formann\\/claims\\/([^)]+).*/\\1/; s/.*runner: claimed ([^ ]+) on .*/\\1/\'',
                    "_",
                    str(state_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), "guided-conversations")

    def test_remote_claim_runners_and_merge_includes_non_ssh_hosts(self) -> None:
        import json

        refs_payload = json.dumps(
            [
                {"ref": "refs/formann/claims/skills-over-mcp", "object": {"sha": "sha-smia"}},
                {"ref": "refs/formann/claims/guided-conversations", "object": {"sha": "sha-mac"}},
            ]
        )
        commits = {
            "sha-smia": json.dumps(
                {
                    "message": (
                        "formann claim\n\n"
                        "machine: smia\n"
                        "run: 20261201-1400\n"
                        "formann: abc123\n"
                        "heartbeat: 2026-12-01T15:50:00Z\n"
                    )
                }
            ),
            "sha-mac": json.dumps(
                {
                    "message": (
                        "formann claim\n\n"
                        "machine: GLT-C1K9D7HQT0.local\n"
                        "run: manual-agent\n"
                        "formann: abc123\n"
                        "heartbeat: 2026-12-01T15:55:00Z\n"
                    )
                }
            ),
        }

        def fake_gh(args: list[str]) -> tuple[int, str, str]:
            endpoint = args[-1]
            if endpoint.endswith("matching-refs/formann/claims/"):
                return 0, refs_payload, ""
            sha = endpoint.rsplit("/", 1)[-1]
            return 0, commits[sha], ""

        now = dt.datetime(2026, 12, 1, 16, 0, tzinfo=dt.timezone.utc)
        remote = collect_remote_claim_runners("omumuas/omumu", now_utc=now, gh_runner=fake_gh)
        self.assertEqual(len(remote), 2)
        by_host = {r.host: r for r in remote}
        self.assertEqual(by_host["GLT-C1K9D7HQT0.local"].feature, "guided-conversations")
        self.assertEqual(by_host["GLT-C1K9D7HQT0.local"].stage, "claimed")
        self.assertEqual(by_host["GLT-C1K9D7HQT0.local"].elapsed_minutes, 5)

        probed = [
            RunnerStatus(host="smia", state="working", feature="skills-over-mcp", issue_ref="#2496", stage="implement", elapsed_minutes=7),
            RunnerStatus(host="omumu.local", state="idle", detail="Alive — watching queue"),
        ]
        merged = merge_runner_statuses(probed, remote)
        self.assertEqual([r.host for r in merged], ["smia", "omumu.local", "GLT-C1K9D7HQT0.local"])
        # Probed runner keeps its richer issue_ref/stage instead of being duplicated
        self.assertEqual(merged[0].issue_ref, "#2496")
        self.assertEqual(merged[2].feature, "guided-conversations")

    def test_pause_resume_runners_and_render_controls(self) -> None:
        import json

        for bad in ("", "../evil", ".hidden", "a/b"):
            with self.assertRaises(ValueError):
                validate_runner_host(bad)

        calls: list[list[str]] = []

        def fake_gh(args: list[str]) -> tuple[int, str, str]:
            calls.append(list(args))
            if "commits?per_page=1" in args[-1]:
                return 0, json.dumps([{"sha": "deadbeef"}]), ""
            if "matching-refs/formann/paused/" in args[-1]:
                return 0, json.dumps([{"ref": "refs/formann/paused/omumu.local"}]), ""
            return 0, "{}", ""

        pause_runner("omumuas/omumu", "omumu.local", gh_runner=fake_gh)
        self.assertTrue(any("ref=refs/formann/paused/omumu.local" in " ".join(c) for c in calls))

        paused = collect_paused_runners("omumuas/omumu", gh_runner=fake_gh)
        self.assertEqual(paused, {"omumu.local"})

        probed = [
            RunnerStatus(host="smia", state="idle"),
            RunnerStatus(host="omumu.local", state="idle"),
        ]
        merged = merge_runner_statuses(probed, [], paused_hosts=paused)
        self.assertEqual(merged[0].state, "idle")
        self.assertEqual(merged[1].state, "paused")

        card_html = render_active_runners_card_html(merged, "omumuas/omumu", paused_hosts=paused)
        self.assertIn(">Paused<", card_html)
        self.assertIn('data-runner-host="omumu.local" data-runner-action="resume"', card_html)
        self.assertIn('data-runner-host="smia" data-runner-action="pause"', card_html)
        self.assertIn('data-runner-host="all" data-runner-action="pause"', card_html)

        resume_runner("omumuas/omumu", "omumu.local", gh_runner=fake_gh)
        self.assertTrue(any("repos/omumuas/omumu/git/refs/formann/paused/omumu.local" in " ".join(c) for c in calls))

    def test_render_board_html_contains_all_slots_actions_and_escapes_xss(self) -> None:
        state = BoardState(
            generated_at="2026-12-01T10:15:00+00:00",
            repo="omumuas/omumu",
            watchdog_errors=(
                HealthAlert(
                    key="host:runner-down:smia",
                    severity="error",
                    title="Runner down <b>now</b>",
                    detail="stopped",
                    action="restart",
                ),
            ),
            returned_to_human=(
                IssueRef(
                    number=77,
                    title="Need decision <img src=x onerror=alert(1)>",
                    url="https://github.com/omumuas/omumu/issues/77",
                ),
            ),
            tier1_batch_ready=(
                ClassifiedPr(
                    number=1383,
                    title="Clean <script>alert(1)</script> PR",
                    url="https://github.com/omumuas/omumu/pull/1383",
                    tier="TIER1_BATCH_MERGE",
                ),
            ),
            tier2_human_eye=(
                ClassifiedPr(
                    number=1400,
                    title="Stripe checkout",
                    url="https://github.com/omumuas/omumu/pull/1400",
                    tier="TIER2_HUMAN_EYE",
                    reasons=("money/billing (Stripe.java)",),
                ),
            ),
            auto_merged_today=(
                AutoMergedReceipt(
                    number=1399,
                    title="Auto refactor",
                    url="https://github.com/omumuas/omumu/pull/1399",
                    merged_at="2026-12-01T09:00:00+00:00",
                ),
            ),
            draft_count=2,
            triage_priority=(
                IssueRef(
                    number=201,
                    title="Checkout 500 error",
                    url="https://github.com/omumuas/omumu/issues/201",
                ),
            ),
            triage_explore=(
                IssueRef(
                    number=202,
                    title="Optional cleanup",
                    url="https://github.com/omumuas/omumu/issues/202",
                ),
            ),
            diagnoses=(
                DiagnosisResult(
                    run_id="run-9",
                    hypothesis="OOM kill during Maven build.",
                    next_step="Raise container RAM to 8GB.",
                ),
            ),
        )
        html_out = renderBoardHtml(state)
        self.assertIn("Formann Supervisor Board", html_out)
        self.assertNotIn('http-equiv="refresh"', html_out)
        self.assertIn("/api/board/events", html_out)
        self.assertIn("refreshBoardCards", html_out)
        # All slots present
        self.assertIn("[1] Alerts, Security &amp; Returned to Human", html_out)
        self.assertIn("[2a] Tier 1 — Batch-Merge Ready", html_out)
        self.assertIn("[2b] Tier 2 — Human Eye Required", html_out)
        self.assertIn("[3] Spec / Triage Queue", html_out)
        self.assertIn("fallbackCopy", html_out)
        # 1-click actions
        self.assertIn("gh pr merge 1383 --repo omumuas/omumu --squash", html_out)
        self.assertIn("/triage #201", html_out)
        self.assertIn("/triage #202", html_out)
        self.assertIn("EXPLORE (optional)", html_out)
        # Auto-merged today + diagnosis rendered
        self.assertIn("Auto-merged today (1)", html_out)
        self.assertIn("OOM kill during Maven build.", html_out)
        # Strict XSS escaping
        self.assertNotIn("<script>alert(1)</script>", html_out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)
        self.assertNotIn("<img src=x onerror=alert(1)>", html_out)
        self.assertIn("Draft/WIP PRs hidden from mandatory review: 2", html_out)
        # Omumu default light theme + responsive non-overflow grid
        self.assertIn("#215fa6", html_out)
        self.assertIn("#9c432c", html_out)
        self.assertIn("Raleway", html_out)
        self.assertIn("minmax(0, 1fr)", html_out)

    def test_alert_deduplication_cooldown_and_pruning(self) -> None:
        alert = HealthAlert(
            key="host:runner-down:smia",
            severity="error",
            title="Runner down",
            detail="stopped",
            action="restart",
        )
        # First fire at t=1000
        to_send, state = filter_new_alerts([alert], {}, now_ts=1000.0, cooldown_hours=6.0)
        self.assertEqual(len(to_send), 1)
        # Within 6h cooldown -> suppressed
        to_send2, state2 = filter_new_alerts([alert], state, now_ts=1000.0 + 3600.0, cooldown_hours=6.0)
        self.assertEqual(len(to_send2), 0)
        # After 6h cooldown -> re-alerts
        to_send3, state3 = filter_new_alerts([alert], state2, now_ts=1000.0 + 6 * 3600.0 + 1, cooldown_hours=6.0)
        self.assertEqual(len(to_send3), 1)
        # Resolved -> pruned so immediate recurrence alerts
        _, state_clear = filter_new_alerts([], state3, now_ts=1000.0 + 7 * 3600.0, cooldown_hours=6.0)
        self.assertEqual(state_clear["notified"], {})
        to_send4, _ = filter_new_alerts([alert], state_clear, now_ts=1000.0 + 7 * 3600.0 + 10, cooldown_hours=6.0)
        self.assertEqual(len(to_send4), 1)

    def test_weekday_pre_lunch_schedule_window(self) -> None:
        # Tuesday 10:30 Oslo (09:30 UTC) -> before 11:00 -> not due
        t_before = dt.datetime(2026, 12, 1, 9, 30, tzinfo=dt.timezone.utc)
        due, _ = should_send_daily_nudge({}, t_before, menu_hour=11, tz_name="Europe/Oslo")
        self.assertFalse(due)

        # Tuesday 11:05 Oslo (10:05 UTC) -> due
        t_after = dt.datetime(2026, 12, 1, 10, 5, tzinfo=dt.timezone.utc)
        due, today_iso = should_send_daily_nudge({}, t_after, menu_hour=11, tz_name="Europe/Oslo")
        self.assertTrue(due)
        self.assertEqual(today_iso, "2026-12-01")

        # Already sent today -> not due
        due_again, _ = should_send_daily_nudge(
            {"last_menu_date": "2026-12-01"}, t_after, menu_hour=11, tz_name="Europe/Oslo"
        )
        self.assertFalse(due_again)

        # Saturday 12:00 Oslo -> weekend -> not due
        t_sat = dt.datetime(2026, 12, 5, 11, 0, tzinfo=dt.timezone.utc)
        due_sat, _ = should_send_daily_nudge({}, t_sat, menu_hour=11, tz_name="Europe/Oslo")
        self.assertFalse(due_sat)

    def test_slack_nudges_are_one_line_and_silent_when_healthy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sent: list[str] = []
            binding = BoardNotifierBinding(
                board_path=tmp_path / "board.html",
                state_path=tmp_path / "state.json",
                board_url="http://smia.tailnet:8787/",
                slack_sender=lambda msg: (sent.append(msg) or True),
            )
            state = BoardState(generated_at="2026-12-01T09:00:00+00:00", repo="omumuas/omumu")

            # Healthy run before 11:00 Oslo -> completely silent, Board still written atomically
            res = binding.surface_for_human(
                state,
                [],
                dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc),
            )
            self.assertTrue((tmp_path / "board.html").is_file())
            self.assertEqual(sent, [])
            self.assertEqual(res["slack_messages_sent"], [])

            # Urgent interrupt -> 1-line Slack nudge with Board link
            alert = HealthAlert(
                key="host:runner-down:smia",
                severity="error",
                title="Formann runner down on smia",
                detail="stopped",
                action="restart",
            )
            binding.surface_for_human(
                state,
                [alert],
                dt.datetime(2026, 12, 1, 9, 15, tzinfo=dt.timezone.utc),
            )
            self.assertEqual(len(sent), 1)
            self.assertNotIn("\n", sent[0])
            self.assertIn("http://smia.tailnet:8787/", sent[0])

    def test_systemd_installer_preserves_existing_env_overrides(self) -> None:
        installer = REPO_ROOT / "server" / "deploy" / "install-systemd.sh"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_dir = tmp_path / "xdg" / "formann"
            env_dir.mkdir(parents=True)
            env_file = env_dir / "outer-host.env"
            env_file.write_text("CUSTOM_OVERRIDE=keep-me\n", encoding="utf-8")

            env = dict(os.environ)
            env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
            env["FORMANN_BIN_DIR"] = str(tmp_path / "bin")
            env["FORMANN_SKIP_SYSTEMCTL"] = "1"

            proc = subprocess.run(
                ["bash", str(installer)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(env_file.read_text(encoding="utf-8"), "CUSTOM_OVERRIDE=keep-me\n")
            tick_script = tmp_path / "bin" / "formann-outer-host-tick.sh"
            self.assertTrue(tick_script.is_file())
            self.assertIn("git -C \"$FORMANN_DIR\" pull --ff-only", tick_script.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
