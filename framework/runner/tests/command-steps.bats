#!/usr/bin/env bats
bats_require_minimum_version 1.5.0
# Command steps in the post-implement walk: a manifest entry that is not a
# `*.md` prompt names an executable, which the runner runs in a fresh sandbox
# container with the issue ref as $1 and judges as it judges a prompt step.
#
# The walk cases run the real run_command_container and run_sandbox_container
# with `docker` stubbed: the stub records its argv and the contents of every
# --env-file, prints $TEST_STDOUT as the container's stdout, optionally
# commits to the runner-checkout, and exits $TEST_RC.

setup() {
  load 'test_helper/bats-support/load'
  load 'test_helper/bats-assert/load'
  unset RUNNER_DEFAULT_BRANCH

  HERE="$(cd "$(dirname "$BATS_TEST_FILENAME")" && pwd)"
  # shellcheck source=../run-the-queue.sh
  source "$HERE/../run-the-queue.sh"
  RUNNER_DISABLE_LIVENESS=1

  HOST_REPO="$BATS_TEST_TMPDIR/host"
  HOST_CHECKOUT="$BATS_TEST_TMPDIR/checkout"
  HOST_RUNNER_STATE="$BATS_TEST_TMPDIR/runner-state"
  HOST_ABORT_DIR="$BATS_TEST_TMPDIR/aborted"
  HOST_BLOCKED_DIR="$BATS_TEST_TMPDIR/blocked"
  TEST_RUN_DIR="$BATS_TEST_TMPDIR/run"
  mkdir -p "$HOST_REPO" "$HOST_RUNNER_STATE" "$TEST_RUN_DIR"
  git -C "$BATS_TEST_TMPDIR" init --quiet checkout
  git -C "$HOST_CHECKOUT" -c user.email=t@t -c user.name=t commit --allow-empty --quiet -m init

  MVN_VOLUME="test-mvn"
  NET_NAME="test-net"
  IMAGE_NAME="test-image"
  TOKEN="test-token"
  RUNNER_INTERRUPTED=0
  IN_FLIGHT_CID_FILE=""
  RUN_DISPATCHES=()
  RUN_BLOCKED_THIS_RUN=""

  STEPS_DIR="$BATS_TEST_TMPDIR/steps"
  mkdir -p "$STEPS_DIR"
  printf '#!/bin/sh\nexit 0\n' >"$STEPS_DIR/commit-evidence"
  chmod +x "$STEPS_DIR/commit-evidence"
  MANIFEST="$(printf 'commit-evidence\t%s\n' "$STEPS_DIR/commit-evidence")"

  # The claim is not under test.
  start_claim_refresher() { :; }
  stop_claim_refresher() { :; }
  heartbeat_claim() { :; }

  TEST_PROPAGATE_CALLS="$BATS_TEST_TMPDIR/propagate-calls"
  : >"$TEST_PROPAGATE_CALLS"
  propagate_feature() { echo "$1" >>"$TEST_PROPAGATE_CALLS"; RUNNER_LAST_PROPAGATION="published"; return 0; }

  TEST_STATUS="in-review"
  take_snapshot() {
    printf '{"feature":"f","issues":[{"ref":"f/01","nn":"01","status":"%s","category":"enhancement","type":"AFK","blocked_by":[],"eligible":false}]}' "$TEST_STATUS"
  }
  TEST_PASSES=1
  read_blocked_passes() { echo "$TEST_PASSES"; }

  # Neither retry layer may wrap a command step.
  TEST_RETRY_CALLS="$BATS_TEST_TMPDIR/retry-calls"
  : >"$TEST_RETRY_CALLS"
  with_transport_retry() { echo "transport" >>"$TEST_RETRY_CALLS"; local base="$1" fn="$2"; shift 2; "$fn" "$base" "$@"; }
  with_window_retry() { echo "window" >>"$TEST_RETRY_CALLS"; local base="$1" fn="$2"; shift 2; "$fn" "$base" "$@"; }

  DOCKER_ARGS="$BATS_TEST_TMPDIR/docker-args"
  DOCKER_ENV="$BATS_TEST_TMPDIR/docker-env"
  TEST_STDOUT=""
  TEST_RC=0
  TEST_COMMIT=0
  # The env files are process substitutions; a shell function under bash 3.2
  # can read only the first of several, so an external script reads them.
  CAPTURE_ENV="$BATS_TEST_TMPDIR/capture-env"
  printf '#!/usr/bin/env bash\nprev=""; for a in "$@"; do [ "$prev" = "--env-file" ] && cat "$a"; prev="$a"; done\n' >"$CAPTURE_ENV"
  chmod +x "$CAPTURE_ENV"
  docker() {
    printf '%s\n' "$@" >"$DOCKER_ARGS"
    "$CAPTURE_ENV" "$@" >"$DOCKER_ENV"
    if [ "$TEST_COMMIT" = "1" ]; then
      git -C "$HOST_CHECKOUT" -c user.email=t@t -c user.name=t \
        commit --allow-empty --quiet -m "evidence for f/01"
    fi
    [ -n "$TEST_STDOUT" ] && printf '%s\n' "$TEST_STDOUT"
    return "$TEST_RC"
  }
}

