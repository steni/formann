"""Skills over MCP (SEP-2640: `io.modelcontextprotocol/skills`) & Tailscale-hosted Board (#54).

Exposes Formann's playbooks (`/triage`, `/grill-with-docs`, `/to-prd`, `/to-issues`,
`review-and-gate`, `find-and-fix`, etc.) via:
  - `skills/list` (lightweight metadata)
  - `resources/read` (full `SKILL.md` and reference docs on demand — progressive disclosure)

Provides dual transports backed by the exact same `McpSkillsBinding` registry:
  1. Tailscale/localhost-only HTTP server serving the live HTML Board (`GET /`)
     and MCP JSON-RPC endpoint (`POST /mcp`). Strictly refuses `0.0.0.0` or
     public internet binds.
  2. `stdio` MCP transport for local or SSH-invoked clients.
"""

from __future__ import annotations

import ipaddress
import json
import re
import sys
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, IO, Sequence
from urllib.parse import unquote

from server.core.chat_policy import InvalidThreadKeyError, ThreadBusyError
from server.core.verbs import BoardThread, ChatBinding, ChatStreamEvent, SkillDocument, SkillMetadata


MCP_SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
TAILSCALE_IPV4_NET = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_IPV6_NET = ipaddress.ip_network("fd7a:115c:a1e0::/48")

_FRONTMATTER_DESC_RE = re.compile(r"^description:\s*(.+)$", re.MULTILINE)


class SkillNotFoundError(KeyError):
    """Raised when a requested skill or reference resource URI does not exist."""


def validate_bind_host(host: str) -> str:
    """Allow ONLY localhost or Tailscale CGNAT/ULA addresses; strictly refuse 0.0.0.0 / public IPs."""
    cleaned = (host or "").strip()
    if not cleaned:
        raise ValueError("Bind host must be non-empty (localhost or Tailscale IP)")
    if cleaned in {"localhost", "127.0.0.1", "::1"}:
        return cleaned
    if cleaned in {"0.0.0.0", "::", "*"}:
        raise ValueError(f"Refusing public wildcard bind host: {cleaned!r}")
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Refusing non-IP bind host {cleaned!r}; use 127.0.0.1, ::1, localhost, or a Tailscale 100.x IP"
        ) from exc

    if addr.is_loopback:
        return cleaned
    if isinstance(addr, ipaddress.IPv4Address) and addr in TAILSCALE_IPV4_NET:
        return cleaned
    if isinstance(addr, ipaddress.IPv6Address) and addr in TAILSCALE_IPV6_NET:
        return cleaned

    raise ValueError(
        f"Refusing to bind outside Tailscale/localhost: {cleaned!r} is neither loopback nor Tailscale"
    )


LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_SAME_SITE_FETCHES = frozenset({"same-origin", "none"})


def _hostname(authority: str) -> str:
    """The host of a `host[:port]` authority, lower-cased, an IPv6 literal without its brackets."""
    value = authority.strip().lower()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    return value.rsplit(":", 1)[0] if ":" in value else value


def request_refusal(method: str, headers: Any, allowed_hosts: frozenset[str]) -> str | None:
    """Why a request must not be served, or None when it may be.

    The `Host` must be one the server answers to: a host in `allowed_hosts` or a
    Tailscale name (`*.ts.net`). Any other name that merely resolves here is DNS
    rebinding. A POST must also not come from another site's page: an `Origin`
    has to be this very host and port, and `Sec-Fetch-Site`, when the browser
    sends it, same-origin. A client that sends neither is no browser.
    """
    named = {str(name).lower(): str(value) for name, value in dict(headers).items()}
    authority = named.get("host", "").strip().lower()
    host = _hostname(authority)
    if not host or not (host in allowed_hosts or host.endswith(".ts.net")):
        return f"this server does not answer to the host {authority!r}"
    if method != "POST":
        return None
    origin = named.get("origin")
    if origin is not None and origin.strip().lower().split("://", 1)[-1] != authority:
        return f"a page at {origin!r} may not post here"
    fetch_site = named.get("sec-fetch-site")
    if fetch_site is not None and fetch_site.strip().lower() not in _SAME_SITE_FETCHES:
        return "a page on another site may not post here"
    return None


