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
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, IO

from server.core.verbs import SkillDocument, SkillMetadata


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


def dispatch_http_request(
    *,
    method: str,
    path: str,
    body: bytes,
    board_path: Path,
    skills_binding: McpSkillsBinding,
) -> tuple[int, str, bytes]:
    """Pure HTTP router for the Outer Host Board + MCP endpoint."""
    if method == "GET":
        if path in {"/", "/board", "/board.html"}:
            if board_path.is_file():
                return (HTTPStatus.OK, "text/html; charset=utf-8", board_path.read_bytes())
            return (
                HTTPStatus.OK,
                "text/html; charset=utf-8",
                b"<!doctype html><html><body><h1>Formann Board not yet generated.</h1></body></html>",
            )
        if path == "/healthz":
            return (HTTPStatus.OK, "application/json", b'{"ok":true}')
        return (HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")

    if method == "POST" and path == "/mcp":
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

    return (HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")


def create_http_server(
    *,
    host: str,
    port: int,
    board_path: Path,
    skills_binding: McpSkillsBinding,
) -> ThreadingHTTPServer:
    """Create a Tailscale/localhost-only HTTP server hosting the live Board and MCP endpoint."""
    safe_host = validate_bind_host(host)

    class OuterHostHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep server output quiet and clean

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            status, ctype, data = dispatch_http_request(
                method="GET",
                path=self.path,
                body=b"",
                board_path=board_path,
                skills_binding=skills_binding,
            )
            self._send_bytes(status, ctype, data)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            status, ctype, data = dispatch_http_request(
                method="POST",
                path=self.path,
                body=raw,
                board_path=board_path,
                skills_binding=skills_binding,
            )
            self._send_bytes(status, ctype, data)

    return ThreadingHTTPServer((safe_host, port), OuterHostHandler)
