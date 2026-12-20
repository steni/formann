# AFK runner

Detailed architecture and process flow of the runner that drains a feature's `ready-for-agent + AFK` queue without maintainer keystrokes. This doc complements three other surfaces:

- [`lifecycle.md`](lifecycle.md) — high-level overview and where the runner fits in the pipeline.
- [`runner/README.md`](runner/README.md) — operator-facing reference (per-run output, sandbox primitives, OAuth setup, smoke test, verification recipes).
- `.features/afk-runner/PRD.md` (or `.features/.archived/afk-runner/PRD.md` once archived) — full design rationale, user stories, out-of-scope decisions, and the original module decomposition.

If you want to *use* the runner, start with the README. If you want to *understand* the runner, start here.

## Why the runner exists

The maintainer triages many issues as `ready-for-agent + AFK` — work that has been pre-authorized to run unattended. Advancing each one to `in-review` requires a manual `/implement` invocation, observation of the result, and dispatch of the next. The bottleneck is the maintainer's time at the keyboard for work that, by definition, doesn't need their judgment in the loop.

The runner replaces the keystroke. Given a feature, it sequentially drains the eligible queue, dispatching each issue inside an isolated sandbox container, classifying outcomes from a structured tracker delta, and propagating any commits the dispatch lands to the host repo. After a successful AFK implement, the runner walks a Consumer-owned **post-implement manifest** of follow-on steps; the default manifest is a single independent **review-and-gate** step that decides whether to auto-accept to `done` or surface the findings for the maintainer's return.

## Where it fits in the lifecycle

