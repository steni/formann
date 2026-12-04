# Formann

The framework that lets a maintainer orchestrate autonomous coding agents on tracked issues. Defines the lifecycle, the role surfaces consumed by skills, and the symlink-based shape that consumer repos take when they adopt it.

## Terms

### Framework structure

**Glossary**:
The single vocabulary file at the consumer's root (`GLOSSARY.md`) that defines the project's canonical terms and redirects legacy aliases to their replacements.
_Avoid_: context, CONTEXT.md, context map, ubiquitous language doc

**Module map**:
A **Consumer**'s one-page structural description of one area of its code — modules, responsibilities, primary flow, structural claims and the checks that hold them — kept as the `README.md` beside that code. Designed in `/to-prd`, landed by `/implement`, drift-checked by the review **Agents**. Contract in `framework/domain.md`.
_Avoid_: "architecture doc", "design doc", "UML"

**Formann**:
The framework as a whole — repo, code, docs.
_Avoid_: "the project", "the system"

**Framework content**:
Everything shippable inside Formann's repo at `framework/` — skills, agents, bindings, runner, lifecycle docs.
_Avoid_: "core", "library"

**Consumer**:
A repo that adopts Formann by installing symlinks into a local Formann checkout. Formann itself dogfoods, so it is its own first **Consumer**.
_Avoid_: "client", "user repo", "target repo"

**`.formann`**:
A gitignored symlink at a **Consumer**'s root pointing at the local Formann checkout. The indirection that keeps the consumer's committed symlink graph portable across machines.
_Avoid_: "the link", "Formann mount"

### Lifecycle

**Feature**:
A slug-named work unit: a slug, a branch, one or more issues, and an optional PRD. Two shapes are equally valid:
- **PRD-bearing** — the feature has a PRD. The standard path through `/grill-with-docs` → `/to-prd` → `/to-issues`.
- **Standalone** (PRD-less) — no PRD. Created conversationally by asking the agent. Can grow into a multi-issue feature without ever needing a PRD.

The slug is the stable identifier across bindings: it names the feature branch and groups the feature's issues under whichever **Binding** the consumer has chosen.
_Avoid_: "feature dir", "mini-feature", "micro-feature"

**Lifecycle**:
The pipeline an idea travels through: inbox → PRD → issues → triage → implement → review → done.

**Skill**:
A Claude Code slash command that advances work along the **Lifecycle** (`/triage`, `/implement`, `/grill-with-docs`, …). Lives at `framework/skills/<name>/`.
_Avoid_: "command", "slash command"

**Agent**:
A Claude Code subagent (e.g., `review-feature`, `review-issue`, `review-claims`) — a single-purpose worker invoked from inside a **Skill**. Lives at `framework/agents/<name>.md`.
_Avoid_: Using "agent" to mean "an autonomous run inside the sandbox" — that's a **Dispatch**.

### Bindings