def _extract_description(markdown: str, fallback: str) -> str:
    if markdown.startswith("---"):
        end = markdown.find("\n---", 3)
        if end != -1:
            fm = markdown[3:end]
            m = _FRONTMATTER_DESC_RE.search(fm)
            if m:
                return m.group(1).strip().strip('"').strip("'")
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped[:160]
    return fallback


class McpSkillsBinding:
    """Concrete `serve_skills` binding implementing SEP-2640 (`io.modelcontextprotocol/skills`)."""

    def __init__(self, framework_root: Path) -> None:
        self.framework_root = framework_root.resolve()
        self._skills_index: dict[str, tuple[SkillMetadata, Path]] = {}
        self._resources_index: dict[str, Path] = {}
        self.reload()

    def reload(self) -> None:
        self._skills_index.clear()
        self._resources_index.clear()

        skills_dir = self.framework_root / "skills"
        if skills_dir.is_dir():
            for child in sorted(skills_dir.iterdir()):
                skill_md = child / "SKILL.md"
                if child.is_dir() and skill_md.is_file():
                    name = child.name
                    uri = f"formann://skills/{name}"
                    text = skill_md.read_text(encoding="utf-8")
                    meta = SkillMetadata(
                        name=name,
                        uri=uri,
                        description=_extract_description(text, f"Formann skill /{name}"),
                    )
                    self._skills_index[uri] = (meta, skill_md)
                    self._resources_index[uri] = skill_md
                    # Index reference docs in the same skill directory for progressive disclosure
                    for ref in sorted(child.glob("*.md")):
                        if ref.name == "SKILL.md":
                            continue
                        ref_uri = f"formann://skills/{name}/{ref.name}"
                        self._resources_index[ref_uri] = ref

        steps_dir = self.framework_root / "runner" / "steps"
        if steps_dir.is_dir():
            for step_md in sorted(steps_dir.glob("*.md")):
                name = step_md.stem
                uri = f"formann://skills/{name}"
                text = step_md.read_text(encoding="utf-8")
                meta = SkillMetadata(
                    name=name,
                    uri=uri,
                    description=_extract_description(text, f"Formann runner step {name}"),
                )
                self._skills_index[uri] = (meta, step_md)
                self._resources_index[uri] = step_md

    def serve_skills(self) -> list[SkillMetadata]:
        return [meta for meta, _ in self._skills_index.values()]

    def list_resource_uris(self) -> list[str]:
        return sorted(self._resources_index.keys())

    def read_skill_resource(self, uri: str) -> SkillDocument:
        if not isinstance(uri, str) or ".." in uri or uri not in self._resources_index:
            raise SkillNotFoundError(f"Unknown skill resource URI: {uri!r}")
        path = self._resources_index[uri].resolve()
        # Defense in depth: ensure resolved path remains inside framework_root
        if self.framework_root not in path.parents:
            raise SkillNotFoundError(f"Resource path escapes framework root: {uri!r}")
        return SkillDocument(
            uri=uri,
            mime_type="text/markdown",
            text=path.read_text(encoding="utf-8"),
        )

    def handle_mcp_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """Handle one JSON-RPC 2.0 MCP request."""
        req_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "serverInfo": {"name": "formann-outer-host", "version": "1.0.0"},
                    "capabilities": {
                        "resources": {"listChanged": False},
                        "experimental": {MCP_SKILLS_EXTENSION: {"version": "1.0"}},
                        "extensions": {MCP_SKILLS_EXTENSION: {"version": "1.0"}},
                    },
                },
            }

        if method == "skills/list":
            skills = [
                {
                    "name": s.name,
                    "uri": s.uri,
                    "description": s.description,
                    "version": s.version,
                }
                for s in self.serve_skills()
            ]
            return {"jsonrpc": "2.0", "id": req_id, "result": {"skills": skills}}

        if method == "resources/list":
            resources = []
            for uri in self.list_resource_uris():
                meta = self._skills_index[uri][0] if uri in self._skills_index else None
                resources.append(
                    {
                        "uri": uri,
                        "name": meta.name if meta else uri.rsplit("/", 1)[-1],
                        "description": meta.description if meta else "Formann skill reference document",
                        "mimeType": "text/markdown",
                    }
                )
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": resources}}

        if method == "resources/read":
            uri = params.get("uri")
            try:
                doc = self.read_skill_resource(str(uri or ""))
            except SkillNotFoundError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32002,
                        "message": str(exc),
                        "data": {"uri": uri},
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [
                        {
                            "uri": doc.uri,
                            "mimeType": doc.mime_type,
                            "text": doc.text,
                        }
                    ]
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method!r}"},
        }