The runner sits between **triage** (which sets `ready-for-agent + AFK`) and **verify** (the maintainer's `/triage <#> done`-or-rework decision):

```
…triage ─► ready-for-agent + AFK ─► [runner: implement + post-implement walk] ─► done | in-review (with findings)
```

It does not change the pipeline or the state machine. It only automates which keystroke moves an issue through a stretch of states the maintainer has already authorized.

The runner dispatches **eligible AFK refs only** — both loop and single-dispatch modes share that gate. Loop mode enforces it via the snapshot's `eligible` flag at selection time; single-dispatch (`--issue <ref>`) reads the same flag for the named ref before dispatching and refuses with exit 2 if the ref is HITL, has the wrong status, has unmet blockers, or is missing from the feature snapshot. HITL refs are not the runner's mandate — the maintainer's manual verify is the contract there, and `/implement <ref>` invoked locally lands the same `in-review` outcome without paying the sandbox/checkout overhead.

**On failure, the runner doesn't rewrite state — it never takes an issue back to `ready-for-agent` itself.** What happens to the issue depends on what failed:

- **Implement-stage FAIL** (classifier verdict or container error) — two sub-cases:
  - **Logical bail** — `/implement` posted an explanation and flipped status to `needs-info`. The status change makes the issue ineligible on its own; no abort flag is needed. To resume, the maintainer revises the brief and runs `/triage <ref> ready-for-agent`. Under local-markdown, the bail comment lands as a `tracker:` commit; under GitHub Issues, it is an API call that produces no commit. Either way, the abort-flag logic is unaffected — it is a runner-internal file (`.runner-state/aborted/<feature>/<NN>`), independent of the binding.
  - **Technical failure** (container died before any tracker write) — status is still `ready-for-agent`, so the runner writes an abort flag to prevent re-dispatch.
- **`gate-failed` / `review-aborted`** — `/implement` succeeded, but a post-implement step's dispatch errored (nonzero exit, or a transport-class crash) or left the issue on an off-mission status. The issue sits at `in-review` and is no longer eligible; the runner writes an abort flag for unified "what is the runner stuck on" visibility. (A step that merely surfaces findings without erroring is **not** a failure — see `left-for-human` below.)
- **`halt → runaway`** — a misconfigured post-implement step drove the issue *back* to `ready-for-agent` (eligible). Left alone the runner would re-dispatch it forever, so the runner halts the entire run immediately. No abort flag is written — the issue is eligible, not stuck; the fault is the manifest, which the maintainer fixes.

A non-failing walk that simply runs out of steps with the issue still at `in-review` is recorded as **`left-for-human`** (no abort flag): the work shipped, a step left findings for the maintainer, and the issue waits for the human's verify on return.

The failed `/implement` (or step) already posted its own comment; the runner adds nothing. The abort-flag mechanism — file location, format, and recovery recipe — is detailed under [Abort flags](#abort-flags) below.

## Binding portability

The runner is binding-portable by design. Porting to a different issue-tracker binding (GitHub Issues, Jira, …) is a binding-level change, not a runner-level rewrite.

Concretely, swapping the binding means:

- Rewriting `<binding>/tracker-snapshot` to read state from the new tracker.
- Expanding the binding doc with the new tracker's write conventions for skills (`/triage`, `/implement`, `/to-issues`, …) — same skill prose, different mechanical actions.

It does **not** mean:

- Rewriting `run-the-queue.sh`.
- Forking a parallel runner.
- Changing the dispatch loop, classifier, post-implement walk, or the host-propagation step.

The runner's coupling to git is to **code transport**, not to the tracker. The host repo, the runner-checkout, and propagation are all about landing the dispatched container's code commits on the host's branch — universal across bindings, since code lives in git regardless of where tracker state lives.

Tracker reads go through `<binding>/tracker-snapshot`, which is binding-implementation-specific by contract (read files for local-markdown, query an API for GitHub Issues, etc.). Tracker writes happen inside the dispatched `claude` session, which follows the binding doc's prose conventions the same way `/triage` does outside the runner.

If a runner change appears to require special-casing one binding's tracker mechanics (e.g., assuming tracker mutations land as git commits in the runner-checkout), that's a coupling leak and should be refactored back behind the binding contract, not encoded into the runner.

## Architecture

### Runner script — `framework/runner/run-the-queue.sh`

The orchestrator. A bash script structured as:

1. **Argument parsing** — three modes, each accepting an optional `--model <id>` flag:
   - **Drain mode** (bare invocation, no args) — walks every active feature in discovery order and drains the ones it's allowed to touch. The scheduled-job shape: park host on master, fire the runner, every authorized AFK queue advances.
   - **Loop mode** (`--feature <slug>`) — narrows to a single feature; refuses loudly on structural gate failures.
   - **Single-dispatch mode** (`--issue <feature>/<NN>`) — dispatches a single ref; refuses loudly on eligibility gate failures.
   `--model <id>` overrides the model for every dispatch in the run (implement and each walk item). Without the flag, behavior is byte-identical to prior runs.
   Drain and loop mode also accept `--idle <seconds>`: the runner becomes long-lived, repeating the drain as **passes** with a `<seconds>` sleep between them instead of exiting (see "Idle loop" below). Refused with `--issue`; absent, the runner makes one pass and exits.
   Every mode also accepts `--no-caffeinate`, which skips the default macOS wake assertion (`caffeinate -i -s` tied to the runner pid) that otherwise keeps an unattended host from idle-sleeping or timer-throttling the run; hosts without `caffeinate` log a note and continue.
2. **Runner's Formann, then pre-flight** — before the run dir, the lock and any claim, `start_runner_formann` fast-forwards `$RUNNER_FORMANN_DIR` to `$RUNNER_FORMANN_REF` (`formann-update.sh`) and re-executes the runner from that checkout when the sha moved or the runner was started from another copy (such as `.formann`); a refusal becomes `preflight-abort: runner-formann`. With `--idle`, each later pass repeats the update (`formann-refused` skips the pass; `formann-updated` ends the run, which re-executes on the new code). The sha goes into the Claim and `SUMMARY.md`. See *The Runner's Formann* in the runner README. Then the fail-fast pre-flight invariants (see below); right after the lock the runner refreshes the **Judges checkout** (see below), which `--idle` repeats before every later pass. The set differs by mode: drain mode defers runner-checkout sync and mvn-cache to the per-feature loop; narrowed modes materialise them up front.
3. **Outer drain loop** (drain mode only) — one iteration per feature: evaluate per-feature gate; if `drain`, run the per-issue loop scoped to that feature; if `skip:<reason>`, record a SUMMARY row and continue.
4. **Per-issue dispatch loop** — one iteration per issue inside a drained feature: snapshot, pick, implement, classify, propagate, then walk the post-implement manifest (dispatch each step, classify, propagate per step).
5. **Idle loop** (`--idle` only) — `run_idle` wraps steps 3–4 as passes; see "Idle loop" below.
6. **EXIT trap** — writes `SUMMARY.md`, prints the end-of-run table, releases the pidfile lock.

### Idle loop

With `--idle <seconds>`, `run_idle` runs the drain (or the loop over one feature) as a **pass**, then sleeps `<seconds>` and starts the next one. Each pass after the first first refreshes what a fresh run would see: drain mode re-runs discovery (keeping the previous list if it fails), loop mode re-syncs the runner-checkout (skipping the pass if that fails); every feature is then synced and snapshotted as usual. So an issue made ready while the runner sleeps is dispatched on the next pass, without a restart. Each pass also clears the "Blocked this pass" set, so a step that ended Blocked on the previous pass is retried (see "Blocked steps").

A pass that dispatched anything writes `<run-dir>/pass-<NNNN>/SUMMARY.md` and keeps its per-issue artifacts in that directory; its records are then cleared, and the run's `SUMMARY.md` ends with a `## Passes` index. An empty pass leaves no directory. The sleep runs in one-second ticks against a wall-clock deadline, so SIGINT/SIGTERM during it stops the runner within a second with stop reason `interrupted` and exit 0. `propagation-error` and `runaway-halt` leave the idle loop with exit 1; every other pass outcome (queue empty, every feature considered, a parked feature, a tracker or fetch outage) sleeps and tries again. The runner README documents running it as a launchd or systemd service.

Pure logic (`classify_outcome`, `next_eligible_ref`, `next_eligible_feature`, `classify_item_action`, `resolve_manifest`, `walk_post_implement_steps`, formatters) is sourceable; `main` runs only when the script is executed directly. The `bats` suite under `runner/tests/` exercises that logic with synthetic inputs.

### Sandbox container

Each dispatch runs in a fresh container built from `$HOST_REPO/runner/Dockerfile` (consumer-owned):

- Debian-slim base, JDK 25, Maven, git, and the `claude` CLI installed via npm.
- Non-root user (UID/GID 1000), workdir `/repo`.
- Pass-through entrypoint that suppresses kernel core dumps (`ulimit -c 0`) so an in-container crash can't drop a `core` file into the bind-mounted runner-checkout.
- Permissions: `claude --dangerously-skip-permissions`. The blast radius is bounded by the container, not by per-tool allowlists.

The container mounts:

- **Runner-checkout** at `/repo` — a separate clone, not the host repo. The container has no access to the host's `.git/`.
- **Judges** at `/repo/.claude/{skills,agents,rules}`, read-only, from the **Judges checkout** (see below).
- **Per-feature mvn cache** at `/home/runner/.m2` — Docker volume named `runner-mvn-cache-<slug>`.
- **OAuth token** as `CLAUDE_CODE_OAUTH_TOKEN` env var — retrieved once from Keychain during pre-flight, held in the runner shell's memory as a private variable for the rest of the run, and passed to each container via `docker run --env-file <(printf …)` (bash process substitution, a kernel pipe). Never written to disk on the host, logged, or echoed. This keeps the token out of `docker run`'s argv and `/proc/<pid>/cmdline`; the only residual exposure is the bash variable in the runner's own `/proc/<runner-pid>/environ`, bounded by the same Unix UID.
- **Binding and consumer env** — `KEY=value` lines from the issue-tracker binding's `docs/formann/issue-tracker/sandbox-env` (e.g. `GH_TOKEN`, `GH_REPO`) and, when present and executable, the consumer's own `<consumer>/runner/sandbox-env` (credentials only that project's agents need). Both are read from the host repo, validated by the same rules, and passed through inline `--env-file <(…)`. The consumer hook may only add variables: a key the runner or the binding already sets, or any `ANTHROPIC_*` / `CLAUDE_CODE_*` key (these configure the dispatch's `claude`, and some outrank the OAuth token), fails the dispatch, naming the key but never the value. Unlike the binding's hook, the consumer's is tracked, so an agent can commit changes to it that run on the host once the maintainer pulls them. Review changes to it as host-side code.

### Sandbox network — `framework/runner/setup-network.sh`

A custom Docker bridge (`afk-runner-sandbox`, bridge interface `afk-rnr-br0`, subnet `192.168.219.0/24`) with iptables rules that:

- **Allow** intra-bridge traffic (so containers can talk to each other).
- **Allow** public internet (Anthropic API, Maven Central, GitHub, javadoc).
- **Deny** RFC1918 destinations: `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`. The LAN, corporate VPN ranges, in-network deploy targets are unreachable.

Rules live in a dedicated chain (`AFK-RUNNER-SANDBOX-FW`) that `DOCKER-USER` jumps to for packets entering on the sandbox bridge. Idempotent — re-running `setup-network.sh` re-applies rules cleanly. They persist for as long as the Docker daemon's iptables state is intact (cleared by Docker Desktop restart; re-applied by the next pre-flight).

### Tracker-snapshot — the binding interface

The runner consumes the issue tracker through a single binding-supplied executable, reached via the role surface: `$HOST_REPO/docs/formann/issue-tracker/tracker-snapshot <feature-slug>`. It emits a JSON document on stdout:

```json
{
  "feature": "<slug>",
  "issues": [
    {
      "ref": "<feature>/NN",
      "nn": "<binding-agnostic issue number>",
      "status": "<frontmatter status>",
      "category": "<frontmatter category>",
      "type": "<frontmatter type>",
      "blocked_by": ["<feature>/NN", ...],
      "eligible": <bool>,
      "parse_error": "<short diagnostic>"
    }
  ]
}
```

`eligible` is `true` iff `status == "ready-for-agent"` **and** `type == "AFK"` **and** every blocker is an in-feature issue with `status == "done"`. Anything else (HITL, unmet blockers, cross-feature blockers the binding can't verify, malformed frontmatter) yields `eligible: false`.

`parse_error` is emitted only on issues whose frontmatter failed to parse — missing closing `---`, non-`key: value` lines, etc. The script does not exit non-zero just because one issue is malformed; the malformed entry appears in `issues[]` with `parse_error` set and `eligible: false` so the runner can see it and skip past it.

`nn` is the binding-agnostic issue number. The runner keys abort flags and single-dispatch lookup on `nn` rather than parsing `ref`, because the native ref shape varies by binding (local-markdown: `<feature>/NN`; github-issues: `#N`). `nn` is the stable numeric handle; the runner resolves it back to the binding-native `ref` in one place.

The runner uses snapshots for two purposes:

- **Selection** — at the start of each iteration the loop iterates the snapshot's `eligible: true` refs in source order and picks the first one that doesn't have an abort flag (see "Abort flags" below). Recomputed every iteration so an issue unblocked mid-run by an earlier success becomes selectable without restarting. The pure-logic `next_eligible_ref` helper exposes the "first eligible ref" half of this selection for the bats suite (`first(.issues[] | select(.eligible == true) | .ref)`); the runtime path uses the same `select(.eligible == true)` predicate but streams the matching refs (drops the `first(...)` wrapper) so it can iterate and skip flagged refs in turn. A **Blocked retry** — an AFK issue at `in-review` with a Blocked marker (see "Blocked steps" below) that has not already ended Blocked in this run — is selectable in the same source-order pass, and re-runs its walk from the blocked step instead of dispatching `/implement`. Drain mode's per-feature queue check counts Blocked retries the same way, and single-dispatch accepts a named ref that is a Blocked retry.
- **Outcome classification** — pre-dispatch and post-dispatch snapshots feed the classifier (`classify_outcome` for implement, `classify_item_action` for each post-implement step). The two classifiers treat the dispatch exit code differently:
  - **Implement** — status delta is the source of truth; the exit code is captured to `<NN>.exit` but never reaches the *outcome* classifier (`classify_outcome`). `/implement` has no "non-zero on failure" contract and claude may exit 0 from a session that didn't ship, so the committed `tracker:` flip is the only trustworthy signal. (The exit code does feed the separate *transport-crash* classifier's Rung-2 safety net — a death with no recoverable `result` event — which decides retry-vs-fail, not success-vs-failure.)
  - **Post-implement step** — the post-item status and exit code together drive the per-item action. A step prompt is expected to "exit non-zero if you can't classify; don't record a half-baked result" (the review-and-gate prompt contracts exactly this), so a nonzero exit short-circuits to `fail` regardless of the status delta. See the truth tables below.

Snapshots are taken against the runner-checkout's **HEAD** (i.e. committed state), not the working tree. Fast-forward propagation only lands committed history on the host, so an apparent status flip living only in the working tree (because `/implement` skipped its `tracker:` commit) would never reach the host. Reading from HEAD makes the classifier's verdict match what actually propagates.

The local-markdown binding's implementation is a shell script that globs `.features/<feature>/issues/*.md`, parses YAML frontmatter, and emits the JSON. A future binding (e.g., GitHub Issues) replaces this script; the contract is unchanged.

### Runner-checkout — `.runner-state/checkout/`

A separate `git clone` of the host repo (not a worktree, not a `--reference` clone). Reasons:

- The sandbox mounts only this checkout. The dispatched container — running with bypass permissions — has no path to the host's real `.git/`.
- A self-contained object store survives in-container `git repack`/`git gc` operations without corrupting alternates back to the host.
- Pre-flight syncs it before each dispatch (`fetch + checkout + reset --hard + clean -fd`), so prior interrupted state can't leak forward. The sync target comes from the pure `select_sync_base <remote-rel> <parking-rel> [<remote-vs-parking>]`, which weighs the Shared remote's branch and the parking ref against host's branch and returns `remote-branch`, `host-branch` or `parking-ref`: the most advanced ref the others are ancestors of wins. The parking-ref tip wins when it is strictly ahead of host's branch (or has diverged from it) and the remote branch is not strictly ahead of it — so successive on-branch dispatches chain linearly on prior runner output rather than re-forking from a stale host tip. The Shared remote's branch wins when it is strictly ahead of host's branch and of the parking ref, so a feature begun on another machine continues from its published tip, including on a machine whose host repo never had the branch. When the remote branch and the parking ref have diverged from each other, the parking ref wins and the next publish parks the feature (`publish-parked`), so pushed work is never discarded silently. Host's branch tip is the target otherwise. Before choosing, the host repo reads `<shared-remote>/<branch>` (`ls-remote`, then `fetch` into `refs/remotes/<shared-remote>/<branch>`); a Shared remote it cannot reach fails the sync (`skip:fetch-failed` in drain mode), and a host repo without that remote skips it (one-machine behaviour).
- When the branch is missing everywhere — no host branch, no parking ref, none on the Shared remote — the runner creates it from the default branch's current host tip (see the runner README's *Default-branch resolution*) and pushes it to the Shared remote at once, from the host, before the first dispatch (`runner: created <branch> from <default> and pushed it to <remote>/<branch>` in `runner.log`). A failed push fails the sync. In drain mode (and every `--idle` pass) this happens only for a feature with work: the first sync of each feature passes `defer-create`, which leaves the checkout on a detached HEAD at the default branch's tip instead, so the feature's snapshot reads what the new branch would hold; only when that snapshot has an eligible issue or a pending Blocked re-walk is the branch created and pushed. A feature with nothing to dispatch gets no branch, local or remote (#14). `--feature` and `--issue` create it up front.
- Before every sync the runner puts the checkout's `origin` back to the host repo path: re-added if a dispatch removed it, its URL reset if a dispatch rewrote it, any separate push URL cleared. Each repair writes one `runner: runner-checkout origin …` line to `runner.log`; an `origin` that is already right is left alone silently. An agent that rewrote `origin` to push (upstream jervell/formann#96) can no longer halt the next sync with `preflight-abort: runner-checkout`. Every dispatch, `/implement` and each post-implement step, is also told in its appended system prompt that the runner publishes its commits and that it must not push or add, remove or change remotes.

### Judges checkout — `.runner-state/judges/`

A second `git clone` of the host repo, owned by the runner like the runner-checkout, and the source of everything that judges a dispatch: the `.claude/{skills,agents,rules}` the sandbox mounts read-only, and the consumer's post-implement and post-drain manifests and step prompts (`runner/`). The host repo is where the maintainer and their sessions work, so the runner never fast-forwards, stashes or resets it; without a checkout of its own, a runner machine's gates ran whatever reviewers the host repo had when someone last pulled it.

- **Refreshed per pass.** In pre-flight, right after the lock, and with `--idle` before every pass after the first (the points the Runner's Formann is updated), `judges_refresh` (`judges.sh`) fetches `<shared-remote>/<default-branch>` into the host repo's remote-tracking ref, then sets the judges checkout to it exactly: `checkout --detach --force` and `clean -ffdx`. Nobody edits it, so there is nothing to skip — a dirty, off-branch or diverged host repo doesn't matter, and the host repo's HEAD, branches and working tree are untouched.
- **Can't refresh.** A failed fetch (network, unreachable remote), a default branch that doesn't resolve, or a failed clone or checkout leaves the judges at their last commit with a `runner: warning: judges not refreshed: <reason>; keeping them at <sha>` line, and the pass goes on. Before the judges checkout first exists, the judges come from the host repo instead, with the same warning.
- **One machine.** With no Shared remote the judges come from the host repo, as before, and no judges checkout is made.
- **Untracked `.claude/<sub>`.** A subdirectory the judges checkout lacks (gitignored, as in Formann's self-install) is mounted from the host repo. `docs/formann` and `.formann` are Formann's (the binding view and the framework) and stay mounted from the host repo; Formann's own judges come from the Runner's Formann.
- **Record.** `runner.log` names the judges' commit after the Formann line, `runner: judges <sha> (<remote>/<branch>)`, at startup and on every later pass; the claim Note names it beside Formann's.

After a dispatch produces commits, the runner publishes them in three steps — no HEAD, index, or working-tree side effects on host:

```sh
# Step 1 — publish to the per-feature parking ref (runner-owned; force-update).
git -C <host-repo> fetch <runner-checkout> +<branch>:refs/remotes/runner/<branch>

# Step 2 — best-effort fast-forward of host's branch ref (no --update-head-ok).
git -C <host-repo> fetch <runner-checkout> <branch>:<branch>

# Step 3 — fast-forward the Shared remote's feature branch (never --force, never `+`).
git -C <host-repo> push <shared-remote> <parking-ref-tip>:refs/heads/<branch>
```

Before step 1 the runner stamps the dispatch's commits — those on the runner-checkout's branch that the head before the dispatch did not hold — with the trailer `Formann-Issue: <ref>`, the binding-native ref of the issue the dispatch worked on (`#N` under github-issues, `<feature>/NN` under local-markdown). That covers `/implement` and every post-implement step that commits; a propagation that publishes no dispatch's work (the claim Note) stamps nothing. The trailer is added with `git interpret-trailers`; tree, author, author date, committer and committer date are kept, so only the message changes, and the branch is moved to the rewritten tip before anything is published, so the parking ref, the host branch, the Shared remote and the next step's pre-dispatch head all see the same shas. The commits are unpublished at that point, so the rewrite touches nothing anyone else has fetched. A commit that already carries the trailer for this ref keeps its message (and its sha, unless a parent was rewritten). A commit carrying another issue's `Formann-Issue` is never overwritten: the propagation fails (`propagation-error`), naming both refs, and nothing is published; the commits stay in the runner-checkout.

Step 1 is the runner's authoritative chain for `<branch>` and always advances on a successful dispatch; failure of step 1 is a true propagation error. Step 2 is best-effort: git's own refusal — host is on the target branch (HEAD-on-target) or the update isn't a fast-forward — yields a `parked-only` outcome rather than a halt. Either step-2 outcome is recorded as success: the commit is reachable on host either way.

If step 2 refuses, the maintainer pulls the runner's chain explicitly: `git pull runner <branch>`. The parking ref persists on host across dispatches independent of what the runner-checkout does, so a parked commit is durable until the next dispatch supersedes it. Successive parked-only dispatches chain linearly because the pre-dispatch sync (see "Runner-checkout" above) targets the parking-ref tip whenever it is strictly ahead of host's branch.

Step 3 publishes to the **Shared remote** (ADR-0011): the host repo's remote named by `RUNNER_SHARED_REMOTE` (default `origin`), pushed with the host's credentials — the sandbox never sees them. It runs on every propagation, so the implement commit is on `<shared-remote>/<branch>` before the first post-implement step starts, and every step can fetch it by ref. Its outcome is the dispatch's publish state, the first word of the `propagation` column in `SUMMARY.md` and of the per-dispatch progress line:

- **`published → <remote>/<branch>`** — the push fast-forwarded the Shared remote's branch (or created it).
- **`parked → runner/<branch>`** — the push was refused because the remote branch has commits the runner lacks, or failed for another reason (auth, network; git's stderr goes to `runner.log`). The remote branch is left untouched; the work is on the parking ref. The runner does not start the remaining post-implement steps for that issue and stops on that feature (`publish-parked`); in drain mode the feature's section reads `parked` and the drain continues with the next feature. Reconcile by hand (pull the parking ref, merge or rebase onto the remote branch, push); the next run picks the feature up again.
- **`local-only (<step-2 outcome>)`** — the host repo has no remote of that name: step 3 is skipped and the one-machine behaviour is unchanged, e.g. `local-only (propagated → host)` or `local-only (parked → runner/<branch>)`.

**Stale-parking-ref sweep.** Once per runner invocation, during pre-flight — after the runner-checkout clone-existence check (the sweep reads the checkout) and before the runner-checkout branch-sync — the runner sweeps `refs/remotes/runner/*` on host. That placement is load-bearing: the sweep deletes the runner-checkout's source branch, which may be the branch its HEAD points at, leaving HEAD unborn. The branch-sync must observe post-sweep state so its unborn-HEAD recovery heals the checkout in the same invocation, before the first snapshot reads `HEAD`. For each parking ref, it asks git which other refs contain the parking ref's tip commit (`git for-each-ref --contains <tip>`). If another ref (any ref except the parking ref itself and `refs/remotes/runner/HEAD`) contains the tip, **and** the runner-checkout's `refs/heads/<slug>` tip is similarly reachable from a host ref (when the source branch is present), both deletions happen: the runner-checkout's source branch first, then the host parking ref. Source-first order closes a race where an interleaved `git fetch runner` would restore the host ref from the surviving source. If either reachability check fails, the slug is left untouched and self-cleans on the next successful propagate. If the source-side delete itself fails (lock contention, permissions), the host parking ref is also kept — proceeding alone would reintroduce the original cluttering bug. The sweep is safe-by-construction: deletion only happens when reachability through another ref is proven AND the deletion on the other side succeeded (or wasn't needed). `refs/remotes/runner/HEAD` (the symbolic ref git creates for the runner remote) is never treated as a parking ref and is unconditionally skipped. A parking ref with an unreadable tip is skipped with a warning in `runner.log`; the sweep continues and exits 0. Each deletion is logged with the deleted ref and the witnessing ref. When at least one ref is swept, `SUMMARY.md` gains a `## Swept parking refs` section; when no refs are swept the section is absent. A feature whose parking ref was swept dispatches normally in the very same run — `ensure_runner_checkout_on_branch` sees an absent parking ref, syncs from the host branch tip, and the first successful propagation recreates the parking ref.

The runner never pushes to a remote.

### Which commits are an issue's — `framework/runner/issue-commits`

A Consumer's steps (evidence, review gates) ask `.formann/runner/issue-commits <ref>` for the issue's commits instead of searching commit messages, which finds nothing in a project whose commit style leaves the ref out. Run from the checkout's root, on the host or inside the sandbox, it prints the full shas of the issue's commits on HEAD, oldest first, one per line, leaving out commits reachable from the default branch and merge commits (as `git log --no-merges`: a step diffs each listed commit on its own). A commit is the issue's when the first of these matches:

1. it carries a `Formann-Issue` trailer (the stamp above): the trailer decides alone, the commit is the issue's when it names `<ref>`;
2. its message mentions `<ref>` — the binding's commit-message convention, for commits made before the runner stamped them (on the feature branch `#NN` stands for `<feature>/NN`);
3. the issue is its feature's only issue (a standalone work item, the parent of its own feature): every commit on the branch since it left the default branch.

The feature is HEAD's branch; its issues come from the binding's `tracker-snapshot`. The default branch is resolved as the runner resolves it (`runner_default_branch` in `lib.sh`); inside the sandbox the runner passes `RUNNER_DEFAULT_BRANCH` and keeps the runner-checkout's `origin/<default>` at the host's default branch at every sync. Exit 0 (possibly no output), 2 on a usage error, 3 when it cannot tell (the default branch, HEAD's branch or the tracker can't be read).

### Per-feature mvn cache — `framework/runner/ensure-mvn-cache.sh`

Each feature gets its own Docker volume (`runner-mvn-cache-<slug>`) so a slow, dependency-heavy first build doesn't pay full price every dispatch. The volume is created on first use (and `chown -R 1000:1000` is applied so the non-root container can write it) and idempotent thereafter. It mounts at `/home/runner/.m2` inside the container.

### OAuth token — `framework/runner/retrieve-token.sh`

The dispatched `claude` CLI needs a long-lived OAuth token. The runner retrieves it from macOS Keychain (or libsecret/keyctl on Linux) via the vendored `retrieve-secret.sh`, captures it into a shell variable, passes it to `docker run --env-file <(printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$TOKEN")` (bash process substitution — kernel pipe, no on-disk temp file), and never writes it anywhere else. This keeps the token out of `docker run`'s argv; the only residual exposure is the bash `$TOKEN` variable in the runner's own process environment (`/proc/<runner-pid>/environ`), readable only by the same UID for the dispatch window. Pre-flight aborts if retrieval fails.

One-time token setup (per OS) lives in [`runner/README.md`](runner/README.md#oauth-token).

## The outer drain loop

In drain mode (bare invocation), the runner sits an additional loop above the per-issue dispatch loop. The outer loop walks every feature returned by `tracker-snapshot --list` (the discovery output, persisted to `<run-dir>/discovery.json` for forensics) in source order and decides per feature whether to drain or skip:

1. **Top-of-iteration check** — Ctrl-C arrived? Stop with reason `interrupted`.
2. **Pick next feature** — `next_eligible_feature` returns the first discovery slug not yet considered in this run, or empty when discovery is exhausted.
3. **Per-feature gate cascade** — `drain_one_feature` runs the side-effecting helpers in short-circuit order and records `drain` or `skip:<reason>` at the first failing step (priority: `fetch-failed` → `feature-snapshot-failed` → `queue-empty` → `drain`). Missing host branches are no longer a gate signal — `ensure_runner_checkout_on_branch` lazily creates the runner-checkout branch from the default branch's current host tip, fetched at sync time, when no ref exists yet; in drain mode it defers that creation (and its push to the Shared remote) until after the `queue-empty` gate passes, so a skipped feature gets no branch. The default branch is resolved deliberately by `resolve_default_branch` (precedence: the `RUNNER_DEFAULT_BRANCH` override, then the host's own `refs/remotes/origin/HEAD`, then `refs/heads/main`/`refs/heads/master` on host; loud failure naming the knob otherwise) — never from the host's currently-checked-out branch or the runner-checkout's clone-time `origin/HEAD`, both accidents of timing.
   - **`skip:fetch-failed`** — `ensure_runner_checkout_on_branch <feature>` failed to sync the runner-checkout to this feature's tip (git error, transient I/O, permissions). Recorded and run continues.
   - **`feature-snapshot-failed`** — `tracker-snapshot <slug>` exited non-zero or returned unparseable output for this feature. Distinct from the run-level `discovery-failed` (which catches the same issue at run start). One feature's snapshot crash does **not** abort the run — other features still drain.
   - **`skip:queue-empty`** — the feature snapshot has no eligible non-aborted AFK refs. Every snapshot's `eligible: true` ref carries an abort flag, or there are no eligible refs in the first place. The feature shows up in SUMMARY as "considered, nothing to do".
   - **`drain`** — proceeds to the per-issue dispatch loop (next section).
4. **mvn-cache (lazy)** — the per-feature Docker volume is created after the queue check passes and before per-issue dispatch starts, not at run start. Features the runner skips don't materialise a cache volume. A cache-materialisation failure here records `skip:fetch-failed` (with an `(mvn-cache)` qualifier in the log line) and the run continues.
5. **Per-issue dispatch** — the per-issue loop body runs against this feature, scoped to its branch in the runner-checkout. A snapshot crash mid-feature surfaces as the feature outcome `feature-snapshot-failed` and the outer loop continues.
6. **Record feature outcome** — `drained`, `skipped: <reason>`, or `feature-snapshot-failed` is recorded for SUMMARY.md.
7. **Next iteration** — back to step 1.

Run-level stop reasons in drain mode:

- **`completed`** — every discovery slug considered. The bare-invocation analogue of single-feature mode's `queue-empty`.
- **`interrupted`** — Ctrl-C during the outer loop. The in-flight container received SIGTERM via the per-dispatch signal trap; the outer loop bails before the next feature.
- **`discovery-failed`** — `tracker-snapshot --list` exited non-zero or returned unparseable JSON. Pre-flight invariant; the loop never starts.

Narrowed modes (`--feature`, `--issue`) use the stop-reason vocabulary enumerated in the "Narrowed modes" section below — they do not produce drain-mode reasons.

## The dispatch loop

One iteration, end to end:

1. **Top-of-iteration check** — Ctrl-C arrived during the previous dispatch? Exit immediately.
2. **Snapshot + select** — `tracker-snapshot <feature>` against the runner-checkout's HEAD. The loop iterates the snapshot's `eligible: true` refs in source order and picks the first one without an abort flag. If none remain, stop with reason `queue-empty`.
3. **Re-sync runner-checkout** — `fetch + checkout + reset --hard + clean -fd` to the tip `select_sync_base` picks (see "Runner-checkout" above): the Shared remote's branch when it is strictly ahead of host's branch and the parking ref, else the parking-ref tip if it's strictly ahead of host's branch (or diverged from it), otherwise host's branch tip. `reset --hard` scrubs tracked changes; `clean -fd` removes untracked files and directories (e.g., kernel core dumps the container may drop into `/repo`, stray writes from a confused dispatch). Together they leave no residue from a prior failed dispatch.
4. **Implement dispatch** — capture the runner-checkout's HEAD, then run `claude -p "/implement <ref>" --output-format stream-json --verbose --dangerously-skip-permissions` (with `--model <id>` appended when `--model` was passed to the runner) in a fresh sandbox container (no PTY). The dispatch's stdout (the streamed structured-event trace) is captured to `<run-dir>/<NN>.stdout.jsonl` and its stderr to `<NN>.stderr.log`; the agent's closing message is extracted from the terminal `result` event into `<NN>.summary.md`, and the exit code to `<NN>.exit`. Capture HEAD again afterwards.
5. **Classify implement** — pre/post snapshots feed `classify_outcome`. `success` requires status to flip from `ready-for-agent` to `in-review` or `done`.
6. **Propagate (any committed runner-checkout change)** — if the runner-checkout's HEAD advanced during the dispatch (the runner produced commits), publish them to the per-feature parking ref on host (`refs/remotes/runner/<branch>`, force-updated), then attempt a best-effort fast-forward of host's branch ref (no `--update-head-ok`). The propagation gate is the commit delta, not the classifier verdict. Under local-markdown, a `/implement` bail commits an explanatory `tracker:` comment without flipping status; that commit must reach the parking ref before the next iteration's sync moves on. Under GitHub Issues, a bail makes an API call that produces no commit — propagation is a no-op, which is correct. A genuine technical failure (container died before any tracker write) leaves HEAD unchanged and the runner skips propagation. Git's refusal of the host fast-forward (HEAD-on-target or non-ff) is an expected `parked-only` outcome and the iteration is recorded as success; only the parking-ref publish failing — a rare runner bug — records FAIL. If the classifier verdict is `failure` (independent of whether propagation ran), iteration also ends here with `FAIL`.
7. **Post-implement walk** — every successful AFK implement proceeds to the manifest walk (`walk_post_implement_steps`). Both run modes refuse non-AFK refs before reaching this point (loop via the snapshot's `eligible` filter, single-dispatch via the same flag in `run_single`), so `dispatch_one` never sees a non-AFK ref. The walk iterates the resolved manifest items in order; for each item:
   - **Dispatch the step** — `claude -p "<step-prompt>\n<ref>" --output-format stream-json --verbose --dangerously-skip-permissions` (with `--model <id>` appended when `--model` was passed to the runner) in a fresh sandbox container (no PTY). Captured to the same per-dispatch artifact set as the implement stage: `<NN>-<step>-<label>.stdout.jsonl` (event stream), `.stderr.log` (diagnostics), `.summary.md` (extracted closing message).
   - **Snapshot + classify** — the post-item status, the dispatch exit code and, when the step's closing line is `BLOCKED: <dependency>`, its Blocked pass count feed `classify_item_action`, which returns one of `stop-success`, `continue`, `fail`, `terminate-run`, `blocked`, or `left-for-human`.
   - **Propagate** — same publish-then-fast-forward sequence as step 6, gated on the runner-checkout HEAD delta across the step dispatch. Under local-markdown a step's `tracker:` commit advances HEAD and this fires; under github-issues the step's API-only mutations leave HEAD unchanged and this is a no-op.
   - **React** — `stop-success` (a terminal status like `done`) records `done` and ends the walk; `continue` (still `in-review`) advances to the next item, and its progress line reads `in-review` — or `left-for-human` when it was the last item, matching the combined outcome; `fail` records `gate-failed` (or `review-aborted` on a transport crash), writes an abort flag, and ends the walk; `terminate-run` (issue pushed back to `ready-for-agent`) records `halt → runaway` and halts the whole run; `blocked` records `blocked (<dependency>)`, ends the walk without touching the issue's state or writing an abort flag, and the run moves on to the next eligible issue; `left-for-human` (the third Blocked pass) records `left-for-human (blocked: <dependency>)`, also without an abort flag. When the items are exhausted with the issue still at `in-review`, the walk records `left-for-human` (no abort flag).

The default manifest is a single `review` step running the review-and-gate prompt, so the common case is observationally identical to a one-shot gate: implement, then one review-and-gate dispatch ending in `done` or `left-for-human`.

Per-issue failures don't stop the queue — they're logged, the runner moves to the next eligible issue. The failed `/implement` already posts its own comment on the issue; the runner adds nothing beyond the abort flag written on stuck failures (see "Failure handling" below).

## Implement dispatch

The implement dispatch is a regular `/implement` invocation, just spawned non-interactively inside the sandbox. It reads the issue, the agent brief, and the rest of the project context exactly as a maintainer-driven `/implement` would. On success it lands the work and the in-review summary comment, moving the issue to `in-review`. The realization is binding-specific: under local-markdown the status flip and comment land as a `tracker:` commit; under GitHub Issues they land as API calls with no resulting commit in the runner-checkout.

The runner makes no assumptions about *how* the dispatch ships the work. It asks the binding via snapshot whether the status flipped — that's it.

## The post-implement walk

After a successful AFK implement, the runner walks the **post-implement manifest** — a Consumer-owned list at `<consumer>/runner/manifest.md`, resolved once at pre-flight (invariant 4b) into ordered `<label><TAB><step-path>` items and held in `RESOLVED_MANIFEST`. Each manifest line is a step path resolved against the consumer root (`runner/`) first, then the framework root (`framework/runner/steps/`); consumer files shadow framework steps of the same relative path. The step label is the filename without `.md`. A `*.md` entry is a **prompt step**, handed to `claude -p`; any other entry is a **command step**, an executable run in place of `claude -p` with the issue ref as `$1`, `RUNNER_ISSUE` and `RUNNER_FEATURE` set and no Claude token, never retried, its outcome judged by the same rules from its exit code and the last line of its stdout (see `runner/README.md`, "Post-implement walk"). An entry that is neither is refused at pre-flight. The walk dispatches each step in its own fresh sandbox container, classifies the post-step snapshot with `classify_item_action`, propagates any committed work, and reacts — stopping on a terminal status, advancing on `in-review`, failing on a step error, or halting the run if a step pushes the issue back to `ready-for-agent`. An empty manifest is valid: the implement-only run records `left-for-human` immediately. A walk that ends `left-for-human` (the manifest ran out, or a step stayed Blocked to the pass limit) and whose work reached the Shared remote runs the consumer's optional **Hand-over** (`runner/hand-over`) on the host, and posts the link it prints as a `Hand-over` comment on the issue through the binding's `comment-on-issue`; it never changes the outcome (see `runner/README.md`, "Hand-over").

The default manifest ships a single step: `review-and-gate.md`.

### The default review-and-gate step

The review-and-gate prompt at `framework/runner/steps/review-and-gate.md` instructs `claude` to:

1. Read the issue file in full.
2. Spawn the `review-issue` agent (via the `Agent` tool) for an independent review of the just-shipped commits.
3. Spawn the `review-claims` agent for an independent claims review: one verdict per automated acceptance criterion, judged from the proof the Evidence block points to (never the code). Not shown is `🔴 Critical`, weakly shown `🟡 Important`.
4. Classify both agents' findings by highest severity — anything at `🔴 Critical` (or equivalent) → `blocked`; `🟡 Important` or below or no findings → `clean`.
5. Comment with Review (AFK gate) on the issue, with the review-issue agent's findings verbatim (including its Verification summary), then the review-claims agent's under a `## Claims review` heading, and the AI-generated disclaimer.
6. **On `clean` only**, set the state to `done`.
7. Record the outcome via BINDING.md verbs: "set the state to `done`" (clean only) and "comment with `Review (AFK gate)`". Under local-markdown this lands as a `tracker:` commit (the binding fixes only the `tracker:` prefix; the rest of the subject is the agent's phrasing); under GitHub Issues it is one or two API calls with no resulting commit.
8. Emit both agents' output verbatim on stdout (the claims review under its heading), followed by a `verdict: clean|blocked` line.

Where a project's evidence lives is the Consumer's to say. The default step points `review-claims` at the Evidence block's own pointers; a Consumer whose evidence lives elsewhere (a comment another step posts, a directory, a URL) shadows `review-and-gate.md` or `review.md` with its own prompt that tells the agent where to look, and a delta gate passes it "only these criteria" to re-judge what an earlier round found not or weakly shown. The agent file itself names no project.

The runner classifies each step's outcome from the post-step snapshot and the dispatch exit code (`classify_item_action`) — it does not parse the verdict line. The one line of a step's result the runner does read is a closing `BLOCKED: <dependency>` (see "Blocked steps" below). The verdict line exists for the human reading the step's artifacts (`<NN>-<step>-<label>.summary.md` for the skim, `.stdout.jsonl` for the full trace) after the fact.

Why a separate dispatch (not a slash command, not part of `/implement`)? Independence. The same `claude` session that just shipped the work would have a strong continuity bias toward declaring it good. A fresh session, with no implementation context, reading only the committed state, exercises closer-to-cold-eyes judgment. The Docker isolation makes "fresh session" cheap.

### Building-block steps

For workflows the fused `review-and-gate` step can't express, the framework ships four single-purpose **building-block steps** in `framework/runner/steps/` a Consumer composes into a custom manifest:

- **`review.md`** — spawns the `review-issue` and `review-claims` agents and posts the severity-tagged findings comment, the claims review under its own `## Claims review` heading. Changes no issue state.
- **`gate.md`** — reads the **latest** findings comment, every section of it, and thresholds on `🔴 Critical`: promotes to `done` only when none are present, otherwise leaves the issue at `in-review`. Runs no review of its own.
- **`fix.md`** — reads the latest findings comment and produces commits. Posts no comment and changes no issue state.
- **`find-and-fix.md`** — runs `/code-review --fix` over the issue's change-set, commits the fixes, and posts a `Note` describing them. Changes no issue state. Soft-fails: a pass that finds nothing or cannot run leaves the issue at `in-review` for the next step rather than blocking it. Unlike `fix.md` (which reacts to a prior findings comment), it finds the bugs itself and leaves a record.

`review.md` and `gate.md` split the fused default along its single seam: `review-and-gate.md` reviews *and* decides in one dispatch, whereas the pair lets a Consumer swap in their own review (or their own gate) on either side. The handoff is the **review↔gate contract** — because the two steps are separate dispatches sharing no stdout or filesystem, the gate keys on the severity markers (`🔴 Critical` / `🟡 Important` / `🟢 Minor`) carried in the latest findings comment on the tracker, not on a fixed heading. Any review that emits that convention interoperates with the framework `gate`; a custom review that cannot ships its own gate.

Three compositions follow:

- **`[review.md]`** — review-without-gate: findings are posted, the issue stays at `in-review` for the maintainer.
- **`[review.md, gate.md]`** — reproduces the default's promote-on-clean decision while letting the review half be replaced.
- **`[find-and-fix.md, review-and-gate.md]`** — fix obvious bugs automatically, then gate: the pre-cleanup pass commits high-confidence fixes and notes them, and the gate reviews the combined result.
- **`[review-and-gate.md, fix.md, review-and-gate.md, …]`** — an unrolled iterate loop. The walk early-exits the moment a gate reaches `done`, because loop control reads the snapshot status (terminal → stop) and never the dispatch output — a clean gate spends no further dispatches.

GLOSSARY.md (*Building-block step*, *Review↔gate contract*) holds the term definitions.

## The post-drain phase

When every issue of a feature is `done` or `wontfix`, the runner that holds the feature's Claim runs the **post-drain phase** (`post-drain.sh`): host-side steps named in the Consumer's optional `runner/post-drain.md`. They are for end-of-feature work that needs the host's credentials — reviewing the whole branch, opening a pull request — and so can never run in the sandbox. How the phase ended is recorded as a **Post-drain mark** on the Shared remote (`post-drain-marks.sh`, ADR-0013).

- **Manifest.** Same line format as the post-implement manifest. The file is read from the Consumer's `runner/` first, then the framework root; the framework ships none, so a Consumer without one has no post-drain steps and the runner behaves as before. Entries resolve against `runner/` first, then `framework/runner/steps/`, and are validated at pre-flight (invariant 4c) into `RESOLVED_POST_DRAIN`.
- **Due rule.** `post_drain_due <snapshot> <ok-mark> <failed-mark> <tip>` → `due` | `not-due`, pure (no I/O). `due` when the feature has a tip (the head of its branch on the Shared remote), its snapshot lists at least one issue, every issue is `done` or `wontfix`, and neither mark is at the tip. Whether the pass dispatched is not an input.
- **When.** After the feature's per-issue loop (drain mode and `--feature`) stops with `queue-empty` and the due rule says `due`, re-read at that moment. A drain pass walks, besides the features with an eligible issue or a pending Blocked re-walk, every other discovered feature whose tip carries neither mark (`post_drain_candidates`: tips and marks of all features from one `git ls-remote` of the Shared remote, heads plus `refs/formann/post-drain*`, so only these are snapshotted). `drain_one_feature` claims a candidate with nothing to dispatch when it is due — as before a first dispatch — runs the phase and releases the claim. Any other loop stop (interrupt, parked, taken over, snapshot or fetch failure) skips it. `--issue` never runs it.
- **On the host.** Each step runs in the Consumer root with the host's environment and stdin from `/dev/null`. A `.md` entry is a prompt: `claude -p "<prompt>\n<feature>" --output-format stream-json` on the host (`RUNNER_HOST_CLAUDE` names the binary; `--model` applies). Any other entry is a command, executed with the feature slug as `$1` and in `RUNNER_FEATURE`; it must be executable.
- **Claim.** The claim is heart-beaten before every step and released after the phase (by `drain_one_feature` / `run_claimed_loop`, as for every drain). A claim lost to another runner stops the phase before its next step.
- **Outcome.** `ok` (exit 0); `blocked (<dependency>)` when a clean step's last non-blank line (a prompt's result text, a command's stdout) is `BLOCKED: <dependency>`; `failed (exit N)` otherwise, including a prompt whose stream has no clean `result` event. The phase stops at the first step that does not end `ok`. Dispatches are never undone.
- **Marks.** `refs/formann/post-drained/<feature>` (ok) and `refs/formann/post-drain-failed/<feature>` (failed), each pointing at the feature-branch commit it records. `post-drain-marks.sh` is the only writer: `post_drain_marks read <feature>` → both shas; `post_drain_marks set ok|failed <feature> <tip>` is a lease push on what the last read saw, never forced; a refused lease (another writer moved the ref) is reported (`lease-refused`) and the other writer's value stands. Without a Shared remote the marks are local refs of the same names in the host repo (written with a `git update-ref` lease), and the tip is the host's `refs/heads/<feature>`, or the parking ref without one. Read them with `git ls-remote <remote> 'refs/formann/post-drain*'`; delete one with `git push <remote> :<ref>`.
- **How the phase ends.**
  - Every step `ok`: the ok mark at the tip as it stands when the phase ends (a step may have pushed commits).
  - A step `failed`: a `Note` on the feature's parent (`comment-on-feature`) naming the step, its outcome, the tip it ran at and the log path, then the failed mark at the tip. No local abort flag.
  - A step `blocked`: a `Blocked` comment on the feature's parent naming the step and the dependency; no mark, so the next pass runs the phase again. The parent's Blocked count is read with the binding's `blocked-passes` on the ref `comment-on-feature` printed; the third consecutive Blocked pass is treated as failed — Note, then failed mark.
  - Interrupted, or the claim lost: nothing is recorded.

  **Comments before marks.** Every tracker comment the phase posts comes before its mark, and the mark is set at the tip as it stands after them. Under a binding whose comments are commits on the feature branch (local-markdown), a comment moves the tip, so a mark set before it would not be at the tip and the feature would be due again on the next pass.

  **Consecutive Blocked passes.** `blocked-passes` counts the parent's `Blocked` comments since its latest `Post-drain` comment. When the phase ends `ok` or `failed` and that count is not a multiple of 3 (0 included, so a phase that was never Blocked posts nothing), the runner first posts a `Post-drain` comment on the parent (`post_drain_reset_blocked_passes`), so the next Blocked pass counts from 1; a count at a multiple of 3 has just ended in a failure. A new commit between Blocked passes does not reset the count: under local-markdown every Blocked comment is itself a commit on the branch, so a reset on any tip move would never reach three.

  A feature at either mark is `not-due` until its tip moves or the mark is deleted.
- **Restart, never resume.** The phase always starts at its first manifest step at the current tip. No local Blocked marker or run folder chooses a start step (a `.runner-state/blocked/<feature>/post-drain` left by an older runner is ignored). **Every post-drain step must be idempotent**: a restart re-runs steps that already succeeded on an earlier attempt, so a step must not re-file findings, open a second pull request, or redo work the tip already carries.
- **Known gap.** A single-issue feature whose parent the AFK gate closed drops out of `tracker-snapshot --list`; after a restart this path does not find it (the pass that finished its issue still ends it).
- **Output.** Each step has a progress line (`<feature> post-drain:<label> → <outcome>`), logs at `<run-dir>/[<feature>/]post-drain-<NN>-<label>.{stdout.jsonl|stdout.log,stderr.log,summary.md}`, and a row in `SUMMARY.md`'s `## Post-drain` table (`feature | step | outcome | duration | log`). A post-drain outcome never changes the run's stop reason or exit code.

## Outcome classification

Two pure functions in `run-the-queue.sh`. Both take JSON snapshots and return a string verdict.

### `classify_outcome` — implement stage

Inputs: pre-dispatch snapshot, post-dispatch snapshot, ref, and a transport-crash boolean (true when `is_transport_crash` classified the dispatch a transport-class failure from its terminal `result` event plus exit code — HTTP 429/5xx, a connection-layer fault with no HTTP status, or a death with no recoverable result event and a nonzero exit; see [`runner/README.md`](runner/README.md)). A 429 accompanied by a rejected `rate_limit_event` is the separate window-exhausted class, handled by the window-retry wrapper before the transport machinery sees it (ADR-0010 amendment, issue #75).

| Pre status         | Post status     | Verdict                                                          |
| ------------------ | --------------- | --------------------------------------------------------------- |
| `ready-for-agent`  | `in-review`     | `success`                                                       |
| `ready-for-agent`  | `done`          | `success`                                                       |
| `ready-for-agent`  | anything else   | `failure` (`dispatch-aborted` if the dispatch transport-crashed) |
| anything else      | (any)           | `failure`                                                       |

A missing entry in either snapshot counts as "anything else". The pre-status guard catches argument-order swaps and stale snapshots, and fires before the transport-crash check — a pre-status that isn't `ready-for-agent` is always `failure`.

### `classify_item_action` — post-implement step

Inputs: the post-item status, the step's dispatch exit code, and an optional pair — `blocked` (`true` when the step's result ended `BLOCKED: <dependency>`) and `blocked-passes` (the issue's Blocked pass count, this pass included). Two-argument calls behave as `blocked = false`. Unlike the implement classifier it needs no pre-status — the walk only runs after a successful implement, so the issue is already at `in-review`. It returns the *action* the walk takes for that item:

| #  | Guard (evaluated in order)                | Action           |
| -- | ----------------------------------------- | ---------------- |
| 1  | exit code is nonzero                      | `fail`           |
| 2  | blocked and passes < 3                    | `blocked`        |
| 3  | blocked and passes ≥ 3                    | `left-for-human` |
| 4  | post status ∈ {`done`, `wontfix`, absent} | `stop-success`   |
| 5  | post status == `in-review`                | `continue`       |
| 6  | post status == `ready-for-agent`          | `terminate-run`  |
| 7  | post status is anything else              | `fail`           |

Blocked takes precedence over every status-based guard, but not over a nonzero exit: a failed dispatch is a failure whatever its last line says. A missing or non-integer pass count counts as 0.

An **absent** ref (guard 2) is `stop-success`, not a failure: an issue missing from the snapshot (its feature archived during the walk, say) has nothing left to walk. A closed issue, the github-issues work-item parent the gate closes on `done` included, stays in its feature's snapshot as `done` or `wontfix` until the feature is archived. `wontfix` is also terminal — a valid final resolution.

`classify_item_action` itself knows nothing about transport crashes or abort flags — those are `walk_post_implement_steps`' job. The walk maps each action to a combined outcome: `stop-success` → `done` (return 0); `continue` → advance to the next item, or `left-for-human` if it was the last (return 0, no abort flag); `fail` → `gate-failed`, or `review-aborted` when the step subprocess transport-crashed (return 1, abort flag `type: technical` / `type: transport` respectively); `terminate-run` → `halt → runaway`, halting the whole run (return 1, no abort flag — the issue is eligible, not stuck); `blocked` → `blocked (<dependency>)` (return 0, no abort flag, no state change); `left-for-human` → `left-for-human (blocked: <dependency>)` (return 0, no abort flag).

### Blocked steps

A step that cannot reach something it needs from outside the run — a consumer's service, a preview environment — ends **Blocked** instead of reporting a finding or failing. Every framework step prompt carries the contract: post a comment of kind `Blocked` (through "Comment with `<kind>`") naming the dependency and the error, change no state, and end the final message with the line `BLOCKED: <dependency>`. A command step carries the same contract: it posts the `Blocked` comment itself, through the binding's Comment verb on the role surface, and ends its stdout with the line. A command step that prints the line without posting the comment is never counted, so it is retried every pass and never reaches the limit.

The runner reads that line from the step's terminal `result` event (`blocked_dependency`; it must be the last non-blank line), or, for a command step, from the last non-blank line of its stdout (`command_blocked_dependency`). It then reads the issue's **Blocked pass count** from the tracker through the binding's `blocked-passes` script on the role surface (`read_blocked_passes`): the number of `Blocked` comments since the issue's latest `Implementation` comment. A rework posts a new Implementation comment, so it resets the count. Because the count lives on the tracker, a runner on another machine continues it. If the count can't be read the runner logs it and treats the pass as below the limit.

Below three passes the issue keeps its state (`in-review`), no abort flag is written, the walk stops for that issue, and the run moves on to the next eligible issue; the progress line and `SUMMARY.md` show `blocked (<dependency>)`. The next pass — the next run, or with `--idle` the idle loop's next pass — re-runs the walk from the blocked step.

**Retrying.** The walk leaves a **Blocked marker** at `.runner-state/blocked/<feature>/<NN>` (`step:`, `dependency:`, `at:` lines) naming the step. On a later pass, selection picks the issue up while it is still an AFK issue at `in-review` (see "Selection" above) and `retry_blocked_walk` re-runs the walk from that step; earlier steps and `/implement` are not re-run, because `/implement`'s new Implementation comment would reset the count. The progress line reads `<ref> retrying Blocked walk from <step>`, and the run's `<NN>.summary.md` says that `/implement` was not re-run. A Blocked issue is retried once per pass, never twice in the same pass; without `--idle` a run is one pass, so the next pass is the next run. A marker naming a step no longer in the manifest re-runs the whole walk. Any outcome other than `blocked`, and a fresh `/implement`, clears the marker, and selection clears a marker whose issue is no longer at `in-review`. The marker only decides *what* to retry, never the count: the count is always read from the tracker, so a retry continues the passes another runner made. It is not an abort flag and never stops an issue from being dispatched.

At the third pass the issue is left for a human — `left-for-human (blocked: <dependency>)`, no abort flag — with the Blocked comments on its timeline as the reason.

### Combined per-iteration outcome

| Outcome            | Meaning                                                                                      |
| ------------------ | -------------------------------------------------------------------------------------------- |
| `done`             | AFK iteration; a post-implement step drove the issue to a terminal status (`done`/`wontfix`). For the default review-and-gate step, the review found no Critical findings and flipped status to `done`. |
| `left-for-human`   | AFK iteration; the walk ran out of steps with the issue still at `in-review` (e.g. the review step found ≥1 Critical and appended findings as a comment). No abort flag — the maintainer verifies on return. |
| `gate-failed`      | AFK iteration; a post-implement step's dispatch errored or left the issue on an off-mission status. Runner writes a `type: technical` abort flag and continues. |
| `review-aborted`   | AFK iteration; a step subprocess transport-crashed (HTTP 429/5xx, a connection-layer fault, or a death with no recoverable result event) and exhausted its retries. Runner writes a `type: transport` abort flag and continues. |
| `dispatch-aborted` | The implement subprocess transport-crashed and exhausted its retries. Runner writes a `type: transport` abort flag and continues. |
| `window-exhausted` | The dispatch (implement or walk item — the abort flag's `dispatch:` field names the stage) was still usage-window-rejected after its window-waits (see `runner/README.md`, "Window-exhausted retry"). Runner writes a `type: window` abort flag and continues. |
| `in-review`        | AFK iteration interrupted between implement-finish and the start of the post-implement walk — implement landed `in-review`, the interrupt pre-empted the first step, and the iteration is recorded at its implement outcome. |
| `FAIL`             | Implement-stage failure (classifier verdict, container error, or parking-ref publish failure). Runner writes an abort flag where applicable and continues. |
| `halt → runaway`   | A post-implement step drove the issue back to `ready-for-agent` (a misconfigured manifest). The runner halts the entire run immediately. No abort flag — the issue is eligible, not stuck. |
| `blocked (<dependency>)` | AFK iteration (or a Blocked retry); a post-implement step ended `BLOCKED: <dependency>` below three Blocked passes. The issue keeps its state, no abort flag, and the run moves on; a later pass re-runs the walk from the blocked step. |
| `left-for-human (blocked: <dependency>)` | AFK iteration; the third Blocked pass. Left for the maintainer with the Blocked comments as the reason. No abort flag. |

## Pre-flight invariants

Fail-fast checks run before the loop starts. A failure prints `runner: <invariant>: <message>` and exits 2; the EXIT trap still writes a SUMMARY.md naming the invariant.

| #  | Invariant          | Check                                                                                           |
| -- | ------------------ | ----------------------------------------------------------------------------------------------- |
| 0  | `retry-knobs`      | The numeric retry knobs (`RUNNER_TRANSPORT_RETRY_MAX_ATTEMPTS`, `RUNNER_WINDOW_RETRY_FALLBACK_WAIT`, `RUNNER_WINDOW_RETRY_MAX_WAITS`) are whole numbers. |
| 0b | `claim-knobs`      | `RUNNER_CLAIM_HEARTBEAT_SECONDS`, when set, is a whole number above 0 and below `RUNNER_CLAIM_STALE_AFTER`. |
| 1  | `discovery`        | `tracker-snapshot --list` exits 0 and returns a parseable JSON array of feature slugs. Persisted to `<run-dir>/discovery.json` for forensics. |
| 1b | `runner-remote`    | Host's `runner` git remote points at the runner-checkout — registered if absent; aborts if it already exists with a conflicting URL. |
| 2a | `runner-checkout`  | Runner-checkout clone exists or can be cloned. Runs unconditionally (all modes), before the drain/narrowed split. |
| 2b | `runner-checkout`  | Runner-checkout is sync'd to the target branch tip. **Drain mode**: deferred to the per-feature loop. |
| 3  | `docker-daemon`    | `docker info` succeeds.                                                                         |
| 4  | `runner-image`     | The consumer's sandbox image exists and matches `runner/`, else it is built.                    |
| 4b | `manifest`         | `runner/manifest.md` (Consumer-owned) exists and `resolve_manifest` validates every entry's label + step path: a `*.md` prompt or an executable command. |
| 4c | `post-drain-manifest` | When `runner/post-drain.md` exists, `resolve_manifest` validates every entry (see "The post-drain phase"). A missing manifest passes: no post-drain steps. |
| 5  | `mvn-cache`        | Per-feature Docker volume exists (created on first use). **Drain mode**: deferred to the per-feature loop — features the runner skips don't get a cache volume. |
| 6  | `sandbox-network`  | Custom Docker bridge + RFC1918-deny rules in place.                                            |
| 7  | `oauth-token`      | Keychain retrieval succeeds; the token is captured into a shell variable.                      |
| 8  | `no-other-runner`  | Pidfile lock at `.runner-state/lock` not held by a live process. Acquired first within `preflight()`, before every other invariant. |

The runner is independent of the host's current branch and working-tree state — no invariant inspects either. Feature validation (unknown slug) runs as a CLI-input gate after the runner-checkout clone-existence check (2a) and immediately before branch-sync (2b) (`check_feature_eligibility`, **narrowed modes only**); on refusal the runner exits 2 with a `feature-restricted (refused: <reason>)` / `single-dispatch (refused: <reason>)` stop reason, not a `preflight-abort:`. The gate sits before branch-sync so an unknown slug surfaces the AC-mandated refusal instead of an opaque `git fetch origin <slug>` failure.

Drain mode (bare invocation) skips `check_feature_eligibility`, runner-checkout **branch-sync (2b)**, and `mvn-cache` at pre-flight: there's no single target feature to validate up front, and branch-sync / mvn-cache are scoped per-drained-feature inside the outer loop. The runner-checkout clone-existence check (2a) still runs unconditionally — the clone is global; only the per-branch sync is per-feature. `drain_one_feature`'s gate cascade records the analogous skips at iteration time (`skip:fetch-failed`, `feature-snapshot-failed`, `skip:queue-empty`). The remaining global invariants (`discovery`, `runner-remote`, runner-checkout clone-existence, `docker-daemon`, `runner-image`, `manifest`, `sandbox-network`, `oauth-token`, `no-other-runner`) still gate the whole run — they're infrastructure-level concerns, not feature-specific.

Per-run dir creation, log capture, and trap installation happen earlier in `main()` — before `preflight()` runs. A concurrent invocation therefore does mint a per-run dir before its lock acquisition fails, and that dir gets a `preflight-abort: no-other-runner` SUMMARY.md.

## Stop conditions

The runner stops on one of these run-level reasons. Pre-flight-phase stops and loop-phase stops differ because the signal trap is replaced once pre-flight succeeds (so a Ctrl-C during image build behaves differently from a Ctrl-C between dispatches).

### Drain mode (bare invocation)

- **`completed`** — every feature in discovery output considered (replaces single-feature's `queue-empty` at the run level). Normal drain. Exit 0.
- **`interrupted`** — Ctrl-C during the outer loop. The in-flight container, if any, receives SIGTERM; next feature is not started. Exit 0.
- **`propagation-error`** — a parking-ref publish failed inside a feature's dispatch loop. The entire drain halts; no subsequent feature is considered. Exit 1.
- A Shared-remote push refused inside a feature's loop is **not** a run-level stop: that feature's section reads `parked` and the drain moves on to the next feature.
- A feature another runner holds a **Claim** on is skipped before its first dispatch — its section reads `held-by <machine>` — and the drain moves on to the next feature. A stale claim (no heartbeat for `RUNNER_CLAIM_STALE_AFTER` seconds, default thirty minutes) is taken over instead. The holder heart-beats between dispatches and, through a companion process, every `RUNNER_CLAIM_HEARTBEAT_SECONDS` (default a third of stale-after) while a dispatch runs, so a long dispatch never makes a live claim look stale. A feature whose claim another runner took over mid-drain stops after the dispatch in flight — its section reads `taken-over-by <machine>` — and the drain moves on. See *Claims across machines* in the runner README.
- **`paused (preflight)`** — the consumer's Preflight (`runner/preflight`) failed before a walk on some feature. That walk did not start: the runner pushed `refs/formann/paused/<machine>` to the Shared remote, posted a `Paused` comment on the feature's parent, released the Claim, and no later feature is considered. The feature's section reads `paused`. Exit 0. Every later pass on that machine skips as `paused` until the maintainer deletes the ref. See *Pausing a machine, and Preflight* in the runner README.
- **`discovery-failed`** — `tracker-snapshot --list` exited non-zero or returned unparseable JSON. Surfaces as `preflight-abort: discovery` in the existing pre-flight stop family. Exit 2.

### Narrowed modes (`--feature`, `--issue`)

- **`queue-empty`** — no eligible, non-aborted ref remains at the top of an iteration. Normal completion (loop mode). Exit 0.
- **`interrupted`** — Ctrl-C during the dispatch loop. Exit 0.
- **`snapshot-failed`** — `tracker-snapshot` exited non-zero mid-loop (corrupt runner-checkout, jq missing, binding-implementation crash). Exit 1.
- **`propagation-error`** — a parking-ref publish failed during a dispatch. The loop halts. Exit 1.
- **`publish-parked`** — the Shared remote refused a fast-forward (its feature branch has commits the runner lacks), or the push failed. The work is on the parking ref; the loop stops on this feature. Exit 0.
- **`paused (preflight)`** — the consumer's Preflight failed before a walk; the walk did not start, the machine is paused, and the Claim is released (as in drain mode). Exit 0.
- **`held-by <machine>`** (`--feature`) — another runner holds the feature's Claim; nothing is dispatched. `claim-failed` when the claim couldn't be taken. Exit 0.
- **`taken-over-by <machine>`** (`--feature`) — a heartbeat found the feature's Claim taken over by another runner; the loop stopped after the dispatch in flight, leaving the claim to its new holder. Exit 0.

Single-dispatch mode (`--issue <ref>`) reports `single-dispatch (success|failure)`, or `single-dispatch (refused: <reason>)` when the named ref fails the eligibility gate (HITL type, wrong status, unmet blockers, missing from the feature snapshot, `unknown-feature`, or `snapshot-failed` if `tracker-snapshot` itself exited non-zero).

### All modes — pre-flight-phase stops

- **`interrupted-during-preflight`** — Ctrl-C during pre-flight (image build, mvn-cache init, network setup, token retrieval, runner-checkout sync). Handled by a separate trap (`handle_preflight_signal`) installed before `preflight` and replaced by the loop-phase trap once pre-flight succeeds. No dispatches ran; SUMMARY.md's table is empty.
- **`preflight-abort: <invariant>`** — a pre-flight invariant tripped before the loop began. SUMMARY.md replaces the per-issue table with a single line naming the failing invariant.

There is no wall-time cap, no daemon mode, no pause file: a machine is paused only by a pause ref on the Shared remote. The runner is always invoked explicitly and runs to one of the conditions above.

## Per-run output

Every invocation that parses cleanly — including pre-flight aborts — creates `.runner-state/runs/<YYYYMMDD-HHMMSS>/`. Argparse rejects (missing flag values, unknown flags, malformed slugs) `exit 2` before the run dir is created, by design: a malformed invocation isn't a "run", and the stderr message is already self-explanatory.

| File              | Role                                                                                              |
| ----------------- | ------------------------------------------------------------------------------------------------- |
| `runner.log`      | Everything the runner emits to stdout/stderr (tee'd, terminal still gets the live stream).        |
| `discovery.json`  | The JSON array returned by `tracker-snapshot --list`. Written immediately after the `discovery` invariant passes; same lifecycle as `runner.log`. |
| `<NN>.{stdout.jsonl,stderr.log,summary.md}` (narrowed) / `<feature>/<NN>.…` (drain) | Per-issue implement-dispatch artifacts: the streamed structured-event trace, the diagnostics-only stderr, and the readable closing message extracted from the terminal `result` event. Drain mode uses a per-feature subdir so per-issue artifacts don't collide across features that share `<NN>`. |
| `<NN>.exit` / `<feature>/<NN>.exit` | Per-issue implement-dispatch exit code. Same flat / nested layout as the other per-issue artifacts. |
| `<NN>-<step>-<label>.{stdout.jsonl,stderr.log,summary.md}` / `<feature>/<NN>-<step>-<label>.…` | The same per-dispatch artifact set for each post-implement walk step (e.g. `01-01-review.stdout.jsonl`). One set per step that ran; absent for implement-stage failures (the walk never started). |
| `SUMMARY.md`      | End-of-run Markdown summary. Narrowed modes: feature heading + flat per-issue table. Drain mode: `# AFK runner — multi-feature drain` heading + per-feature sections (`## <feature> — drained` with the same nested per-issue table, or `## <feature> — skipped: <reason>` / `## <feature> — feature-snapshot-failed` one-liner). |

Live stdout uses per-stage progress lines. A typical iteration produces four — implement starting/outcome and review starting/outcome:

```
[09:12:45] afk-runner/06 implement → starting
[09:13:27] afk-runner/06 implement → in-review (42s)
[09:13:27] afk-runner/06 review → starting
[09:13:31] afk-runner/06 review → clean → done (4s)
```

Between a stage's two progress lines, a single transient **liveness line** is painted in place on the controlling terminal (directly to `/dev/tty`, so it bypasses the `runner.log` capture and never reaches any saved artifact): `<feature>/<NN> <stage> <elapsed> | <phase> (<time-in-phase>)`. The phase derives from the latest streamed event — the running tool, `thinking`, or `retry <attempt>/<max> (<reason>)` during the CLI's internal transport retries — and repaints every second, so a changing phase with a resetting timer reads as healthy and a frozen phase with a climbing timer reads as stuck. Silently absent on a detached run; cleared (and the renderer reaped, including on Ctrl-C via the interrupt trap) when the dispatch ends. The renderer is a read-only observer of the dispatch's event-stream artifact and can never terminate, delay, or alter a dispatch or its classified outcome. See GLOSSARY.md (*Progress line*, *Liveness line*, *Dispatch phase*) and `runner/README.md`.

When a parking-ref publish fails after a stage, the original outcome line is preserved (so `runner.log` retains the forensic story — the dispatch step itself succeeded; the failure was downstream) and a follow-up `halt → <recorded outcome>` line is emitted so the visible terminal record matches the SUMMARY.md row:

```
[09:13:27] afk-runner/06 implement → in-review (42s)
[09:13:28] afk-runner/06 implement → halt → FAIL (43s)
```

The end-of-run table prints one row per iteration with a single combined-outcome column, followed by a `stop reason: <reason>` line.

## Failure handling and host propagation

Per-issue failures log full output and continue. The failed `/implement` already posts its own comment on the issue describing what went wrong; the runner adds no additional comment. The next iteration re-snapshots and picks the next eligible issue.

### Abort flags

When a dispatch fails and the issue's status is still `ready-for-agent`, the next run (started by the maintainer after returning) would re-pick the same issue and fail again — without bound, across runs. The abort flag prevents that. Whenever a dispatch fails and the issue could be re-selected, the runner writes `.runner-state/aborted/<feature>/<NN>` (plain text, documented fields):

```
type: technical
dispatch: implement
at: 2026-05-07T14:23:11Z
exit: 137
log: .runner-state/runs/20260507-142133/03.stdout.jsonl
```

The `dispatch` field is `implement` for implement-stage failures and the manifest item's label (e.g. `review`) for post-implement step failures. The flag is written in two cases:

1. **Implement classifier `failure` + post-status still eligible** — the genuine "stuck" case. The snapshot's `eligible: true` would re-pick it on the next iteration or next run. A logical bail where `/implement` flipped status to `needs-info` is already ineligible and does not trigger a flag — the status change itself prevents re-dispatch.
2. **`gate-failed` / `review-aborted`** — a post-implement step erred or transport-crashed; the issue is at `in-review` (non-eligible), so the snapshot filter already excludes it. The flag is still written as a unified "what is the runner stuck on" surface.

A parking-ref publish error (rare — a genuine runner bug rather than an expected outcome) records the iteration as FAIL and sets `RUN_STOP_REASON="propagation-error"`, halting the loop. The runner-checkout retains the un-published commits so the operator can recover via `git -C $HOST_REPO fetch $HOST_CHECKOUT +<branch>:refs/remotes/runner/<branch>`. No abort flag is written; once the parking ref is repaired, the next run re-picks the issue through the normal eligibility path. In drain mode, `propagation-error` from any feature's loop halts the entire drain (no subsequent feature is considered).

**Exception — operator-initiated interrupts:** When the operator presses Ctrl-C or sends SIGTERM during an active dispatch, `RUNNER_INTERRUPTED` is set and no abort flag is written. The signal-handling path already records the iteration as failed and stops the loop with stop reason `interrupted` — that is the visible record the maintainer needs. No flag is written; the next run re-dispatches the issue normally.

On repeat failure, the flag is overwritten so it always reflects the most recent abort context.

**Eligibility selection skips flagged refs** — before dispatching, the loop iterates all eligible refs in snapshot order, skipping any with an existing abort flag and emitting a stdout line with the recovery recipe:

```
[09:23:11] runner: skipping aborted afk-runner/05 — rm .runner-state/aborted/afk-runner/05 to resume
```

When the snapshot has no non-aborted eligible refs, the runner stops with `queue-empty` — it doesn't spin.

**Recovery**: `rm .runner-state/aborted/<feature>/<NN>`. The ref reappears in the next eligibility selection. The maintainer typically reviews the abort flag (`cat <path>`) to find the dispatch log (`log:` field), reads what failed, revises the brief or fixes the environment, then removes the flag.

Host propagation is the moment of trust. The runner first publishes the runner-checkout's branch tip to a per-feature parking ref on host (`git fetch <runner-checkout> +<branch>:refs/remotes/runner/<branch>`), then attempts a best-effort fast-forward of host's branch ref (`git fetch <runner-checkout> <branch>:<branch>`, no `--update-head-ok`). Both are pure ref-level operations — no HEAD, index, or working-tree side effects on host, so the maintainer's uncommitted work on any other branch is unaffected. If the step-2 fast-forward refuses — host is on the target branch (HEAD-on-target) or the update isn't a fast-forward — the work is parked on `refs/remotes/runner/<branch>` and the dispatch is recorded as success; the maintainer reconciles by running `git pull runner <branch>`. Step-1 failure (the parking ref could not be advanced) records the dispatch as FAIL; the runner does not write an abort flag for this case. The runner never force-pushes and never rewrites history. Its only push is step 3's fast-forward of the Shared remote's feature branch, from the host (step 3 under "Runner-checkout" above); a consumer without a Shared remote gets no push at all.

**Propagation runs whenever the runner-checkout has committed work, regardless of the classifier's verdict.** Under local-markdown, this makes the host repo a faithful record of every dispatch's tracker output: successful status flips (committed as `tracker: …` commits) and bail comments (also committed) all forward to the host before the next reset. Under GitHub Issues, tracker mutations land as API calls — no commits enter the runner-checkout — so propagation for those dispatches is a no-op, which is correct. A genuine technical failure (container died before any tracker write) leaves the runner-checkout at host's tip regardless of binding; propagation is a no-op for it too. The abort-flag mechanism (`.runner-state/aborted/<feature>/<NN>`) is a runner-internal file independent of binding; it operates the same in both worlds. The classifier's verdict determines whether the iteration is recorded as a success or a failure (driving abort-flag logic); only the propagation decision is independent of the verdict.

**Successive parked dispatches chain linearly on the parking ref.** The next iteration's pre-dispatch sync targets the parking-ref tip (when it's strictly ahead of host's branch), so the new dispatch's commits descend from the prior parked tip and step 1 fast-forwards the parking ref. The `+` force-update on step 1 is the recovery path for divergence after the maintainer pulls and rebases — not part of the steady-state on-branch loop.

## The trust boundary

Bypass mode (`--dangerously-skip-permissions`) is on, but only inside the container. The container has:

- **No access to host filesystem outside `/repo`** — only the runner-checkout is mounted, not the host repo, not `~/.ssh`, not `~/.gitconfig`, not `~/.m2` (project-specific cache instead).
- **No LAN access** — RFC1918-deny rules block the LAN, corporate VPN ranges, in-network deploy targets. Public internet stays open.
- **No persistent state outside the mounted volumes** — token is per-container env var, not in any image layer.
- **No host docker socket** — the container can't spawn sibling containers or escape via Docker.

This is the operational meaning of `AFK` in the lifecycle vocabulary: the maintainer pre-authorized the work to run unsupervised, and the sandbox enforces what "unsupervised" can mean.

The trust boundary is the docker isolation, not per-tool allowlists. A curated allowlist would either be too narrow (legitimate `/implement` work blocked) or so broad that it stops adding safety. Bounding the blast radius at the container is simpler and stronger.

## Why bash, not a slash command

The runner's outer loop is deterministic state-machine work — eligible-issue selection, dispatch, outcome classification, repeat — that bash handles cleanly. LLM judgment is confined to `/implement` itself, dispatched per issue as a subprocess.

A slash-command wrapper would add a layer of indirection: an outer `claude` session sitting idle while inner sessions run. That's neither faster nor more capable, and it consumes a long-lived session whose cache wouldn't help (each inner dispatch has its own context anyway).

The runner *is* a slash command's worth of judgment about how to drive `/implement` repeatedly. Encoding that judgment in bash makes the looping shape explicit, the state observable, and the failure modes recoverable without LLM intervention.

## Where each piece lives

```
framework/
├── lifecycle.md                              ← high-level pipeline + state machine
├── afk-runner.md                             ← this doc
├── afk-runner-flow.md                        ← flowchart-style companion to this doc
├── bindings/
│   └── issue-tracker/
│       └── local-markdown/
│           ├── BINDING.md                    ← role doc (fixed name)
│           ├── README.md                     ← binding doc + tracker-snapshot contract
│           └── tracker-snapshot              ← machine-readable interface
└── runner/
    ├── README.md                             ← operator-facing reference
    ├── NOTES.md                              ← provenance of vendored files
    ├── run-the-queue.sh                      ← orchestrator
    ├── lib.sh                                ← shared constants and helpers
    ├── issue-commits                         ← which commits on HEAD are an issue's
    ├── build-image.sh                        ← idempotent image builder (builds $HOST_REPO/runner/Dockerfile)
    ├── setup-network.sh                      ← bridge + iptables policy
    ├── ensure-mvn-cache.sh                   ← per-feature volume helper
    ├── retrieve-secret.sh                    ← vendored Keychain reader
    ├── retrieve-token.sh                     ← OAuth token wrapper
    ├── review-and-gate.md                    ← default post-implement step prompt
    ├── review.md / gate.md / fix.md / find-and-fix.md   ← building-block step prompts (custom manifests)
    └── tests/                                ← bats suite (pure logic) + smoke fixture

.runner-state/                                ← per-project, gitignored
├── lock                                      ← pidfile lock
├── checkout/                                 ← separate clone of the host repo
├── judges/                                   ← Judges checkout: the default branch's reviewers and step prompts
├── aborted/<feature>/                        ← runner-private abort flags (one per stuck issue)
├── blocked/<feature>/                        ← Blocked markers (which step to retry; never the count)
├── runs/<ts>/                                ← per-run logs and SUMMARY.md
└── smoke-runs/                               ← ephemeral smoke-walk artifacts
```

The framework lives in `framework/`. Per-project state lives in `.runner-state/` (gitignored). When the framework is eventually moved to a single per-machine instance outside any project, adopting projects will symlink into it; until then, `framework/` is in-tree and committable.
