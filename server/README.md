# Outer Host (`server/`)

Privileged post-sandbox supervisor layer for Formann on `smia`. Strictly
decoupled from the zero-credential Sandbox Runner (`framework/runner/`).

## Modules

- **`server/core/verbs.py`** — Abstract Verb Protocols (`ForgeBinding`,
  `BoardNotifierBinding`, `ProposalInboxBinding`, `SkillsBinding`,
  `DiagnosticProvider`, `ChatBinding`, `OuterHostBindings`) and immutable domain
  dataclasses (`BoardState`, `PullRequestRef`, `IssueRef`, `HealthAlert`,
  `AutoMergedReceipt`, `DiagnosisResult`, `BoardThread`, `ChatMessage`,
  `ChatStreamEvent`, `QuickActionChip`, `ThreadContext`).
- **`server/core/chat_policy.py`** — Pure, zero-I/O `ChatPolicy` validating
  Board Thread keys against the strict allowlist (`general`, `issue:<N>`,
  `pr:<N>`, `runner:<host>`), building thread context and quick-action chips,
  and enforcing `DISALLOWED_CHAT_TOOLS = ("Edit", "Write", "NotebookEdit")`.
- **`server/core/policy.py`** — Pure, zero-I/O RADAR Policy Engine
  (`evaluate_tier` / `evaluateTier`, `detect_tier2_paths`,
  `scan_diff_anti_gaming`, `TrustConfig`, `TierEvaluation`). Classifies PRs
  into `DRAFT`, `TIER1_BATCH_MERGE`, `TIER1_AUTO_MERGE`, or `TIER2_HUMAN_EYE`
  with exact reason pills.
- **`server/core/orchestrator.py`** — `HostOrchestrator` finish-line state
  machine driving PR publishing, RADAR tiering, auto-merge of opted-in features,
  unknown-stop diagnosis, and Board surfacing strictly via `OuterHostBindings`.
- **`server/bindings/github_forge.py`** — `GitHubForgeBinding` realizing
  `publish_proof`, `merge_work` (refusing `TIER2_HUMAN_EYE`), PR/issue
  queries, and `needs-triage` issue creation via injectable `git`/`gh` CLI
  runner; `trust_config_from_env` (`AUTO_MERGE_TIER1` defaults to `0`).
- **`server/bindings/board_notifier.py`** — `BoardNotifierBinding`
  (`surface_for_human`), deterministic `collect_runner_health` (zero LLM
  tokens), atomic XSS-safe `render_board_html` / `write_board_html`, alert
  cooldown deduplication, weekday pre-lunch window, and 1-line Slack nudges.
- **`server/deploy/`** — Portable `systemd` user tick service/timer
  (`formann-outer-host.service`, `formann-outer-host.timer`), Tailscale-bound
  HTTP service (`formann-outer-host-http.service`, `formann-outer-host-http.sh`),
  and `install-systemd.sh` for `smia` with safe `git pull --ff-only`
  self-updating preserving `~/.config/formann/outer-host.env`.
- **`server/bindings/board_chat.py`** — `BoardChatBinding` realizing
  `ChatBinding` with atomic per-thread history + `claude` `session_id`
  persistence, non-blocking per-thread busy lock (`ThreadBusyError` -> HTTP
  `409`), thread Reset, post-turn Board refresh callback, injectable streaming
  CLI runner enforcing `--disallowed-tools Edit,Write,NotebookEdit`, and zero
  tokens when idle.
- **`server/bindings/mcp_skills.py`** — `McpSkillsBinding` realizing
  `serve_skills` (`io.modelcontextprotocol/skills`, SEP-2640: `skills/list` +
  `resources/read` progressive disclosure), `serve_stdio`, and
  Tailscale/localhost-only `create_http_server` (`validate_bind_host` refuses
  `0.0.0.0` and public IPs) hosting the Board, `/mcp`, and Board Thread
  `/api/threads/<key>` HTTP/SSE endpoints.
- **`server/bindings/diagnosis.py`** — `BoundedDiagnosisProvider` and
  `DiagnosisCache` implementing bounded 1-shot read-only diagnosis for unknown
  runner stops (0 LLM tokens on healthy/known failures, cached per `run_id`,
  graceful degradation).