def serve_stdio(
    binding: McpSkillsBinding,
    *,
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
) -> int:
    """Serve newline-delimited JSON-RPC 2.0 MCP requests over stdio."""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
        else:
            if not isinstance(req, dict):
                resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
            else:
                # JSON-RPC notifications (no id) require no response
                if "id" not in req and str(req.get("method", "")).startswith("notifications/"):
                    continue
                resp = binding.handle_mcp_request(req)
        out_stream.write(json.dumps(resp) + "\n")
        out_stream.flush()
    return 0


def format_sse_event(ev: ChatStreamEvent) -> bytes:
    """Format one ChatStreamEvent as an SSE frame."""
    payload = json.dumps(ev.data, ensure_ascii=False)
    return f"event: {ev.event}\ndata: {payload}\n\n".encode("utf-8")


def _serialize_thread(thread: BoardThread) -> dict[str, Any]:
    return {
        "key": thread.key,
        "title": thread.title,
        "session_id": thread.session_id,
        "busy": thread.busy,
        "updated_at": thread.updated_at,
        "messages": [
            {"role": m.role, "text": m.text, "timestamp": m.timestamp}
            for m in thread.messages
        ],
        "chips": [
            {"label": c.label, "prompt": c.prompt}
            for c in thread.chips
        ],
    }


def _json_response(status: int, payload: dict[str, Any]) -> tuple[int, str, bytes]:
    return (
        status,
        "application/json; charset=utf-8",
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    )


def _extract_thread_key_for_messages(clean_path: str) -> str | None:
    prefix = "/api/threads/"
    suffix = "/messages"
    if clean_path.startswith(prefix) and clean_path.endswith(suffix):
        raw = clean_path[len(prefix) : -len(suffix)]
        return unquote(raw)
    return None


def _extract_thread_key_for_reset(clean_path: str) -> str | None:
    prefix = "/api/threads/"
    suffix = "/reset"
    if clean_path.startswith(prefix) and clean_path.endswith(suffix):
        raw = clean_path[len(prefix) : -len(suffix)]
        return unquote(raw)
    return None


def _parse_message_text(body: bytes) -> str:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON payload: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object")
    text = str(payload.get("text") if "text" in payload else payload.get("message") or "").strip()
    if not text:
        raise ValueError("Message text must be non-empty")
    return text


def _board_mtime_ns(board_path: Path) -> int:
    try:
        return board_path.stat().st_mtime_ns
    except OSError:
        return 0


def _extract_runner_control(clean_path: str) -> tuple[str, str] | None:
    prefix = "/api/runners/"
    if not clean_path.startswith(prefix):
        return None
    rest = clean_path[len(prefix) :]
    for action in ("pause", "resume"):
        suffix = f"/{action}"
        if rest.endswith(suffix):
            return unquote(rest[: -len(suffix)]), action
    return None