**Role**:
An abstract interface that **Skills** consume. Today: the **issue-tracker role**, defined by its tracker-operation verbs (see each binding's `BINDING.md` for the canonical list).
_Avoid_: "interface", "contract"

**Binding**:
A concrete implementation of a **Role**. Today: the **local-markdown binding** and the **GitHub-issues binding**, both realizing the **issue-tracker role**. Each **Consumer** picks one **Binding** per **Role**.
_Avoid_: "implementation", "adapter", "plugin"

**Role surface**:
The consumer-side directory (`docs/formann/`) where the chosen **Binding**'s files are exposed via symlinks. **Skills** read paths in the role surface; symlink targets reflect the binding choice.
_Avoid_: "interface directory", "binding mount"

### Runner

**Runner**:
The orchestrator that drains a feature's `ready-for-agent + AFK` queue without maintainer keystrokes. Framework code at `framework/runner/`.

**Dispatch**:
A single autonomous run of `/implement` (or `review-and-gate`) inside a sandbox container, kicked off by the **Runner**. One dispatch per issue step; after a drain, a **Feature dispatch** runs on the feature as a whole.
_Avoid_: "execution", "agent run"

**Feature dispatch**:
A **Dispatch** on a feature's branch as a whole rather than on one issue: one sandboxed `claude` turn in the **Runner-checkout** at the feature's tip, started by a **Post-drain phase** step, whose commits the **Runner** propagates and fast-forwards to the **Shared remote** like any other **Dispatch**'s. The only way agent work is meant to run after a drain (ADR-0012); the runner does not have it yet, and a `.md` post-drain entry still runs on the host.
_Avoid_: "sandbox turn", "branch dispatch"

**Dockerfile**:
Consumer-owned. Lives in the **Consumer** repo (not Formann), because container contents are project-specific (toolchain, build commands). The **Installer** scaffolds an initial one.

**Runner-checkout**:
The separate git clone at `.runner-state/checkout/` that the **Runner** mounts into the sandbox container as `/repo`. Distinct from the **Consumer**'s host repo: the **Dispatch** has no access to the host's `.git/`, working tree, or `~/`. The **Parking ref** is where the **Runner-checkout**'s committed work lands on the host side.
_Avoid_: "runner clone", "sandbox repo"

**Judges checkout**:
The **Runner**'s own git clone at `.runner-state/judges/` of the **Consumer**'s default branch, detached at the **Shared remote**'s tip and set exactly to it before every pass. Everything that judges a **Dispatch** is read from it: the reviewers and hooks the sandbox mounts (`.claude/skills`, `.claude/agents`, `.claude/rules`, `.claude/settings.json`, `.claude/hooks`) and the consumer's manifests and step prompts (`runner/`). The host repo is where people work, so the **Runner** never updates it; a slug branch never changes the reviewers that judge it. With no **Shared remote** the judges come from the host repo. Its commit is logged per pass beside the **Runner's Formann**'s.
_Avoid_: "the host checkout" (that one is the maintainer's), "reviewer checkout"

**Parking ref**:
Per-feature ref (`refs/remotes/runner/<feature>`) in the **Consumer**'s repo where the **Runner** publishes every **Dispatch**'s output. The **Runner**'s authoritative chain for the feature; advances linearly in the steady-state on-branch loop and is force-updated when the maintainer pulls and rebases (the next dispatch's tip is no longer a descendant of the prior parking-ref tip). The maintainer pulls from this ref via `git pull runner <feature>` to bring runner work into the local feature branch.
_Avoid_: "shadow branch", "runner branch"

**Runner remote**:
The local git remote named `runner` in the **Consumer**'s repo, pointing at `.runner-state/checkout/`. Registered lazily on the **Runner**'s first invocation. The **Parking ref**s live under this remote (`refs/remotes/runner/<feature>`).
_Avoid_: "runner clone" (that's the **Runner-checkout** at `.runner-state/checkout/`, a separate concept).

**Shared remote**:
The git remote that every machine working on a **Consumer** fetches from and pushes to (`origin` unless configured otherwise). Together with the tracker, reached only through its canonical verbs, it is the only state two machines share: the **Runner** fast-forwards each **Dispatch**'s commit onto the **Shared remote**'s feature branch, from the host and never from the sandbox, before the **Post-implement phase** runs. A **Consumer** without a **Shared remote** keeps today's one-machine behaviour: the work stays on the **Parking ref**. Independent of the chosen tracker **Binding**.
_Avoid_: "GitHub", "origin" (a hosting service and a default name, not the concept)

**Claim**:
A **Runner**'s exclusive hold on a feature while it drains it, so two machines never drain the same feature. A ref on the **Shared remote** (`refs/formann/claims/<feature>`), taken with an atomic push that succeeds only when no claim exists, refreshed as a heartbeat while the drain runs, and deleted when it ends. A **Claim** without a heartbeat for 30 minutes is stale and may be taken over. Lives in git, not in the tracker, so it is the same under every **Binding**; a tracker comment announcing it is information, never the lock.
_Avoid_: "lock" (the per-machine runner lock is a different, local thing), "assignment"

**Runner identity**:
The GitHub identity (a GitHub App, or a machine user) the **Runner** writes as, never the maintainer's own: tracker writes from the sandbox, the push and the Proof from the host. It holds two tokens, the sandbox's limited to writing issues and reading contents, the host's also allowed to push and write pull requests, so a **Dispatch** cannot publish and the maintainer is notified of, and can approve, what the **Runner** did.
_Avoid_: "bot", "the runner's token" (there are two)

**Auto-merge opt-in**:
The maintainer's decision, taken while grilling a feature or in `/to-prd`, that its Proof may be merged without a person: a ref on the **Shared remote** (`refs/formann/auto-merge/<feature>`) pushed from the maintainer's own session, announced by a Note on the feature issue. It belongs to the parent it was granted for, so a later feature of the same slug does not inherit it. Only the maintainer can grant it once the sandbox runs as the **Runner identity**, which cannot push (ADR-0014; until then a **Dispatch** could push the ref); the branch can only take it away (a protected path changed, a check failed, a claim not shown), and then the Proof waits for a person. A feature without one is never auto-merged.
_Avoid_: "auto-merge label" (a label is something a **Dispatch** could set), "auto-ship" (merging is not releasing)

**Runner's Formann**:
The **Runner**'s own checkout of **Formann**, separate from the one the **Consumer**'s interactive sessions read through `.formann`. At the start of every drain, before taking a **Claim**, the **Runner** fast-forwards it to a configured Formann ref (upstream `main` by default, or a maintainer's integration branch) and refuses to drain if it cannot. Its sha is recorded in the **Claim** and the run's summary, so every run says which Formann built it. An update never changes skills under a live session.
_Avoid_: "the .formann checkout" (that one belongs to the sessions)

**Blocked**:
The outcome of a **Post-implement phase** step that could not run because something outside the run is unreachable (a consumer's service, the tracker, the **Shared remote**). The step posts a `Blocked` comment naming the dependency and the error. It is neither a finding nor an abort: the issue keeps its state, the **Runner** moves on and re-runs the step on its next idle pass, and after three **Blocked** passes the issue is left for a human with those comments as the reason. Like **Window-exhausted**, a cause outside the code that the **Runner** waits out.
_Avoid_: "failed", "Critical" (a **Blocked** step says nothing about the code)

**Post-implement phase**:
The ordered sequence of **Dispatch**es the **Runner** executes after a successful `/implement`. Driven by a **Consumer**-owned manifest (`runner/manifest.md`) resolved at pre-flight; each manifest line is a prompt path resolved against the consumer root (`runner/`) first, then the framework root (`framework/runner/steps/`). The step label is the filename without its `.md` extension. The **Runner** walks the manifest one item at a time: dispatch → propagate → snapshot → classify → react. The default manifest contains exactly one entry (`review-and-gate.md`) running the fused `review-and-gate` prompt, reproducing the original hardcoded gate stage. An issue left at `in-review` after all items are exhausted is recorded as `left-for-human` (no abort flag). A **Dispatch** error in any item writes an abort flag keyed by the item's label.
_Avoid_: "gate stage", "review phase" (those describe specific prompts, not the configurable walk structure)

**Post-drain phase**:
The steps the **Runner** runs once every issue of a feature is `done` or `wontfix`, before it releases the feature's **Claim**: a branch review, opening a pull request. A feature that drains with an issue still open (left for a human, HITL, or behind one) gets no post-drain phase, only a Note on the feature issue naming the issues it waits on, once per tip and set of waiting issues. Named in an optional **Consumer** manifest (`runner/post-drain.md`, same line format as the **Post-implement phase**'s); no manifest means no post-drain steps. A `.md` entry is a prompt run as a **Feature dispatch**; anything else is a **Post-drain command**. No agent ever runs on the host. It is due whenever every issue is terminal and the feature's **Post-drain mark** is not at its tip, on whichever machine holds the **Claim**, whether or not that pass dispatched anything. It always starts from the top at the current tip, so its steps are idempotent; nothing resumes from a machine's run folder. A step ends `ok`, `failed` (the failed mark is set at the tip and a Note posted on the feature issue; dispatches are not undone) or **Blocked** (re-run on the next pass; after three **Blocked** passes it is treated as `failed`).
_Avoid_: "post-merge", "finalizer"

**Post-drain mark**:
The **Shared remote**'s record of how the **Post-drain phase** last ended for a feature: `refs/formann/post-drained/<feature>` at the tip it finished `ok` for, `refs/formann/post-drain-failed/<feature>` at the tip it failed on, and `refs/formann/post-drain-waiting/<feature>` naming the tip and the open issues the last waiting Note listed, so that Note is posted once. A feature whose tip carries neither mark is due; a new commit on the feature moves the tip and makes it due again, and deleting the failed mark retries it. Lives in git beside the **Claim**, so every machine sees it under every **Binding**.
_Avoid_: "proof ref", "done marker" (the mark says the phase ran, not that the feature is done)

**Post-drain command**:
A **Post-drain phase** step that is deterministic **Consumer** code, read from the **Judges checkout** and run on the host with the host's credentials, never from the feature's branch. It treats the feature as data (reads its commits, never executes its files) and starts every agent turn it needs as a **Feature dispatch**. A consumer's branch review is the typical one: its loop and verdicts stay in its own code, its reviewer and fix turns run in the sandbox, and only the push and the pull request happen on the host.
_Avoid_: "host prompt", "host step" (a host step that runs an agent is exactly what this rules out)

**Building-block step**:
A single-purpose framework-shipped prompt in `framework/runner/steps/` that does exactly one thing in the **Post-implement phase**: `review.md` (runs the independent review, posts severity-tagged findings comment, no state change), `gate.md` (reads the latest findings comment, promotes to `done` only when no Critical findings, no new review), `fix.md` (reads the latest findings comment and commits changes, no state change, no comment), or `find-and-fix.md` (runs `/code-review --fix` over the issue's change-set, commits the fixes, and posts a `Note` describing them; no state change; soft-fails without blocking the issue). Compose them in a manifest to get different workflows: `[review.md]` for review-without-gate, `[review.md, gate.md]` to reuse the framework gate with a separate review, `[find-and-fix.md, review-and-gate.md]` to fix obvious bugs automatically before gating, or the unrolled iterate pattern (`[review-and-gate.md, fix.md, review-and-gate.md, …]`) to loop until clean.
_Avoid_: "step", "prompt" (ambiguous — these are specifically the decomposed single-purpose variants, not the fused `review-and-gate`)

**Review↔gate contract**:
The handoff convention between a review step and a gate step: the review posts a comment containing severity markers (`🔴 Critical` / `🟡 Important` / `🟢 Minor`), and the gate reads the **latest** such comment and thresholds on `🔴 Critical`. Because the steps are separate **Dispatch**es with no shared stdout or filesystem, the tracker comment is the sole channel. Any review that emits the convention interoperates with the framework `gate` prompt; a custom review that cannot emit it ships its own gate.
_Avoid_: "review contract", "findings format" (the contract is specifically the severity-marker convention in the posted comment)

**Progress line**:
A per-stage line on the **Runner**'s stdout — `[HH:MM:SS] <ref> <stage> → starting`, then `→ <outcome> (<duration>)` — captured into `runner.log` by the tee capture. The durable per-stage record of a run; between a stage's two progress lines this channel is silent for the whole **Dispatch**.
_Avoid_: conflating with the **Liveness line** (that one never reaches any saved log)

**Liveness line**:
The single transient line the **Runner** paints in place on the controlling terminal while a **Dispatch** is in flight: `<feature>/<NN> <stage> <elapsed> | <phase> (<time-in-phase>)`. Derived by tailing the dispatch's event-stream artifact and repainted every second, so time-in-phase climbs even when no event arrives. A changing **Dispatch phase** with a resetting timer reads as healthy; a frozen phase with a climbing timer reads as stuck. Painted directly to `/dev/tty`, bypassing the `runner.log` capture — it never lands in any saved artifact, stays off a redirected stdout, and is silently absent when there is no controlling terminal (detached run). Cleared when the dispatch ends. Informs only; never acts.
_Avoid_: "status line"; "spinner" (there is no spinner — the event cadence is bursty, so time-in-phase is the liveness truth)

**Dispatch phase**:
What an in-flight **Dispatch** is doing right now, derived from the latest relevant streamed event. Exactly three: **running-tool** (an assistant event carrying a tool-use block; labeled with the tool name and its target), **thinking** (a tool-result event; the model is working out its next turn), and **retry/backoff** (a `system`/`api_retry` event; the CLI is retrying a transport fault internally, the label carries attempt/max and a reason, and each new attempt is a phase change so the time-in-phase resets).
_Avoid_: "state", "activity" (the **Liveness line** renders a phase)

**Window-exhausted**:
The failure class of a **Dispatch** that died because the account's usage window (e.g. the five-hour window with no overage credit) is used up — detected from the stream's last parseable `rate_limit_event` carrying `status:"rejected"`, never from result text. Distinct from a transport crash (the quota returns on its own at a known `resetsAt`, so the **Runner** sleeps until then plus a 60s slack and re-dispatches instead of burning the bounded transport backoff) and from a genuine request error (which keeps failing fast). After `RUNNER_WINDOW_RETRY_MAX_WAITS` window-waits in one dispatch, the runner gives up with the combined outcome `window-exhausted` and a `type: window` abort flag: the quota is structurally insufficient for the dispatch, not a blip to `rm` and re-run.
_Avoid_: "rate-limited" (ambiguous — a transient 429 is transport-class; this class is specifically the rejected usage window)

### Installer

**Installer**:
An agent-prompt (Skill) inside Formann that wires up a **Consumer**: creates the `.formann` indirection, asks for **Binding** choices, sets up symlinks, scaffolds the **Dockerfile**.
_Avoid_: "setup script" (the prompt may delegate to scripts, but the installer is the prompt)

### Outer Host

**Board Thread**:
A persistent, per-item interactive conversation attached to a card on the **Board** (`issue:<N>`, `pr:<N>`, `runner:<host>`, or `general`), hosted on the **Outer Host** and shared across devices/maintainers with a per-thread busy lock. A **Board Thread** may read the codebase, diffs, and logs, run Formann **Skills** (`/triage`, `/grill-with-docs`, `/to-prd`, `/to-issues`), update tracker state, and execute explicit maintainer-requested PR actions, but never edits, commits, or pushes code directly.
_Avoid_: "chat tab", "web terminal", "coding session"

### Proof

**Promised proof**:
What an acceptance criterion in the agent brief commits to before any code is written: a **Proof kind** and an **Example**. Written at triage, by the step that has just read the code, and approved by the maintainer before the issue becomes `ready-for-agent`. It is binding: the implementer may prove more, never something else.
_Avoid_: "test plan", "verification steps"

**Proof kind**:
How a criterion is to be shown, one of four: a test (an assertion states it), a command (its quoted output shows it), a shot (it is visible in evidence), or human (the maintainer looks). Named per criterion in the **Promised proof**.
_Avoid_: "lane", "`[human]` marker" (human is one kind among the four, not an exception)

**Example**:
The concrete instance a criterion must be shown with, in the form its **Proof kind** takes: given, when, then with real values for a test; the command and the output it must give; the page, its state and what must be visible for a shot; what the maintainer does and looks for when human. It names behaviour and domain things the triage found in the code, never a file or a class. In the fast lane the **Example**s are written once on the feature parent, and each issue binds to them with its own subject substituted.
_Avoid_: "scenario", "test case" (a test case is one way to deliver it)

**Amended example**:
An **Example** whose givens the implementer had to change because they cannot exist as written (the setup is impossible, a page moved, a value is named differently). The **Delivered proof** quotes the original beside it, the issue can still reach `done`, and the maintainer accepts or rejects it at the pull request. A change to the outcome, the "then", is not an amendment: the criterion is not shown and the issue stays `in-review`.
_Avoid_: "deviation", "adapted example"

**Delivered proof**:
What the implementer points to for one criterion: its row in the Evidence block of the Implementation comment, and the test, command output or evidence that row names. The tick on the row is the implementer's assertion, not a verdict.
_Avoid_: "claim" (a **Claim** is a **Runner**'s hold on a feature), "the evidence" (evidence is one **Proof kind**'s material)

**Claims reviewer**:
The **Agent** (`review-claims`) that gives the verdict on each criterion (shown, weakly shown, not shown) by judging the **Delivered proof** against the **Promised proof**, never against the production code or the implementer's narrative. It also rules whether an **Amended example** changed only the givens. A criterion from a brief without a **Promised proof** is judged against the criterion's text alone.
_Avoid_: "proof reviewer", "evidence reviewer" (the name is kept as a proper noun although **Claim** means something else)

**Decision**:
A choice the implementer made that the agent brief did not determine and that someone outside the changed code can observe: behaviour a user sees (copy and defaults included), a name others depend on, a data shape, a new dependency, how an ambiguous criterion was read, an **Amended example**. Local names, formatting and private structure are not **Decision**s.
_Avoid_: "assumption", "deviation"

**Decision ledger**:
The list of a branch's **Decision**s, each with the fork, the choice and what it rests on. The implementer writes its issue's part in the Implementation comment; the code reviewer adds any **Decision** the diff makes that is not listed and strikes any citation that does not support its **Decision**. Each entry ends in one of three classes: cited, follows **Precedent**, or uncited. The uncited ones are what the **Proof Card** shows the maintainer; the rest sit in the **Audit Trail**.
_Avoid_: "recap", "Decisions made" (the section an implementer writes; the ledger is the audited whole)

**Citation**:
The written source a **Decision** rests on: an ADR, a **Glossary** entry, a rule in the consumer's instructions, a deterministic check, or the feature's own PRD or agent brief, all things the maintainer wrote or accepted. It counts only once the code reviewer has let it stand. General good practice is not a **Citation**.
_Avoid_: "justification", "rationale"

**Precedent**:
Existing code a **Decision** follows, named specifically: which page, which module, which behaviour. A class of its own, weaker than a **Citation**, because the code it points at may itself be a choice nobody examined. The **Proof Card** names each **Precedent** a branch leaned on and how often, so a bad one is seen where it spreads.
_Avoid_: "prior art", "convention" (a convention is written down and is a **Citation**)

**Ruling**:
The maintainer's verdict on one item awaiting it (an uncited **Decision**, an **Amended example**, or a **Precedent**): accept (fine this once), sharpen (write it down: a good **Decision** becomes a principle, a bad **Precedent** a check or a rule), or reject (rework). Given and read through canonical verbs of the tracker **Binding**, so it lives in the tracker under every binding. Such an item never keeps an issue from `done`. A branch carrying one is merged by a person, ruled on or not: a **Ruling** records what the maintainer decided and never makes a branch mergeable unattended, because a **Dispatch** can write to the tracker too.
_Avoid_: "approval", "sign-off"

**Proof document**:
The machine-readable record of what a branch has shown, embedded in its pull request and read by the Board to tier it. Assembled from the tracker's own records of the feature's issues (verdicts per criterion, review verdicts, human criteria remaining) when the pull request is written, never typed in as constants. A branch without issues says so: no criteria, branch review verdict only.
_Avoid_: "PROOF.json" (its file form), bare "proof" (say which: **Promised proof**, **Delivered proof**, or **Proof document**)

**Proof Card**:
The part of a pull request the maintainer reads first, short enough for half a minute: what was shown, what was not, and what needs their eye. Rendered from the **Proof document**.
_Avoid_: "summary", "recap"

**Audit Trail**:
Everything behind the **Proof Card**, collapsed by default: the full per-criterion citations and review records the card was drawn from.
_Avoid_: "log", "details"

## Relationships

- **Formann** ships **Framework content**.
- A **Consumer** has a `.formann` symlink to a Formann checkout, plus per-thing symlinks resolving through it.
- A **Role** has one or more **Bindings**; each **Consumer** chooses one **Binding** per **Role**.
- A **Skill** reads files from the **Role surface**, never from a binding's directory directly.
- The **Runner** kicks off **Dispatches**; each **Dispatch** executes one **Skill** invocation in a sandbox.
- The **Installer** creates a **Consumer**'s shape from a clean repo.

## Example dialogue

> **Maintainer:** "I want GitHub Issues support in my project."
> **Domain:** "Write a **GitHub-issues binding** under `framework/bindings/github-issues/`. It must realize the seven **issue-tracker role** verbs. When you re-run the **Installer** with `--binding=github-issues`, your **Consumer**'s **Role surface** repoints at that binding. **Skills** don't change — they read the role surface, which now exposes GitHub-shaped behavior."

## Flagged ambiguities

- "agent" — overloaded between (a) a Claude Code subagent (e.g., `review-feature`) and (b) "the autonomous thing running in the sandbox." Resolved: (a) is **Agent**; (b) is **Dispatch**.
- "target repo" — used in conversation for what is now **Consumer**. Resolved: prefer **Consumer**.
- "docs/agents/" — the pre-Formann name of the **Role surface**. Resolved: renamed to `docs/formann/`.
- "drained" — used for both "the queue has nothing eligible" and "the feature is finished". Resolved: a feature has drained when nothing is eligible and nothing **Blocked**, which says nothing about whether its issues are done; only a feature whose every issue is `done` or `wontfix` gets a **Post-drain phase**.
- "observer" — overloaded between (a) the operator glancing at the live terminal (the **Liveness line**'s audience) and (b) the renderer process, a read-only observer of the artifacts a **Dispatch** writes. Resolved: unqualified "observer" means (a), the operator; (b) is always named "the renderer".
- "claim" — overloaded between (a) a **Runner**'s hold on a feature and (b) the implementer's tick on a criterion, which the `review-claims` agent is named after. Resolved: **Claim** is (a) only; (b) is the **Delivered proof**, and **Claims reviewer** stays as a proper noun.
- "proof" — overloaded between what a criterion commits to, what the implementer points to, and the record a pull request carries. Resolved: **Promised proof**, **Delivered proof**, **Proof document**; bare "proof" is avoided.
