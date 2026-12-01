#!/usr/bin/env python3
"""Formann Outer Host CLI entrypoint (`python3 -m server.cli ...`).

Subcommands:
  - `tick`      Run one deterministic Outer Host tick (health, PRs, RADAR, Board, 1-line Slack)
  - `serve`     Serve the live HTML Board and MCP endpoint over Tailscale/localhost only
  - `mcp-stdio` Serve Formann skills over stdio MCP transport (SEP-2640)
  - `ingest`    Ingest a JSON batch of Beast Proposals into `formann:status:needs-triage`
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

from server.bindings.beast_inbox import BeastInboxBinding
from server.bindings.board_notifier import (
    BoardNotifierBinding,
    collect_runner_health_and_status,
    parse_hosts_spec,
)
from server.bindings.diagnosis import BoundedDiagnosisProvider
from server.bindings.github_forge import GitHubForgeBinding, trust_config_from_env
from server.bindings.mcp_skills import McpSkillsBinding, create_http_server, serve_stdio
from server.core.orchestrator import HostOrchestrator
from server.core.verbs import OuterHostBindings


REPO_ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Formann Outer Host CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_tick = sub.add_parser("tick", help="Run one deterministic Outer Host tick")
    p_tick.add_argument("--repo", default=os.environ.get("FORMANN_REPO", "omumuas/omumu"))
    p_tick.add_argument(
        "--board-path",
        type=Path,
        default=Path(os.environ.get("FORMANN_BOARD_PATH", str(Path.home() / ".cache" / "formann" / "board.html"))),
    )
    p_tick.add_argument(
        "--state-path",
        type=Path,
        default=Path(os.environ.get("FORMANN_STATE_PATH", str(Path.home() / ".cache" / "formann" / "state.json"))),
    )
    p_tick.add_argument("--board-url", default=os.environ.get("FORMANN_BOARD_URL", ""))
    p_tick.add_argument("--hosts", default=os.environ.get("FORMANN_HOSTS", ""))
    p_tick.add_argument("--enable-diagnosis", action="store_true")

    p_serve = sub.add_parser("serve", help="Serve live HTML Board + MCP over Tailscale/localhost")
    p_serve.add_argument("--host", default=os.environ.get("FORMANN_BIND_HOST", "127.0.0.1"))
    p_serve.add_argument("--port", type=int, default=int(os.environ.get("FORMANN_BIND_PORT", "8787")))
    p_serve.add_argument(
        "--board-path",
        type=Path,
        default=Path(os.environ.get("FORMANN_BOARD_PATH", str(Path.home() / ".cache" / "formann" / "board.html"))),
    )
    p_serve.add_argument("--framework-root", type=Path, default=REPO_ROOT / "framework")

    p_stdio = sub.add_parser("mcp-stdio", help="Serve Formann skills over stdio MCP transport")
    p_stdio.add_argument("--framework-root", type=Path, default=REPO_ROOT / "framework")

    p_ingest = sub.add_parser("ingest", help="Ingest a JSON batch of Beast Proposals")
    p_ingest.add_argument("--repo", default=os.environ.get("FORMANN_REPO", "omumuas/omumu"))
    p_ingest.add_argument("--run-id", required=True)
    p_ingest.add_argument("--input-json", type=Path, required=True)
    p_ingest.add_argument(
        "--state-path",
        type=Path,
        default=Path(os.environ.get("FORMANN_INBOX_STATE_PATH", str(Path.home() / ".cache" / "formann" / "inbox.json"))),
    )

    args = parser.parse_args(argv)

    if args.cmd == "mcp-stdio":
        return serve_stdio(McpSkillsBinding(args.framework_root))

    if args.cmd == "serve":
        skills = McpSkillsBinding(args.framework_root)
        httpd = create_http_server(
            host=args.host,
            port=args.port,
            board_path=args.board_path,
            skills_binding=skills,
        )
        print(f"Formann Outer Host listening on http://{args.host}:{args.port}/ (Board + /mcp)", file=sys.stderr)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return 0

    if args.cmd == "ingest":
        raw = json.loads(args.input_json.read_text(encoding="utf-8"))
        proposals = raw if isinstance(raw, list) else [raw]
        forge = GitHubForgeBinding(args.repo)
        inbox = BeastInboxBinding(forge, state_path=args.state_path)
        res = inbox.ingest_proposal(proposals, run_id=args.run_id)
        print(
            json.dumps(
                {
                    "accepted": [i.number for i in res.accepted],
                    "deduplicated": list(res.deduplicated),
                    "rejected": list(res.rejected),
                },
                indent=2,
            )
        )
        return 0 if not res.rejected else 2

    if args.cmd == "tick":
        forge = GitHubForgeBinding(args.repo)
        notifier = BoardNotifierBinding(
            board_path=args.board_path,
            state_path=args.state_path,
            board_url=args.board_url,
        )
        diag = (
            BoundedDiagnosisProvider(cache_path=args.state_path.with_name("diagnosis-cache.json"))
            if args.enable_diagnosis
            else None
        )
        orch = HostOrchestrator(
            OuterHostBindings(
                forge=forge,
                board_notifier=notifier,
                diagnostics=diag,
                repo=args.repo,
            ),
            trust_config=trust_config_from_env(),
        )
        alerts, runners = (
            collect_runner_health_and_status(parse_hosts_spec(args.hosts))
            if args.hosts
            else ([], [])
        )
        out = orch.run_tick(
            alerts=alerts,
            runners=runners,
            now_utc=dt.datetime.now(dt.timezone.utc),
        )
        print(json.dumps(out.surface_result, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
