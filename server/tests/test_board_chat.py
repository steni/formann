"""Tests for Board Threads: ChatPolicy, BoardChatBinding, HTTP/SSE endpoints, and Board drawer (#60)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Iterator
from unittest import mock

from server import cli as outer_cli
from server.bindings.board_chat import BoardChatBinding
from server.bindings.board_notifier import (
    read_board_state_json,
    render_board_html,
    write_board_state_json,
)
from server.bindings.mcp_skills import (
    McpSkillsBinding,
    create_http_server,
    dispatch_http_request,
)
from server.core.chat_policy import (
    ChatPolicy,
    DISALLOWED_CHAT_TOOLS,
    InvalidThreadKeyError,
    ThreadBusyError,
    build_thread_context,
    validate_thread_key,
)
from server.core.verbs import (
    BoardState,
    ChatBinding,
    ClassifiedPr,
    DiagnosisResult,
    HealthAlert,
    IssueRef,
    RunnerStatus,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
FRAMEWORK_ROOT = REPO_ROOT / "framework"


class TestChatPolicy(unittest.TestCase):
    def test_valid_thread_keys_accepted(self) -> None:
        for key in ("general", "issue:1", "issue:42", "pr:1383", "runner:smia", "runner:omumu.local", "runner:box_1-a"):
            with self.subTest(key=key):
                self.assertEqual(validate_thread_key(key), key)
                self.assertEqual(ChatPolicy.validate_thread_key(key), key)

    def test_invalid_and_path_traversal_keys_rejected(self) -> None:
        bad_keys = (
            "",
            " ",
            "../etc/passwd",
            "general/../secret",
            "issue:0",
            "issue:-1",
            "issue:abc",
            "pr:0",
            "pr:12/extra",
            "runner:..",
            "runner:.hidden",
            "runner:a..b",
            "runner:smia/../../etc",
            "unknown:123",
        )
        for bad in bad_keys:
            with self.subTest(key=bad):
                with self.assertRaises(InvalidThreadKeyError):
                    validate_thread_key(bad)

    def test_disallowed_tools_and_general_context(self) -> None:
        self.assertEqual(DISALLOWED_CHAT_TOOLS, ("Edit", "Write", "NotebookEdit"))
        self.assertEqual(ChatPolicy.disallowed_tools_flag(), "Edit,Write,NotebookEdit")

        state = BoardState(generated_at="2026-12-01T12:00:00+00:00", repo="steni/formann")
        ctx = build_thread_context("general", state)
        self.assertEqual(ctx.key, "general")
        self.assertEqual(ctx.title, "Ask Formann")
        self.assertEqual(ctx.disallowed_tools, ("Edit", "Write", "NotebookEdit"))
        self.assertIn("steni/formann", ctx.system_context)
        self.assertIn("NEVER edit, commit, or push code directly", ctx.system_context)
        self.assertGreaterEqual(len(ctx.chips), 1)

    def test_card_specific_context_and_tailored_chips(self) -> None:
        state = BoardState(
            generated_at="2026-12-01T12:00:00+00:00",
            repo="omumuas/omumu",
            runners=(
                RunnerStatus(
                    host="smia",
                    state="working",
                    feature="board-chat",
                    issue_ref="#61",
                    stage="implement",
                    elapsed_minutes=14,
                ),
            ),
            returned_to_human=(
                IssueRef(
                    number=77,
                    title="Ambiguous billing rule",
                    url="https://github.com/omumuas/omumu/issues/77",
                    labels=("formann:status:returned-to-human",),
                    diagnosis=DiagnosisResult(
                        run_id="run-42",
                        hypothesis="Missing Stripe webhook secret in fixture.",
                        next_step="Clarify test fixture config.",
                    ),
                ),
            ),
            security_issues=(
                IssueRef(
                    number=88,
                    title="Auth token rotation",
                    url="https://github.com/omumuas/omumu/issues/88",
                    labels=("security",),
                ),
            ),
            tier1_batch_ready=(
                ClassifiedPr(
                    number=1383,
                    title="Refactor helpers",
                    url="https://github.com/omumuas/omumu/pull/1383",
                    tier="TIER1_BATCH_MERGE",
                ),
            ),
            tier2_human_eye=(
                ClassifiedPr(
                    number=1400,
                    title="Stripe checkout flow",
                    url="https://github.com/omumuas/omumu/pull/1400",
                    tier="TIER2_HUMAN_EYE",
                    reasons=("money/billing (Stripe.java)",),
                ),
            ),
            triage_priority=(
                IssueRef(
                    number=201,
                    title="Checkout 500 error",
                    url="https://github.com/omumuas/omumu/issues/201",
                    labels=("formann:status:needs-triage", "bug"),
                ),
            ),
        )

        # needs-triage issue
        triage_ctx = ChatPolicy.build_thread_context("issue:201", state)
        self.assertIn("Checkout 500 error", triage_ctx.system_context)
        self.assertIn("https://github.com/omumuas/omumu/issues/201", triage_ctx.system_context)
        self.assertIn("formann:status:needs-triage", triage_ctx.system_context)
        triage_labels = [c.label for c in triage_ctx.chips]
        self.assertIn("Run /triage", triage_labels)
        self.assertIn("Grill this idea", triage_labels)
        self.assertEqual(triage_ctx.disallowed_tools, DISALLOWED_CHAT_TOOLS)

        # Returned to Human issue (includes 1-shot diagnosis)
        ret_ctx = ChatPolicy.build_thread_context("issue:77", state)
        self.assertIn("Ambiguous billing rule", ret_ctx.system_context)
        self.assertIn("Missing Stripe webhook secret in fixture.", ret_ctx.system_context)
        ret_labels = [c.label for c in ret_ctx.chips]
        self.assertIn("Why did the runner stop?", ret_labels)
        self.assertIn("Send back to runner", ret_labels)

        # Security HITL issue
        sec_ctx = ChatPolicy.build_thread_context("issue:88", state)
        self.assertIn("Auth token rotation", sec_ctx.system_context)
        self.assertIn("Why did the runner stop?", [c.label for c in sec_ctx.chips])

        # Tier 2 PR
        pr_ctx = ChatPolicy.build_thread_context("pr:1400", state)
        self.assertIn("Stripe checkout flow", pr_ctx.system_context)
        self.assertIn("TIER2_HUMAN_EYE", pr_ctx.system_context)
        self.assertIn("money/billing (Stripe.java)", pr_ctx.system_context)
        pr_labels = [c.label for c in pr_ctx.chips]
        self.assertIn("Explain the risk", pr_labels)
        self.assertIn("Inspect Proof Card", pr_labels)
        self.assertIn("Squash-merge this PR", pr_labels)

        # Active Runner
        runner_ctx = ChatPolicy.build_thread_context("runner:smia", state)
        self.assertIn("working", runner_ctx.system_context)
        self.assertIn("board-chat", runner_ctx.system_context)
        self.assertIn("#61", runner_ctx.system_context)
        self.assertIn("implement", runner_ctx.system_context)
        self.assertIn("14m", runner_ctx.system_context)
        runner_labels = [c.label for c in runner_ctx.chips]
        self.assertIn("What is it doing right now?", runner_labels)
        self.assertIn("Tail recent runner log", runner_labels)


class TestBoardChatBinding(unittest.TestCase):
    def test_persists_general_history_and_session_id_and_enforces_disallowed_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            threads_dir = tmp_path / "threads"
            workdir = tmp_path / "readonly-repo"
            workdir.mkdir()

            invocations: list[tuple[list[str], Path | None]] = []

            def fake_cli_runner(cmd: list[str], cwd: Path | None) -> Iterator[str]:
                invocations.append((list(cmd), cwd))
                turn_no = len(invocations)
                yield json.dumps({"type": "system", "subtype": "init", "session_id": f"sess-{turn_no}"}) + "\n"
                yield json.dumps(
                    {
                        "type": "content_block_delta",
                        "delta": {"type": "text_delta", "text": f"Hello turn {turn_no}"},
                    }
                ) + "\n"
                yield json.dumps({"type": "result", "session_id": f"sess-{turn_no}", "result": f"Hello turn {turn_no}"}) + "\n"

            binding = BoardChatBinding(
                threads_dir=threads_dir,
                workdir=workdir,
                cli_runner=fake_cli_runner,
            )
            self.assertIsInstance(binding, ChatBinding)

            # Idle read spends zero LLM tokens
            initial = binding.get_thread("general")
            self.assertEqual(initial.messages, ())
            self.assertEqual(initial.session_id, "")
            self.assertEqual(len(invocations), 0)

            # First turn
            events1 = list(binding.send_message("general", "What is on the board?"))
            self.assertEqual([e.event for e in events1], ["delta", "done"])
            self.assertEqual(events1[0].data["text"], "Hello turn 1")
            self.assertEqual(events1[1].data["session_id"], "sess-1")

            cmd1, cwd1 = invocations[0]
            self.assertEqual(cwd1, workdir.resolve())
            self.assertIn("--disallowed-tools", cmd1)
            idx = cmd1.index("--disallowed-tools")
            self.assertEqual(cmd1[idx + 1], "Edit,Write,NotebookEdit")
            self.assertIn("--allowed-tools", cmd1)
            allowed_tools = cmd1[cmd1.index("--allowed-tools") + 1].split(",")
            self.assertIn("Bash(gh issue *)", allowed_tools)
            self.assertNotIn("Bash(gh *)", allowed_tools)
            self.assertNotIn("--resume", cmd1)

            # Simulate restart with a fresh binding instance pointing at same threads_dir
            restarted = BoardChatBinding(
                threads_dir=threads_dir,
                workdir=workdir,
                cli_runner=fake_cli_runner,
            )
            persisted = restarted.get_thread("general")
            self.assertEqual(persisted.session_id, "sess-1")
            self.assertEqual(len(persisted.messages), 2)
            self.assertEqual(persisted.messages[0].role, "user")
            self.assertEqual(persisted.messages[1].text, "Hello turn 1")

            # Second turn resumes prior session_id and still enforces disallowed tools
            events2 = list(restarted.send_message("general", "Follow up"))
            self.assertEqual(events2[-1].event, "done")
            cmd2, _ = invocations[1]
            self.assertIn("--resume", cmd2)
            self.assertEqual(cmd2[cmd2.index("--resume") + 1], "sess-1")
            self.assertEqual(cmd2[cmd2.index("--disallowed-tools") + 1], "Edit,Write,NotebookEdit")

    def test_per_card_thread_isolation_and_context_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            threads_dir = Path(tmp) / "threads"
            state = BoardState(
                generated_at="2026-12-01T12:00:00+00:00",
                repo="omumuas/omumu",
                triage_priority=(
                    IssueRef(
                        number=201,
                        title="Checkout 500 error",
                        url="https://github.com/omumuas/omumu/issues/201",
                    ),
                ),
                tier2_human_eye=(
                    ClassifiedPr(
                        number=1400,
                        title="Stripe checkout flow",
                        url="https://github.com/omumuas/omumu/pull/1400",
                        tier="TIER2_HUMAN_EYE",
                        reasons=("money/billing (Stripe.java)",),
                    ),
                ),
            )
            seen_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], _cwd: Path | None) -> Iterator[str]:
                seen_cmds.append(list(cmd))
                idx = len(seen_cmds)
                yield json.dumps({"type": "delta", "text": f"Reply {idx}", "session_id": f"sid-{idx}"}) + "\n"

            binding = BoardChatBinding(
                threads_dir=threads_dir,
                cli_runner=fake_runner,
                board_state_provider=lambda: state,
            )

            # Send chip prompt to issue:201
            issue_thread = binding.get_thread("issue:201")
            triage_chip = next(c for c in issue_thread.chips if c.label == "Run /triage")
            list(binding.send_message("issue:201", triage_chip.prompt))

            # Send chip prompt to pr:1400
            pr_thread = binding.get_thread("pr:1400")
            risk_chip = next(c for c in pr_thread.chips if c.label == "Explain the risk")
            list(binding.send_message("pr:1400", risk_chip.prompt))

            # Independent persisted history and session_id per card key
            after_issue = binding.get_thread("issue:201")
            after_pr = binding.get_thread("pr:1400")
            self.assertEqual(after_issue.session_id, "sid-1")
            self.assertEqual(after_pr.session_id, "sid-2")
            self.assertEqual(len(after_issue.messages), 2)
            self.assertEqual(after_issue.messages[0].text, "/triage #201")
            self.assertEqual(len(after_pr.messages), 2)
            self.assertIn("PR #1400", after_pr.messages[0].text)

            # System prompt injected card-specific context into each CLI invocation
            self.assertIn("Checkout 500 error", seen_cmds[0][seen_cmds[0].index("--append-system-prompt") + 1])
            self.assertIn("money/billing (Stripe.java)", seen_cmds[1][seen_cmds[1].index("--append-system-prompt") + 1])

    def test_busy_lock_409_release_on_error_and_reset_and_refresh_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            board_path = tmp_path / "board.html"
            board_path.write_text("<html></html>", encoding="utf-8")
            skills = McpSkillsBinding(FRAMEWORK_ROOT)

            refreshed_keys: list[str] = []
            fail_next = {"value": False}
            seen_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], _cwd: Path | None) -> Iterator[str]:
                seen_cmds.append(list(cmd))
                if fail_next["value"]:
                    raise RuntimeError("simulated CLI crash")
                yield json.dumps({"type": "delta", "text": "Part 1 ", "session_id": "sess-lock"}) + "\n"
                yield json.dumps({"type": "delta", "text": "Part 2", "session_id": "sess-lock"}) + "\n"

            binding = BoardChatBinding(
                threads_dir=tmp_path / "threads",
                cli_runner=fake_runner,
                on_turn_complete=lambda key: refreshed_keys.append(key),
            )

            # Start turn 1 and pause mid-stream
            stream1 = binding.send_message("issue:42", "First message")
            first_ev = next(stream1)
            self.assertEqual(first_ev.event, "delta")
            self.assertTrue(binding.get_thread("issue:42").busy)

            # Concurrent send_message on same thread raises ThreadBusyError & HTTP 409
            with self.assertRaises(ThreadBusyError):
                binding.send_message("issue:42", "Overlapping message")

            status_msg, _, body_msg = dispatch_http_request(
                method="POST",
                path="/api/threads/issue:42/messages",
                body=json.dumps({"text": "Overlapping HTTP"}).encode("utf-8"),
                board_path=board_path,
                skills_binding=skills,
                chat_binding=binding,
            )
            self.assertEqual(status_msg, 409)
            self.assertEqual(json.loads(body_msg.decode("utf-8")), {"error": "Thread is currently busy"})

            # Concurrent reset on busy thread also returns 409
            status_rst, _, body_rst = dispatch_http_request(
                method="POST",
                path="/api/threads/issue:42/reset",
                body=b"",
                board_path=board_path,
                skills_binding=skills,
                chat_binding=binding,
            )
            self.assertEqual(status_rst, 409)
            self.assertEqual(json.loads(body_rst.decode("utf-8")), {"error": "Thread is currently busy"})

            # A different thread key is NOT blocked
            other_events = list(binding.send_message("general", "Unblocked thread"))
            self.assertEqual(other_events[-1].event, "done")

            # Finish turn 1 -> lock released, history persisted, refresh hook invoked, done carries refresh_board
            rest = list(stream1)
            self.assertEqual(rest[-1].event, "done")
            self.assertTrue(rest[-1].data.get("refresh_board"))
            self.assertFalse(binding.get_thread("issue:42").busy)
            self.assertEqual(refreshed_keys, ["general", "issue:42"])
            self.assertEqual(binding.get_thread("issue:42").session_id, "sess-lock")

            # Lock is released on CLI error too
            fail_next["value"] = True
            err_events = list(binding.send_message("issue:42", "Trigger failure"))
            self.assertEqual(err_events[-1].event, "error")
            self.assertFalse(binding.get_thread("issue:42").busy)
            fail_next["value"] = False

            # Lock is released on early generator close (client disconnect)
            abandoned = binding.send_message("issue:42", "Client drops")
            self.assertTrue(binding.get_thread("issue:42").busy)
            next(abandoned)
            abandoned.close()
            self.assertFalse(binding.get_thread("issue:42").busy)

            # POST /api/threads/issue:42/reset clears history and session_id
            status_ok, _, body_ok = dispatch_http_request(
                method="POST",
                path="/api/threads/issue:42/reset",
                body=b"",
                board_path=board_path,
                skills_binding=skills,
                chat_binding=binding,
            )
            self.assertEqual(status_ok, 200)
            reset_payload = json.loads(body_ok.decode("utf-8"))
            self.assertEqual(reset_payload["messages"], [])
            self.assertEqual(reset_payload["session_id"], "")

            # Next turn after reset starts fresh without --resume
            list(binding.send_message("issue:42", "Fresh turn"))
            self.assertNotIn("--resume", seen_cmds[-1])

    def test_refresh_hook_failure_degrades_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def failing_hook(_key: str) -> None:
                raise RuntimeError("refresh exploded")

            def fake_runner(_cmd: list[str], _cwd: Path | None) -> Iterator[str]:
                yield json.dumps({"type": "delta", "text": "Still works", "session_id": "s-ok"}) + "\n"

            binding = BoardChatBinding(
                threads_dir=Path(tmp) / "threads",
                cli_runner=fake_runner,
                on_turn_complete=failing_hook,
            )
            events = list(binding.send_message("general", "Hi"))
            self.assertEqual(events[-1].event, "done")
            self.assertEqual(binding.get_thread("general").messages[-1].text, "Still works")


class TestBoardChatHttpAndDrawer(unittest.TestCase):
    def test_http_endpoints_sse_streaming_and_400_on_invalid_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            board_path = tmp_path / "board.html"
            board_path.write_text(
                render_board_html(BoardState(generated_at="2026-12-01T12:00:00+00:00", repo="steni/formann")),
                encoding="utf-8",
            )
            skills = McpSkillsBinding(FRAMEWORK_ROOT)

            def fake_runner(cmd: list[str], cwd: Path | None) -> Iterator[str]:
                yield json.dumps({"type": "delta", "text": "Streamed ", "session_id": "sess-live"}) + "\n"
                yield json.dumps({"type": "delta", "text": "reply!", "session_id": "sess-live"}) + "\n"

            chat = BoardChatBinding(threads_dir=tmp_path / "threads", cli_runner=fake_runner)

            # Pure router check: 400 on invalid thread keys
            for bad_path in ("/api/threads/..%2Fetc%2Fpasswd", "/api/threads/issue:0", "/api/threads/bad:key"):
                status, _, body = dispatch_http_request(
                    method="GET",
                    path=bad_path,
                    body=b"",
                    board_path=board_path,
                    skills_binding=skills,
                    chat_binding=chat,
                )
                self.assertEqual(status, 400, msg=f"Expected 400 for {bad_path}, got {status} {body!r}")

            # Refuses 0.0.0.0 before binding
            with self.assertRaises(ValueError):
                create_http_server(
                    host="0.0.0.0",
                    port=0,
                    board_path=board_path,
                    skills_binding=skills,
                    chat_binding=chat,
                )

            # GET /api/threads/general -> 200 JSON with empty history and starter chips
            status, ctype, raw_body = dispatch_http_request(
                method="GET",
                path="/api/threads/general",
                body=b"",
                board_path=board_path,
                skills_binding=skills,
                chat_binding=chat,
            )
            self.assertEqual(status, 200)
            self.assertIn("application/json", ctype)
            payload = json.loads(raw_body.decode("utf-8"))
            self.assertEqual(payload["key"], "general")
            self.assertEqual(payload["messages"], [])
            self.assertGreaterEqual(len(payload["chips"]), 1)

            # POST /api/threads/general/messages -> 200 text/event-stream SSE
            status, ctype, raw_sse_bytes = dispatch_http_request(
                method="POST",
                path="/api/threads/general/messages",
                body=json.dumps({"text": "Hello Formann"}).encode("utf-8"),
                board_path=board_path,
                skills_binding=skills,
                chat_binding=chat,
            )
            self.assertEqual(status, 200)
            self.assertIn("text/event-stream", ctype)
            raw_sse = raw_sse_bytes.decode("utf-8")
            self.assertIn("event: delta", raw_sse)
            self.assertIn("Streamed ", raw_sse)
            self.assertIn("reply!", raw_sse)
            self.assertIn("event: done", raw_sse)

            # GET /api/threads/general now reflects persisted history
            status, _, raw_body2 = dispatch_http_request(
                method="GET",
                path="/api/threads/general",
                body=b"",
                board_path=board_path,
                skills_binding=skills,
                chat_binding=chat,
            )
            self.assertEqual(status, 200)
            payload2 = json.loads(raw_body2.decode("utf-8"))
            self.assertEqual(len(payload2["messages"]), 2)
            self.assertEqual(payload2["messages"][1]["text"], "Streamed reply!")

            # GET /api/board/events -> SSE stream for live in-place Board updates
            status_ev, ctype_ev, body_ev = dispatch_http_request(
                method="GET",
                path="/api/board/events",
                body=b"",
                board_path=board_path,
                skills_binding=skills,
                chat_binding=chat,
            )
            self.assertEqual(status_ev, 200)
            self.assertIn("text/event-stream", ctype_ev)
            self.assertIn("event: connected", body_ev.decode("utf-8"))

            # POST /api/board/refresh -> invokes on-demand Board refresh hook
            refreshed = []
            status_ref, _, body_ref = dispatch_http_request(
                method="POST",
                path="/api/board/refresh",
                body=b"",
                board_path=board_path,
                skills_binding=skills,
                chat_binding=chat,
                board_refresh_fn=lambda: refreshed.append(True),
            )
            self.assertEqual(status_ref, 200)
            self.assertEqual(json.loads(body_ref.decode("utf-8")), {"ok": True})
            self.assertEqual(refreshed, [True])

            # POST /api/runners/<host>/pause and /resume
            ctl_calls: list[tuple[str, str]] = []

            def fake_ctl(host: str, action: str) -> str:
                ctl_calls.append((host, action))
                return '<section class="card" id="active-runners-card"></section>'

            st_p, _, b_p = dispatch_http_request(
                method="POST",
                path="/api/runners/omumu.local/pause",
                body=b"",
                board_path=board_path,
                skills_binding=skills,
                chat_binding=chat,
                runner_control_fn=fake_ctl,
            )
            self.assertEqual(st_p, 200)
            self.assertEqual(ctl_calls, [("omumu.local", "pause")])
            self.assertIn("active-runners-card", json.loads(b_p.decode("utf-8"))["html"])

            # POST to invalid key -> HTTP 400
            status, _, _ = dispatch_http_request(
                method="POST",
                path="/api/threads/..%2Fevil/messages",
                body=json.dumps({"text": "hi"}).encode("utf-8"),
                board_path=board_path,
                skills_binding=skills,
                chat_binding=chat,
            )
            self.assertEqual(status, 400)

    def test_board_html_renders_ask_formann_drawer_fullscreen_toggle_and_xss_safe(self) -> None:
        html_out = render_board_html(
            BoardState(generated_at="2026-12-01T12:00:00+00:00", repo='steni/<script>alert(1)</script>')
        )
        self.assertIn("Ask Formann", html_out)
        self.assertIn('id="board-thread-drawer"', html_out)
        self.assertIn('id="drawer-fullscreen-btn"', html_out)
        self.assertIn('id="drawer-reset-btn"', html_out)
        self.assertIn("resetBoardThread", html_out)
        self.assertIn("refreshBoardCards", html_out)
        self.assertIn("toggleDrawerFullscreen", html_out)
        self.assertIn("/api/threads/", html_out)
        self.assertIn("textContent", html_out)
        self.assertNotIn("<script>alert(1)</script>", html_out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)

    def test_board_html_renders_card_chat_triggers_with_canonical_keys_and_xss_escaping(self) -> None:
        state = BoardState(
            generated_at="2026-12-01T12:00:00+00:00",
            repo="omumuas/omumu",
            runners=(RunnerStatus(host="smia", state="working", feature="board-chat"),),
            watchdog_errors=(
                HealthAlert(
                    key="host:runner-down:smia",
                    severity="error",
                    title="Runner down",
                    detail="stopped",
                    action="restart",
                ),
            ),
            returned_to_human=(
                IssueRef(
                    number=77,
                    title='Need "decision" <script>xss()</script>',
                    url="https://github.com/omumuas/omumu/issues/77",
                ),
            ),
            security_issues=(
                IssueRef(
                    number=88,
                    title="Security review",
                    url="https://github.com/omumuas/omumu/issues/88",
                ),
            ),
            tier1_batch_ready=(
                ClassifiedPr(
                    number=1383,
                    title="Clean PR",
                    url="https://github.com/omumuas/omumu/pull/1383",
                    tier="TIER1_BATCH_MERGE",
                ),
            ),
            tier2_human_eye=(
                ClassifiedPr(
                    number=1400,
                    title="Billing PR",
                    url="https://github.com/omumuas/omumu/pull/1400",
                    tier="TIER2_HUMAN_EYE",
                    reasons=("money/billing",),
                ),
            ),
            triage_priority=(
                IssueRef(
                    number=201,
                    title="Triage item",
                    url="https://github.com/omumuas/omumu/issues/201",
                ),
            ),
            triage_explore=(
                IssueRef(
                    number=202,
                    title="Explore item",
                    url="https://github.com/omumuas/omumu/issues/202",
                ),
            ),
        )
        html_out = render_board_html(state)
        for expected_key in (
            'data-thread-key="general"',
            'data-thread-key="runner:smia"',
            'data-thread-key="issue:77"',
            'data-thread-key="issue:88"',
            'data-thread-key="pr:1383"',
            'data-thread-key="pr:1400"',
            'data-thread-key="issue:201"',
            'data-thread-key="issue:202"',
        ):
            self.assertIn(expected_key, html_out)
        self.assertNotIn("<script>xss()</script>", html_out)
        self.assertIn("&lt;script&gt;xss()&lt;/script&gt;", html_out)


class TestOuterHostCliAndDeploy(unittest.TestCase):
    def test_cli_serve_wires_board_chat_env_and_refuses_public_bind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            threads_dir = tmp_path / "custom-threads"
            workdir = tmp_path / "clean-repo"
            workdir.mkdir()

            env_patch = {
                "FORMANN_REPO": "steni/formann",
                "FORMANN_BOARD_PATH": str(tmp_path / "board.html"),
                "FORMANN_CHAT_WORKDIR": str(workdir),
                "FORMANN_THREADS_DIR": str(threads_dir),
                "FORMANN_BIND_HOST": "100.107.99.65",
                "FORMANN_BIND_PORT": "9090",
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                parser = outer_cli.build_parser()
                args = parser.parse_args(["serve"])
                safe_host, port, _board_path, _skills, chat = outer_cli.build_serve_components(args)
                self.assertEqual(safe_host, "100.107.99.65")
                self.assertEqual(port, 9090)
                self.assertEqual(chat.threads_dir, threads_dir.resolve())
                self.assertEqual(chat.workdir, workdir.resolve())
                self.assertIsNotNone(chat._on_turn_complete)

                # Snapshot round-trip: board.json is picked up by serve's board_state_provider
                board_snapshot = BoardState(
                    generated_at="2026-12-01T13:29:00+00:00",
                    repo="omumuas/omumu",
                    runners=(RunnerStatus(host="smia", state="working", feature="skills-over-mcp", issue_ref="#2495"),),
                    returned_to_human=(
                        IssueRef(
                            number=2447,
                            title="Peter's result page",
                            url="https://github.com/omumuas/omumu/issues/2447",
                        ),
                    ),
                )
                snap_path = args.board_path.with_suffix(".json")
                write_board_state_json(board_snapshot, snap_path)
                loaded = read_board_state_json(snap_path)
                self.assertIsNotNone(loaded)
                assert loaded is not None
                self.assertEqual(len(loaded.returned_to_human), 1)
                self.assertEqual(loaded.returned_to_human[0].number, 2447)
                general_ctx = ChatPolicy.build_thread_context("general", loaded)
                self.assertIn("#2447 Peter's result page", general_ctx.system_context)
                self.assertIn("skills-over-mcp", general_ctx.system_context)

            # Strictly refuses 0.0.0.0 and public IPs
            for bad_host in ("0.0.0.0", "8.8.8.8", "192.168.1.10"):
                with self.subTest(host=bad_host):
                    with self.assertRaises(ValueError):
                        outer_cli.main(["serve", "--host", bad_host])

    def test_install_systemd_installs_timer_and_http_service_preserving_env(self) -> None:
        installer = REPO_ROOT / "server" / "deploy" / "install-systemd.sh"

        # Case 1: existing outer-host.env is strictly preserved
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_dir = tmp_path / "xdg" / "formann"
            env_dir.mkdir(parents=True)
            env_file = env_dir / "outer-host.env"
            env_file.write_text("FORMANN_BIND_HOST=100.100.100.1\nCUSTOM_FLAG=keep\n", encoding="utf-8")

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
            self.assertEqual(
                env_file.read_text(encoding="utf-8"),
                "FORMANN_BIND_HOST=100.100.100.1\nCUSTOM_FLAG=keep\n",
            )

            systemd_dir = tmp_path / "xdg" / "systemd" / "user"
            self.assertTrue((systemd_dir / "formann-outer-host.service").is_file())
            self.assertTrue((systemd_dir / "formann-outer-host.timer").is_file())
            http_unit = systemd_dir / "formann-outer-host-http.service"
            self.assertTrue(http_unit.is_file())
            unit_text = http_unit.read_text(encoding="utf-8")
            self.assertIn("EnvironmentFile=-%h/.config/formann/outer-host.env", unit_text)
            self.assertIn("EnvironmentFile=-%h/.config/formann-watchdog/munin.env", unit_text)

            http_script = tmp_path / "bin" / "formann-outer-host-http.sh"
            self.assertTrue(http_script.is_file())
            http_script_text = http_script.read_text(encoding="utf-8")
            self.assertIn("python3 -m server.cli serve", http_script_text)
            self.assertIn("$HOME/.local/bin", http_script_text)

        # Case 2: fresh install creates default outer-host.env with threads & bind defaults
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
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
            created_env = (tmp_path / "xdg" / "formann" / "outer-host.env").read_text(encoding="utf-8")
            self.assertIn("FORMANN_THREADS_DIR=", created_env)
            self.assertIn("FORMANN_BIND_HOST=127.0.0.1", created_env)


if __name__ == "__main__":
    unittest.main()