- **`server/core/proposals.py`** & **`server/bindings/beast_inbox.py`** —
  Strict `BeastProposal` schema validator and `BeastInboxBinding` realizing
  `ingest_proposal` (idempotency-key dedup, `max_proposals_per_run = 3`,
  strictly `formann:status:needs-triage` only, never touching `framework/inbox.md`).
- **`server/cli.py`** — Unified CLI entrypoint (`tick`, `serve` with
  `--repo`/`FORMANN_REPO`, `--chat-workdir`/`FORMANN_CHAT_WORKDIR`,
  `--threads-dir`/`FORMANN_THREADS_DIR`, `--host`/`FORMANN_BIND_HOST`, `FORMANN_ALLOWED_HOSTS` (further host
  names the server answers to, comma-separated),
  `--port`/`FORMANN_BIND_PORT`, `mcp-stdio`, `ingest`).

## Primary flow

1. Sandbox Runner emits `PROOF.json`, `PROOF_CARD.md`, and `AUDIT_TRAIL.md`.
2. `HostOrchestrator.publish_and_classify` publishes the verified branch via
   `ForgeBinding.publish_proof` and classifies it via `evaluate_tier`.
3. `HostOrchestrator.run_tick` collects open PRs, diffs, and `needs-triage` /
   `Returned to Human` issues through `ForgeBinding`, runs optional bounded
   diagnosis via `DiagnosticProvider` only on unknown stops, and projects state
   via `BoardNotifierBinding.surface_for_human`. It is the only place a pull
   request is merged, and only when every condition below holds:
   `AUTO_MERGE_TIER1=1`, the feature's Auto-merge opt-in
   (`refs/formann/auto-merge/<feature>`, ADR-0015) is on the remote, the
   consumer's checks passed, the proof is complete, the diff could be read and
   no protected path is touched. The merge is pinned to the classified sha.
   A Tier-1 pull request that is not merged says what withheld it.

## Structural claims

- **`server/core/` is pure of external I/O and concrete bindings:** No file in
  `server/core/` imports `subprocess`, `urllib`, `http`, `socket`, or
  `server.bindings`. Checked by
  `server/tests/test_architecture.py::TestArchitectureClaims::test_core_has_no_io_or_binding_imports`.
- **Layer separation between Sandbox Runner and Outer Host:** No file in
  `framework/runner/` imports `server`. Checked by
  `server/tests/test_architecture.py::TestArchitectureClaims::test_runner_never_imports_server`.
- **`AUTO_MERGE_TIER1` defaults to disabled (`False`):** Checked by
  `server/tests/test_policy.py::TestRadarPolicyEngine::test_trust_config_defaults_to_auto_merge_disabled`.
- **`TIER2_HUMAN_EYE` never auto-merges under any configuration:** Checked by
  `server/tests/test_trust_ladder_phase2.py::TestTrustLadderPhase2::test_tier2_prs_never_auto_merge_under_any_configuration`.
- **The flag alone merges nothing; a feature without an Auto-merge opt-in is never merged:** Checked by
  `server/tests/test_auto_merge_conditions.py::TestTickMergesOnlyOptedInFeatures`.
- **An unreadable opt-in, diff or check result merges nothing:** Checked by
  `server/tests/test_auto_merge_conditions.py` (`test_a_failing_opt_in_read_merges_nothing`,
  `test_an_opted_in_pull_request_whose_diff_cannot_be_read_is_human_eye`, `TestCiChecksPassed`).
- **A merge is pinned to the classified sha:** Checked by
  `server/tests/test_auto_merge_conditions.py::TestGitHubForgeOptInAndPinnedMerge::test_merge_is_pinned_to_the_classified_sha`.
- **A Board Thread's agent cannot merge, call the raw API or reach credentials:** Checked by
  `server/tests/test_chat_tools.py::TestChatTools`.
- **A POST from another site's page starts nothing, and a name that only resolves to the host is not served:** Checked by
  `server/tests/test_board_request_origin.py`.
- **Publishing never merges:** Checked by
  `server/tests/test_auto_merge_conditions.py::TestTickMergesOnlyOptedInFeatures::test_publishing_never_merges`.
