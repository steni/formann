"""Contract tests for Skills over MCP (SEP-2640) & Tailscale/localhost-only Board server (#54)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from server.bindings.mcp_skills import (
    MCP_SKILLS_EXTENSION,
    McpSkillsBinding,
    create_http_server,
    dispatch_http_request,
    serve_stdio,
    validate_bind_host,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
FRAMEWORK_ROOT = REPO_ROOT / "framework"


class TestMcpSkillsBinding(unittest.TestCase):
    def setUp(self) -> None:
        self.binding = McpSkillsBinding(FRAMEWORK_ROOT)

    def test_initialize_declares_skills_extension_and_resources(self) -> None:
        resp = self.binding.handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        caps = resp["result"]["capabilities"]
        self.assertIn("resources", caps)
        self.assertIn(MCP_SKILLS_EXTENSION, caps["extensions"])
        self.assertIn(MCP_SKILLS_EXTENSION, caps["experimental"])

    def test_skills_list_exposes_core_playbooks_as_lightweight_metadata(self) -> None:
        resp = self.binding.handle_mcp_request({"jsonrpc": "2.0", "id": 2, "method": "skills/list"})
        skills = resp["result"]["skills"]
        names = {s["name"] for s in skills}
        for expected in ("triage", "grill-with-docs", "to-prd", "to-issues", "review-and-gate", "find-and-fix"):
            self.assertIn(expected, names)
        # Lightweight metadata only — never includes full markdown body
        for s in skills:
            self.assertNotIn("text", s)
            self.assertTrue(s["uri"].startswith("formann://skills/"))

    def test_resources_read_progressive_disclosure_and_unknown_uri_error(self) -> None:
        # Read full SKILL.md on demand
        resp = self.binding.handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "resources/read",
                "params": {"uri": "formann://skills/triage"},
            }
        )
        contents = resp["result"]["contents"]
        self.assertEqual(len(contents), 1)
        self.assertEqual(contents[0]["mimeType"], "text/markdown")
        self.assertIn("triage", contents[0]["text"].lower())

        # Read reference doc inside skill directory (progressive disclosure)
        ref_resp = self.binding.handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "resources/read",
                "params": {"uri": "formann://skills/triage/AGENT-BRIEF.md"},
            }
        )
        self.assertIn("Agent Brief", ref_resp["result"]["contents"][0]["text"])

        # Unknown URI and path traversal both return -32002 error
        for bad_uri in ("formann://skills/does-not-exist", "formann://skills/../../etc/passwd"):
            err_resp = self.binding.handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "resources/read",
                    "params": {"uri": bad_uri},
                }
            )
            self.assertIn("error", err_resp)
            self.assertEqual(err_resp["error"]["code"], -32002)

    def test_stdio_transport_serves_same_skill_registry(self) -> None:
        req_lines = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 10, "method": "skills/list"}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "resources/read",
                        "params": {"uri": "formann://skills/review-and-gate"},
                    }
                ),
            ]
        ) + "\n"
        out = io.StringIO()
        rc = serve_stdio(self.binding, stdin=io.StringIO(req_lines), stdout=out)
        self.assertEqual(rc, 0)
        responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["id"], 10)
        self.assertTrue(any(s["name"] == "triage" for s in responses[0]["result"]["skills"]))
        self.assertEqual(responses[1]["id"], 11)
        self.assertIn("review-and-gate", responses[1]["result"]["contents"][0]["text"])

    def test_validate_bind_host_allows_tailscale_and_localhost_only(self) -> None:
        for allowed in ("127.0.0.1", "localhost", "::1", "100.64.0.1", "100.107.99.65", "fd7a:115c:a1e0::1"):
            self.assertEqual(validate_bind_host(allowed), allowed)

        for forbidden in ("0.0.0.0", "::", "*", "192.168.1.20", "10.0.0.5", "8.8.8.8", "example.com"):
            with self.subTest(host=forbidden):
                with self.assertRaises(ValueError):
                    validate_bind_host(forbidden)

    def test_http_server_routes_board_and_mcp_and_refuses_wildcard_bind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            board_path = Path(tmp) / "board.html"
            board_path.write_text("<!doctype html><html><body><h1>Live Board</h1></body></html>", encoding="utf-8")

            # Refuses 0.0.0.0 before binding
            with self.assertRaises(ValueError):
                create_http_server(host="0.0.0.0", port=0, board_path=board_path, skills_binding=self.binding)

            # Serves live Board HTML on GET /
            status, ctype, data = dispatch_http_request(
                method="GET",
                path="/",
                body=b"",
                board_path=board_path,
                skills_binding=self.binding,
            )
            self.assertEqual(status, 200)
            self.assertIn("text/html", ctype)
            self.assertIn("Live Board", data.decode("utf-8"))

            # Serves MCP JSON-RPC on POST /mcp
            payload = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "skills/list"}).encode("utf-8")
            status, ctype, data = dispatch_http_request(
                method="POST",
                path="/mcp",
                body=payload,
                board_path=board_path,
                skills_binding=self.binding,
            )
            self.assertEqual(status, 200)
            self.assertIn("application/json", ctype)
            body = json.loads(data.decode("utf-8"))
            self.assertEqual(body["id"], 99)
            self.assertTrue(any(s["name"] == "triage" for s in body["result"]["skills"]))


if __name__ == "__main__":
    unittest.main()