def dispatch_http_request(
    *,
    method: str,
    path: str,
    body: bytes,
    board_path: Path,
    skills_binding: McpSkillsBinding,
    chat_binding: ChatBinding | None = None,
    board_refresh_fn: Callable[[], None] | None = None,
    runner_control_fn: Callable[[str, str], str] | None = None,
) -> tuple[int, str, bytes]:
    """Pure HTTP router for the Outer Host Board + MCP + Board Thread endpoints."""
    clean_path = path.split("?", 1)[0]

    if method == "GET":
        if clean_path in {"/", "/board", "/board.html"}:
            if board_path.is_file():
                return (HTTPStatus.OK, "text/html; charset=utf-8", board_path.read_bytes())
            return (
                HTTPStatus.OK,
                "text/html; charset=utf-8",
                b"<!doctype html><html><body><h1>Formann Board not yet generated.</h1></body></html>",
            )
        if clean_path == "/healthz":
            return (HTTPStatus.OK, "application/json", b'{"ok":true}')
        if clean_path == "/api/board/events":
            payload = json.dumps({"mtime": _board_mtime_ns(board_path)})
            return (
                HTTPStatus.OK,
                "text/event-stream; charset=utf-8",
                f"event: connected\ndata: {payload}\n\n".encode("utf-8"),
            )
        if clean_path.startswith("/api/threads/"):
            if chat_binding is None:
                return _json_response(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "Board chat is not configured"},
                )
            raw_key = unquote(clean_path[len("/api/threads/") :])
            try:
                thread = chat_binding.get_thread(raw_key)
            except InvalidThreadKeyError as exc:
                return _json_response(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return _json_response(HTTPStatus.OK, _serialize_thread(thread))
        return (HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")

    if method == "POST" and clean_path == "/mcp":
        try:
            req = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
        else:
            resp = skills_binding.handle_mcp_request(req if isinstance(req, dict) else {})
        return (
            HTTPStatus.OK,
            "application/json; charset=utf-8",
            json.dumps(resp).encode("utf-8"),
        )

    if method == "POST" and clean_path == "/api/board/refresh":
        if board_refresh_fn is None:
            return _json_response(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "Board refresh is not configured"},
            )
        try:
            board_refresh_fn()
        except Exception as exc:
            return _json_response(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
        return _json_response(HTTPStatus.OK, {"ok": True})

    if method == "POST":
        runner_ctl = _extract_runner_control(clean_path)
        if runner_ctl is not None:
            host, action = runner_ctl
            if runner_control_fn is None:
                return _json_response(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "Runner control is not configured"},
                )
            try:
                html_card = runner_control_fn(host, action)
            except ValueError as exc:
                return _json_response(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                return _json_response(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return _json_response(
                HTTPStatus.OK,
                {"ok": True, "host": host, "action": action, "html": html_card},
            )
        reset_key = _extract_thread_key_for_reset(clean_path)
        if reset_key is not None:
            if chat_binding is None:
                return _json_response(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "Board chat is not configured"},
                )
            try:
                chat_binding.reset_thread(reset_key)
                thread = chat_binding.get_thread(reset_key)
            except InvalidThreadKeyError as exc:
                return _json_response(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except ThreadBusyError as exc:
                return _json_response(HTTPStatus.CONFLICT, {"error": str(exc)})
            return _json_response(HTTPStatus.OK, _serialize_thread(thread))

        msg_key = _extract_thread_key_for_messages(clean_path)
        if msg_key is not None:
            if chat_binding is None:
                return _json_response(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "Board chat is not configured"},
                )
            try:
                text = _parse_message_text(body)
                stream = chat_binding.send_message(msg_key, text)
            except (InvalidThreadKeyError, ValueError) as exc:
                return _json_response(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except ThreadBusyError as exc:
                return _json_response(HTTPStatus.CONFLICT, {"error": str(exc)})
            chunks = [format_sse_event(ev) for ev in stream]
            return (
                HTTPStatus.OK,
                "text/event-stream; charset=utf-8",
                b"".join(chunks),
            )

    return (HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")


def create_http_server(
    *,
    host: str,
    port: int,
    board_path: Path,
    skills_binding: McpSkillsBinding,
    chat_binding: ChatBinding | None = None,
    runners_provider: Callable[[], str] | None = None,
    board_refresh_fn: Callable[[], None] | None = None,
    runner_control_fn: Callable[[str, str], str] | None = None,
    runner_poll_seconds: float = 15.0,
    allowed_hosts: Sequence[str] = (),
) -> ThreadingHTTPServer:
    """Create a Tailscale/localhost-only HTTP server hosting the live Board, MCP, and Board Threads.

    It answers to the host it is bound to, to loopback, to Tailscale names and
    to `allowed_hosts`, and takes a POST only from its own pages (`request_refusal`).
    """
    safe_host = validate_bind_host(host)
    answers_to = LOOPBACK_HOSTS | {_hostname(safe_host)} | {h.strip().lower() for h in allowed_hosts if h.strip()}

    class OuterHostHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep server output quiet and clean

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _refused(self, method: str) -> bool:
            reason = request_refusal(method, self.headers, frozenset(answers_to))
            if reason is None:
                return False
            status, ctype, data = _json_response(HTTPStatus.FORBIDDEN, {"error": reason})
            self._send_bytes(status, ctype, data)
            return True

        def do_GET(self) -> None:  # noqa: N802
            if self._refused("GET"):
                return
            clean_path = self.path.split("?", 1)[0]
            if clean_path == "/api/board/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                last_mtime = _board_mtime_ns(board_path)
                last_runners_html = ""
                last_runner_poll = 0.0
                try:
                    self.wfile.write(
                        f'event: connected\ndata: {{"mtime": {last_mtime}}}\n\n'.encode("utf-8")
                    )
                    self.wfile.flush()
                    ticks = 0
                    while True:
                        now = time.monotonic()
                        if runners_provider is not None and (now - last_runner_poll >= runner_poll_seconds):
                            last_runner_poll = now
                            try:
                                cur_runners_html = runners_provider()
                            except Exception:
                                cur_runners_html = ""
                            if cur_runners_html and cur_runners_html != last_runners_html:
                                last_runners_html = cur_runners_html
                                payload = json.dumps({"html": cur_runners_html}, ensure_ascii=False)
                                self.wfile.write(f"event: runners_updated\ndata: {payload}\n\n".encode("utf-8"))
                                self.wfile.flush()

                        time.sleep(2.0)
                        ticks += 1
                        cur_mtime = _board_mtime_ns(board_path)
                        if cur_mtime != last_mtime:
                            last_mtime = cur_mtime
                            self.wfile.write(
                                f'event: board_updated\ndata: {{"mtime": {cur_mtime}}}\n\n'.encode("utf-8")
                            )
                            self.wfile.flush()
                        elif ticks % 12 == 0:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            status, ctype, data = dispatch_http_request(
                method="GET",
                path=self.path,
                body=b"",
                board_path=board_path,
                skills_binding=skills_binding,
                chat_binding=chat_binding,
                board_refresh_fn=board_refresh_fn,
            )
            self._send_bytes(status, ctype, data)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self._refused("POST"):
                return
            clean_path = self.path.split("?", 1)[0]
            msg_key = _extract_thread_key_for_messages(clean_path)

            if msg_key is not None and chat_binding is not None:
                try:
                    text = _parse_message_text(raw)
                    stream = chat_binding.send_message(msg_key, text)
                except (InvalidThreadKeyError, ValueError) as exc:
                    status, ctype, data = _json_response(
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    self._send_bytes(status, ctype, data)
                    return
                except ThreadBusyError as exc:
                    status, ctype, data = _json_response(
                        HTTPStatus.CONFLICT,
                        {"error": str(exc)},
                    )
                    self._send_bytes(status, ctype, data)
                    return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                try:
                    for ev in stream:
                        self.wfile.write(format_sse_event(ev))
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    close_fn = getattr(stream, "close", None)
                    if callable(close_fn):
                        close_fn()
                return

            status, ctype, data = dispatch_http_request(
                method="POST",
                path=self.path,
                body=raw,
                board_path=board_path,
                skills_binding=skills_binding,
                chat_binding=chat_binding,
                board_refresh_fn=board_refresh_fn,
                runner_control_fn=runner_control_fn,
            )
            self._send_bytes(status, ctype, data)

    return ThreadingHTTPServer((safe_host, port), OuterHostHandler)
