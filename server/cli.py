#!/usr/bin/env python3
"""Formann Outer Host CLI entrypoint (`python3 -m server.cli ...`).

Subcommands:
  - `tick`      Run one deterministic Outer Host tick (health, PRs, RADAR, Board, 1-line Slack)
  - `serve`     Serve the live HTML Board, MCP, and Board Threads over Tailscale/localhost only
  - `mcp-stdio` Serve Formann skills over stdio MCP transport (SEP-2640)
  - `ingest`    Ingest a JSON batch of Beast Proposals into `formann:status:needs-triage`
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from server.bindings.beast_inbox import BeastInboxBinding
from server.bindings.board_chat import BoardChatBinding
from server.bindings.board_notifier import (
    BoardNotifierBinding,
    collect_paused_runners,
    collect_remote_claim_runners,
    collect_runner_health_and_status,
    merge_runner_statuses,
    parse_hosts_spec,
    pause_runner,
    read_board_state_json,
    render_active_runners_card_html,
    resume_runner,
    validate_runner_host,
)
from server.bindings.diagnosis import BoundedDiagnosisProvider
from server.bindings.github_forge import GitHubForgeBinding, trust_config_from_env
from server.bindings.mcp_skills import (
    McpSkillsBinding,
    create_http_server,
    serve_stdio,
    validate_bind_host,
)
from server.core.orchestrator import HostOrchestrator
from server.core.verbs import BoardState, OuterHostBindings


REPO_ROOT = Path(__file__).resolve().parents[1]


def build_parser() -> argparse.ArgumentParser:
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

    p_serve = sub.add_parser("serve", help="Serve live HTML Board + MCP + Board Threads over Tailscale/localhost")
    p_serve.add_argument("--host", default=os.environ.get("FORMANN_BIND_HOST", "127.0.0.1"))
    p_serve.add_argument("--port", type=int, default=int(os.environ.get("FORMANN_BIND_PORT", "8787")))
    p_serve.add_argument("--repo", default=os.environ.get("FORMANN_REPO", "omumuas/omumu"))
    p_serve.add_argument(
        "--board-path",
        type=Path,
        default=Path(os.environ.get("FORMANN_BOARD_PATH", str(Path.home() / ".cache" / "formann" / "board.html"))),
    )
    p_serve.add_argument(
        "--state-path",
        type=Path,
        default=Path(os.environ.get("FORMANN_STATE_PATH", str(Path.home() / ".cache" / "formann" / "state.json"))),
    )
    p_serve.add_argument("--board-url", default=os.environ.get("FORMANN_BOARD_URL", ""))
    p_serve.add_argument("--hosts", default=os.environ.get("FORMANN_HOSTS", ""))
    chat_workdir_env = os.environ.get("FORMANN_CHAT_WORKDIR", "").strip()
    p_serve.add_argument(
        "--chat-workdir",
        type=Path,
        default=Path(chat_workdir_env) if chat_workdir_env else None,
    )
    p_serve.add_argument(
        "--threads-dir",
        type=Path,
        default=Path(os.environ.get("FORMANN_THREADS_DIR", str(Path.home() / ".cache" / "formann" / "threads"))),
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

    return parser


def _make_fast_board_refresh(args: argparse.Namespace) -> Callable[[str], None]:
    """Build a post-turn Board refresh callback that updates board.html silently (no Slack)."""

    def _refresh(_thread_key: str) -> None:
        forge = GitHubForgeBinding(args.repo)
        notifier = BoardNotifierBinding(
            board_path=args.board_path,
            state_path=args.state_path,
            board_url=args.board_url,
            menu_enabled=False,
            slack_sender=lambda _msg: False,
        )
        orch = HostOrchestrator(
            OuterHostBindings(
                forge=forge,
                board_notifier=notifier,
                repo=args.repo,
            ),
            trust_config=trust_config_from_env(),
        )
        alerts, probed_runners = (
            collect_runner_health_and_status(parse_hosts_spec(args.hosts))
            if args.hosts
            else ([], [])
        )
        paused = collect_paused_runners(args.repo)
        runners = merge_runner_statuses(
            probed_runners,
            collect_remote_claim_runners(args.repo),
            paused_hosts=paused,
        )
        orch.run_tick(
            alerts=alerts,
            runners=runners,
            now_utc=dt.datetime.now(dt.timezone.utc),
        )

    return _refresh


def _make_cached_runners_controller(
    args: argparse.Namespace,
    *,
    ttl_seconds: float = 10.0,
) -> tuple[Callable[[], str] | None, Callable[[str, str], str]]:
    hosts = parse_hosts_spec(args.hosts)
    lock = threading.Lock()
    cache: dict[str, object] = {"ts": 0.0, "html": ""}

    def _compute(force: bool = False) -> str:
        now = time.monotonic()
        if not force:
            with lock:
                if now - float(cache["ts"]) < ttl_seconds and cache["html"]:
                    return str(cache["html"])
        _, probed = collect_runner_health_and_status(hosts) if hosts else ([], [])
        paused = collect_paused_runners(args.repo)
        runners = merge_runner_statuses(
            probed,
            collect_remote_claim_runners(args.repo),
            paused_hosts=paused,
        )
        rendered = render_active_runners_card_html(runners, args.repo, paused_hosts=paused)
        with lock:
            cache["ts"] = time.monotonic()
            cache["html"] = rendered
        return rendered

    def _control(host: str, action: str) -> str:
        valid_host = validate_runner_host(host)
        if action == "pause":
            pause_runner(args.repo, valid_host)
        elif action == "resume":
            resume_runner(args.repo, valid_host)
        else:
            raise ValueError(f"Unsupported runner action: {action!r}")
        return _compute(force=True)

    provider = _compute if (hosts or args.repo) else None
    return provider, _control


def build_serve_components(
    args: argparse.Namespace,
    *,
    on_turn_complete: Callable[[str], None] | None = None,
) -> tuple[str, int, Path, McpSkillsBinding, BoardChatBinding]:
    """Validate bind host and construct Outer Host HTTP server bindings for `serve`."""
    safe_host = validate_bind_host(args.host)
    skills = McpSkillsBinding(args.framework_root)
    refresh_hook = on_turn_complete if on_turn_complete is not None else _make_fast_board_refresh(args)
    snapshot_path = args.board_path.with_suffix(".json")

    def _load_board_state() -> BoardState:
        loaded = read_board_state_json(snapshot_path)
        if loaded is not None:
            return loaded
        return BoardState(
            generated_at=dt.datetime.now(dt.timezone.utc).isoformat(),
            repo=args.repo,
        )

    chat = BoardChatBinding(
        threads_dir=args.threads_dir,
        workdir=args.chat_workdir,
        board_state_provider=_load_board_state,
        on_turn_complete=refresh_hook,
    )
    return safe_host, args.port, args.board_path, skills, chat


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "mcp-stdio":
        return serve_stdio(McpSkillsBinding(args.framework_root))

    if args.cmd == "serve":
        safe_host, port, board_path, skills, chat = build_serve_components(args)
        refresh_fn = _make_fast_board_refresh(args)
        runners_provider, runner_control_fn = _make_cached_runners_controller(args)
        httpd = create_http_server(
            host=safe_host,
            port=port,
            board_path=board_path,
            skills_binding=skills,
            chat_binding=chat,
            runners_provider=runners_provider,
            board_refresh_fn=lambda: refresh_fn("manual"),
            runner_control_fn=runner_control_fn,
            allowed_hosts=os.environ.get("FORMANN_ALLOWED_HOSTS", "").split(","),
        )
        print(
            f"Formann Outer Host listening on http://{safe_host}:{port}/ (Board + /mcp + /api/threads)",
            file=sys.stderr,
        )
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
        alerts, probed_runners = (
            collect_runner_health_and_status(parse_hosts_spec(args.hosts))
            if args.hosts
            else ([], [])
        )
        paused = collect_paused_runners(args.repo)
        runners = merge_runner_statuses(
            probed_runners,
            collect_remote_claim_runners(args.repo),
            paused_hosts=paused,
        )
        out = orch.run_tick(
            alerts=alerts,
            runners=runners,
            now_utc=dt.datetime.now(dt.timezone.utc),
        )
        summary = dict(out.surface_result)
        if out.archived_features:
            summary["archived_features"] = [
                {
                    "parent_number": r.parent_number,
                    "slug": r.slug,
                    "merged_pr_number": r.merged_pr_number,
                }
                for r in out.archived_features
            ]
        print(json.dumps(summary, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
