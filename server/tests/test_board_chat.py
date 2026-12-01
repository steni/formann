"""Tests for Board Threads: ChatPolicy, BoardChatBinding, HTTP/SSE endpoints, and Board drawer (#60)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Iterator

from server.bindings.board_chat import BoardChatBinding
from server.bindings.board_notifier import render_board_html
from server.bindings.mcp_skills import (
    McpSkillsBinding,
    create_http_server,
    dispatch_http_request,
)
from server.core.chat_policy import (
    ChatPolicy,
    DISALLOWED_CHAT_TOOLS,
    InvalidThreadKeyError,
    build_thread_context,
    validate_thread_key,
)
from server.core.verbs import BoardState, ChatBinding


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
        self.assertIn("toggleDrawerFullscreen", html_out)
        self.assertIn("/api/threads/", html_out)
        self.assertIn("textContent", html_out)
        self.assertNotIn("<script>alert(1)</script>", html_out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)


if __name__ == "__main__":
    unittest.main()