walk() {
  walk_post_implement_steps "f" "01" "f/01" \
    "$TEST_RUN_DIR" "$TEST_RUN_DIR" "01" \
    '{"feature":"f","issues":[]}' "in-review" 10 1 "$MANIFEST"
}

# === The container a command step runs in ===================================

@test "a command step runs its executable from a read-only mount with the issue ref as \$1" {
  run_command_container "f/01" "f" "$BATS_TEST_TMPDIR/log" "$STEPS_DIR/commit-evidence"

  grep -qFx -- "$STEPS_DIR:/formann-step:ro" "$DOCKER_ARGS"
  # Everything after the image is the container's command.
  run sed -n '/^test-image$/,$p' "$DOCKER_ARGS"
  assert_output "$(printf '%s\n' test-image bash -c "$RUNNER_COMMAND_STEP_SHIM" formann-step /formann-step/commit-evidence f/01)"
}

@test "a command step has RUNNER_ISSUE and RUNNER_FEATURE set, and no Claude token or dispatch env" {
  run_command_container "f/01" "f" "$BATS_TEST_TMPDIR/log" "$STEPS_DIR/commit-evidence"

  grep -qFx "RUNNER_ISSUE=f/01" "$DOCKER_ENV"
  grep -qFx "RUNNER_FEATURE=f" "$DOCKER_ENV"
  ! grep -q "CLAUDE_CODE_OAUTH_TOKEN" "$DOCKER_ENV"
  ! grep -q "test-token" "$DOCKER_ENV"
  ! grep -q "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS" "$DOCKER_ENV"
}

@test "a prompt step still gets the Claude token and the dispatch env" {
  printf 'review\n' >"$BATS_TEST_TMPDIR/review.md"
  run_item_container "f/01" "$BATS_TEST_TMPDIR/log" "$BATS_TEST_TMPDIR/review.md"

  grep -qFx "CLAUDE_CODE_OAUTH_TOKEN=test-token" "$DOCKER_ENV"
  grep -qFx "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1" "$DOCKER_ENV"
  ! grep -q "/formann-step" "$DOCKER_ARGS"
  # …and still goes through the retry layers.
  grep -qx "window" "$TEST_RETRY_CALLS"
}

@test "a command step's stdout is plain text in <base>.stdout.log and its stderr in <base>.stderr.log" {
  TEST_STDOUT="shot 15 pages"
  run_command_container "f/01" "f" "$BATS_TEST_TMPDIR/log" "$STEPS_DIR/commit-evidence"

  [ "$(cat "$BATS_TEST_TMPDIR/log.stdout.log")" = "shot 15 pages" ]
  [ -f "$BATS_TEST_TMPDIR/log.stderr.log" ]
  [ ! -e "$BATS_TEST_TMPDIR/log.stdout.jsonl" ]
}

@test "the command-step shim unsets ANTHROPIC_* and CLAUDE_CODE_* and runs the step with its arguments" {
  run env ANTHROPIC_API_KEY=a CLAUDE_CODE_OAUTH_TOKEN=b CLAUDE_CODE_X=c KEEP=d \
    bash -c "$RUNNER_COMMAND_STEP_SHIM" formann-step \
    sh -c 'env | grep -E "^(ANTHROPIC_|CLAUDE_CODE_|KEEP=)" | sort; echo "args: $*"' sh f/01

  assert_success
  assert_output "$(printf 'KEEP=d\nargs: f/01')"
}

# === How the walk judges a command step =====================================

@test "a command step that exits 0 with the issue done ends the walk done" {
  TEST_STATUS="done"
  TEST_STDOUT="all shots same"

  walk

  [ "${#RUN_DISPATCHES[@]}" -eq 1 ]
  [[ "${RUN_DISPATCHES[0]}" == "f|01|f/01|done|"*"|01-commit-evidence|1|"* ]]
  [ ! -f "$HOST_ABORT_DIR/f/01" ]
  grep -qx "all shots same" "$TEST_RUN_DIR/01-01-commit-evidence.summary.md"
}

@test "a command step that exits 0 with the issue in review is left for a human at the end of the manifest" {
  walk

  [[ "${RUN_DISPATCHES[0]}" == "f|01|f/01|left-for-human|"*"|01-commit-evidence|"* ]]
  [ ! -f "$HOST_ABORT_DIR/f/01" ]
}

