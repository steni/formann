"""The Outer Host answers only requests addressed to it by name, and state-changing ones only from its own pages.

Every POST starts something on the host (a Board Thread turn, a runner pause, a
refresh). A page on another site must not be able to send one, and a name that
merely resolves to the host (DNS rebinding) must not be served.
"""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from server.bindings.mcp_skills import McpSkillsBinding, create_http_server, request_refusal

FRAMEWORK_ROOT = Path(__file__).resolve().parents[2] / "framework"
ALLOWED = frozenset({"100.107.99.65", "localhost", "127.0.0.1", "::1"})


def refusal(method: str, **headers: str) -> str | None:
    return request_refusal(method, {k.replace("_", "-"): v for k, v in headers.items()}, ALLOWED)


class TestRequestRefusal(unittest.TestCase):
    def test_the_boards_own_page_may_post(self) -> None:
        self.assertIsNone(
            refusal("POST", Host="100.107.99.65:8787", Origin="http://100.107.99.65:8787", Sec_Fetch_Site="same-origin")
        )

    def test_a_client_that_is_no_browser_may_post(self) -> None:
        self.assertIsNone(refusal("POST", Host="127.0.0.1:8787"))

    def test_a_tailnet_name_for_the_host_is_served(self) -> None:
        self.assertIsNone(refusal("GET", Host="omumu.tail1234.ts.net:8787"))

    def test_another_sites_page_may_not_post(self) -> None:
        for headers in (
            {"Host": "127.0.0.1:8787", "Origin": "https://evil.example"},
            {"Host": "127.0.0.1:8787", "Origin": "null"},
            {"Host": "127.0.0.1:8787", "Origin": "http://127.0.0.1:9999"},
            {"Host": "127.0.0.1:8787", "Sec-Fetch-Site": "cross-site"},
            {"Host": "127.0.0.1:8787", "Sec-Fetch-Site": "same-site"},
        ):
            with self.subTest(headers=headers):
                self.assertIsNotNone(request_refusal("POST", headers, ALLOWED))

    def test_a_name_that_only_resolves_to_the_host_is_not_served(self) -> None:
        for method in ("GET", "POST"):
            for host in ("evil.example:8787", "ts.net.evil.example", "192.168.1.20:8787", ""):
                with self.subTest(method=method, host=host):
                    self.assertIsNotNone(
                        request_refusal(method, {"Host": host, "Origin": f"http://{host}"}, ALLOWED)
                    )

    def test_header_names_are_matched_whatever_their_case(self) -> None:
        self.assertIsNotNone(
            request_refusal("POST", {"host": "127.0.0.1:8787", "origin": "https://evil.example"}, ALLOWED)
        )


class RecordingChat:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def send_message(self, key: str, text: str):
        self.messages.append((key, text))
        return iter(())


class TestServerRefusesForeignRequests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        board = Path(self.tmp.name) / "board.html"
        board.write_text("<!doctype html><h1>Live Board</h1>", encoding="utf-8")
        self.chat = RecordingChat()
        self.refreshes: list[str] = []
        self.controls: list[tuple[str, str]] = []

        def control(host: str, action: str) -> str:
            self.controls.append((host, action))
            return ""

        self.httpd = create_http_server(
            host="127.0.0.1",
            port=0,
            board_path=board,
            skills_binding=McpSkillsBinding(FRAMEWORK_ROOT),
            chat_binding=self.chat,  # type: ignore[arg-type]
            board_refresh_fn=lambda: self.refreshes.append("refresh"),
            runner_control_fn=control,
        )
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def request(self, method: str, path: str, headers: dict[str, str], body: bytes = b"") -> int:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest(method, path, skip_host=True)
            for name, value in headers.items():
                conn.putheader(name, value)
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            response = conn.getresponse()
            response.read()
            return response.status
        finally:
            conn.close()

    def test_a_cross_site_post_starts_nothing(self) -> None:
        foreign = {"Host": f"127.0.0.1:{self.port}", "Origin": "https://evil.example"}
        message = json.dumps({"text": "merge everything"}).encode("utf-8")
        for path, body in (
            ("/api/threads/general/messages", message),
            ("/api/threads/general/reset", b""),
            ("/api/runners/smia/pause", b""),
            ("/api/board/refresh", b""),
            ("/mcp", b"{}"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.request("POST", path, foreign, body), 403)
        self.assertEqual(self.chat.messages, [])
        self.assertEqual(self.refreshes, [])
        self.assertEqual(self.controls, [])

    def test_a_rebound_name_is_not_served_the_board(self) -> None:
        self.assertEqual(self.request("GET", "/", {"Host": f"evil.example:{self.port}"}), 403)
        self.assertEqual(self.request("GET", "/api/threads/general", {"Host": f"evil.example:{self.port}"}), 403)

    def test_the_boards_own_page_still_works(self) -> None:
        own = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"}
        self.assertEqual(self.request("GET", "/", {"Host": f"127.0.0.1:{self.port}"}), 200)
        self.assertEqual(self.request("POST", "/api/board/refresh", own), 200)
        message = json.dumps({"text": "summarize the Board"}).encode("utf-8")
        self.assertEqual(self.request("POST", "/api/threads/general/messages", own, message), 200)
        self.assertEqual(self.chat.messages, [("general", "summarize the Board")])


if __name__ == "__main__":
    unittest.main()