@test "a command step that exits non-zero fails the gate and writes an abort flag naming its log" {
  TEST_RC=3

  local rc=0
  walk || rc=$?

  [ "$rc" -eq 1 ]

  [[ "${RUN_DISPATCHES[0]}" == "f|01|f/01|gate-failed|"* ]]
  grep -qx "type: technical" "$HOST_ABORT_DIR/f/01"
  grep -qx "exit: 3" "$HOST_ABORT_DIR/f/01"
  grep -q "^log: .*01-01-commit-evidence.stdout.log$" "$HOST_ABORT_DIR/f/01"
}

@test "a command step is never judged a transport crash, whatever its stdout says" {
  TEST_RC=1
  TEST_STDOUT='{"type":"result","subtype":"success","is_error":true,"api_error_status":529,"result":"x"}'

  walk || true

  [[ "${RUN_DISPATCHES[0]}" == "f|01|f/01|gate-failed|"* ]]
  grep -qx "type: technical" "$HOST_ABORT_DIR/f/01"
}

@test "a command step whose last line is BLOCKED is Blocked on that dependency" {
  TEST_STDOUT="$(printf 'starting Omumu\nBLOCKED: the Preview seed  \n')"

  walk

  [[ "${RUN_DISPATCHES[0]}" == "f|01|f/01|blocked (the Preview seed)|"* ]]
  [ ! -f "$HOST_ABORT_DIR/f/01" ]
  grep -qx "step: commit-evidence" "$HOST_BLOCKED_DIR/f/01"
}

@test "a command step Blocked at the pass limit is left for a human" {
  TEST_STDOUT="BLOCKED: the Preview seed"
  TEST_PASSES=3

  walk

  [[ "${RUN_DISPATCHES[0]}" == "f|01|f/01|left-for-human (blocked: the Preview seed)|"* ]]
}

@test "a non-zero exit is a failure even when the last line is BLOCKED" {
  TEST_RC=1
  TEST_STDOUT="BLOCKED: the Preview seed"

  walk || true

  [[ "${RUN_DISPATCHES[0]}" == "f|01|f/01|gate-failed|"* ]]
}

@test "a command step is retried by neither the transport nor the window layer" {
  TEST_RC=1

  walk || true

  [ ! -s "$TEST_RETRY_CALLS" ]
}

@test "a command step that commits nothing leaves HEAD alone and publishes nothing" {
  local before
  before="$(git -C "$HOST_CHECKOUT" rev-parse HEAD)"

  walk

  [ "$(git -C "$HOST_CHECKOUT" rev-parse HEAD)" = "$before" ]
  [ ! -s "$TEST_PROPAGATE_CALLS" ]
}

@test "a command step's commits are published like any step's" {
  TEST_COMMIT=1
  local before
  before="$(git -C "$HOST_CHECKOUT" rev-parse HEAD)"

  walk

  [ "$(git -C "$HOST_CHECKOUT" rev-parse HEAD)" != "$before" ]
  [ "$(cat "$TEST_PROPAGATE_CALLS")" = "f" ]
}

@test "a walk runs a prompt step through claude and a command step through its executable, in manifest order" {
  printf 'review\n' >"$BATS_TEST_TMPDIR/review.md"
  MANIFEST="$(printf 'review\t%s\ncommit-evidence\t%s\n' "$BATS_TEST_TMPDIR/review.md" "$STEPS_DIR/commit-evidence")"
  local order="$BATS_TEST_TMPDIR/order"
  run_item_container() { echo "prompt" >>"$order"; return 0; }
  run_command_container() { echo "command $4" >>"$order"; return 0; }

  walk

  [ "$(cat "$order")" = "$(printf 'prompt\ncommand %s' "$STEPS_DIR/commit-evidence")" ]
  [[ "${RUN_DISPATCHES[0]}" == *"|01-review:02-commit-evidence|"* ]]
}

# === Pre-flight ===============================================================

@test "pre-flight refuses a post-implement manifest whose command step is not executable" {
  local judges="$BATS_TEST_TMPDIR/judges"
  mkdir -p "$judges/runner"
  judges_dir() { printf '%s' "$judges"; }
  printf 'commit-evidence\n' >"$judges/runner/manifest.md"
  printf '#!/bin/sh\n' >"$judges/runner/commit-evidence"

  run --separate-stderr check_manifest
  [ "$status" -eq 2 ]
  [[ "$stderr" == *"manifest: unrunnable step \"commit-evidence\""* ]]

  chmod +x "$judges/runner/commit-evidence"
  check_manifest
  [ "$RESOLVED_MANIFEST" = "$(printf 'commit-evidence\t%s' "$judges/runner/commit-evidence")" ]
}
