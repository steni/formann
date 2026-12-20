#!/usr/bin/env bats
bats_require_minimum_version 1.5.0
# The Preflight gate (preflight.sh): the consumer's optional runner/preflight
# runs before every walk; a failure pauses this machine on the Shared remote,
# posts one Paused comment on the feature and ends the pass.

setup() {
  load 'test_helper/bats-support/load'
  load 'test_helper/bats-assert/load'
  unset RUNNER_DEFAULT_BRANCH RUNNER_SHARED_REMOTE

  HERE="$(cd "$(dirname "$BATS_TEST_FILENAME")" && pwd)"
  RUNNER_DIR="$HERE/.."
  # shellcheck source=../run-the-queue.sh
  source "$RUNNER_DIR/run-the-queue.sh"
  RUNNER_DISABLE_LIVENESS=1

  SHARED="$BATS_TEST_TMPDIR/shared.git"
  git init --quiet --bare --initial-branch=main "$SHARED"
  HOST_REPO="$BATS_TEST_TMPDIR/host"
  git init --quiet --initial-branch=main "$HOST_REPO"
  git -C "$HOST_REPO" remote add origin "$SHARED"
  mkdir -p "$HOST_REPO/runner"
  RUNNER_MACHINE="smia"
  RUN_TS="20261220-120000"
  LOG_BASE="$BATS_TEST_TMPDIR/preflight-f-01"

  COMMENTS="$BATS_TEST_TMPDIR/comments"
  mkdir -p "$COMMENTS"
  post_feature_comment() {
    local n
    n="$(ls "$COMMENTS" | wc -l | tr -d ' ')"
    printf '%s\n%s\n' "$2" "$3" >"$COMMENTS/$((n + 1))-$1"
  }
}

# Write runner/preflight: the given shell body, executable.
write_preflight() {
  printf '#!/usr/bin/env bash\n%s\n' "$1" >"$HOST_REPO/runner/preflight"
  chmod +x "$HOST_REPO/runner/preflight"
}

remote_pause() {
  git -C "$SHARED" rev-parse --verify --quiet "refs/formann/paused/$1" || true
}

comment_count() {
  ls "$COMMENTS" | wc -l | tr -d ' '
}

# === The gate ===============================================================

@test "without runner/preflight the gate lets the walk go ahead and writes nothing" {
  run preflight_gate f "$LOG_BASE"
  assert_success
  [ -z "$(remote_pause smia)" ]
  [ "$(comment_count)" = "0" ]
}

@test "a Preflight that is not executable is no Preflight" {
  printf 'exit 1\n' >"$HOST_REPO/runner/preflight"
  run preflight_gate f "$LOG_BASE"
  assert_success
  [ -z "$(remote_pause smia)" ]
}

@test "a Preflight that exits 0 changes nothing: no ref, no comment" {
  write_preflight 'echo "disk: 40 GB free"; exit 0'
  run preflight_gate f "$LOG_BASE"
  assert_success
  [ -z "$(remote_pause smia)" ]
  [ "$(comment_count)" = "0" ]
  grep -qx "disk: 40 GB free" "$LOG_BASE.stdout.log"
}

@test "Preflight runs on the host, in the consumer root, with the feature slug as \$1 and no stdin" {
  write_preflight "printf '%s\n' \"\$PWD\" \"\$1\" >\"$BATS_TEST_TMPDIR/seen\"; cat >>\"$BATS_TEST_TMPDIR/seen\"; exit 0"
  preflight_gate server-drawn "$LOG_BASE"
  [ "$(sed -n 1p "$BATS_TEST_TMPDIR/seen")" = "$(cd "$HOST_REPO" && pwd -P)" ] \
    || [ "$(sed -n 1p "$BATS_TEST_TMPDIR/seen")" = "$HOST_REPO" ]
  [ "$(sed -n 2p "$BATS_TEST_TMPDIR/seen")" = "server-drawn" ]
  [ "$(wc -l <"$BATS_TEST_TMPDIR/seen" | tr -d ' ')" = "2" ]
}

@test "a failing Preflight pauses this machine and posts one Paused comment quoting each dependency and the resume command" {
  write_preflight 'echo "checking"; echo "disk: 2 GB free on /, 10 GB needed"; echo "evidence bucket: 403 on PUT"; echo "done checking"; exit 3'
  run preflight_gate f "$LOG_BASE"
  assert_failure

  local sha
  sha="$(remote_pause smia)"
  [ -n "$sha" ]
  git -C "$SHARED" log -1 --format=%B "$sha" | grep -qx "feature: f"
  git -C "$SHARED" log -1 --format=%B "$sha" | grep -qx "disk: 2 GB free on /, 10 GB needed"

  [ "$(comment_count)" = "1" ]
  local c="$COMMENTS/1-f"
  [ "$(sed -n 1p "$c")" = "Paused" ]
  grep -q 'The runner on `smia` is paused' "$c"
  grep -q '(exit 3)' "$c"
  grep -qx -- "- disk: 2 GB free on /, 10 GB needed" "$c"
  grep -qx -- "- evidence bucket: 403 on PUT" "$c"
  ! grep -q "checking" "$c"
  grep -qx "git push origin :refs/formann/paused/smia" "$c"
  grep -qF "$LOG_BASE.stdout.log" "$c"
}

@test "a failing Preflight sets the stop reason the drain ends the pass on" {
  write_preflight 'exit 1'
  preflight_gate f "$LOG_BASE" || true
  [ "$RUN_STOP_REASON" = "paused (preflight)" ]
}

@test "a failing Preflight that names nothing still pauses, and the comment says so" {
  write_preflight 'echo "something odd"; exit 1'
  preflight_gate f "$LOG_BASE" || true
  [ -n "$(remote_pause smia)" ]
  grep -q 'Preflight named no failing dependency' "$COMMENTS/1-f"
}

@test "an existing pause ref is never overwritten, and the machine counts as paused" {
  git -C "$HOST_REPO" commit --allow-empty --quiet -m "the maintainer's pause" \
    && git -C "$HOST_REPO" push --quiet origin HEAD:refs/formann/paused/smia
  local before
  before="$(remote_pause smia)"
  write_preflight 'echo "disk: full"; exit 1'

  preflight_gate f "$LOG_BASE" || true

  [ "$(remote_pause smia)" = "$before" ]
  grep -q 'The runner on `smia` is paused' "$COMMENTS/1-f"
  grep -qx "git push origin :refs/formann/paused/smia" "$COMMENTS/1-f"
}

@test "without a Shared remote a failing Preflight stops the walk, sets no ref and posts nothing" {
  git -C "$HOST_REPO" remote remove origin
  write_preflight 'echo "disk: full"; exit 1'
  run preflight_gate f "$LOG_BASE"
  assert_failure
  [ -z "$(remote_pause smia)" ]
  [ "$(comment_count)" = "0" ]
}

@test "the pause is this machine's alone: the next pass here is paused, another machine is not" {
  write_preflight 'exit 1'
  preflight_gate f "$LOG_BASE" || true

  run runner_is_paused
  assert_success
  assert_output "refs/formann/paused/smia"

  RUNNER_MACHINE="omumu.local"
  run runner_is_paused
  assert_failure
}

@test "preflight_dependencies — only <dependency>: <reason> lines, trailing space trimmed" {
  printf 'checking\ndisk: 2 GB free  \n: no name\nno reason:\n  indented: no\nR2 bucket: 403\n' >"$BATS_TEST_TMPDIR/out"
  run preflight_dependencies "$BATS_TEST_TMPDIR/out"
  assert_output "$(printf 'disk: 2 GB free\nR2 bucket: 403')"
}

# === In the loop and the drain ===============================================

loop_fixture() {
  RUN_DIR="$BATS_TEST_TMPDIR/run"
  mkdir -p "$RUN_DIR"
  TARGET_FEATURE="f"
  HOST_ABORT_DIR="$BATS_TEST_TMPDIR/aborted"
  HOST_BLOCKED_DIR="$BATS_TEST_TMPDIR/blocked"
  RUNNER_INTERRUPTED=0
  RUNNER_CLAIM_LOST=""
  RUN_STOP_REASON=""
  DISPATCHED="$BATS_TEST_TMPDIR/dispatched"
  : >"$DISPATCHED"
  take_snapshot() {
    if [ -s "$DISPATCHED" ]; then
      printf '{"feature":"f","issues":[{"ref":"f/01","nn":"01","status":"in-review","type":"AFK","eligible":false}]}'
    else
      printf '{"feature":"f","issues":[{"ref":"f/01","nn":"01","status":"ready-for-agent","type":"AFK","eligible":true}]}'
    fi
  }
  heartbeat_claim() { :; }
  ensure_runner_checkout() { return 0; }
  dispatch_one() { echo "$1/$2" >>"$DISPATCHED"; return 0; }
}

@test "run_loop — a failing Preflight starts no walk and stops the feature" {
  loop_fixture
  write_preflight 'echo "disk: full"; exit 1'

  run_loop

  [ ! -s "$DISPATCHED" ]
  [ "$RUN_STOP_REASON" = "paused (preflight)" ]
  [ -f "$RUN_DIR/preflight-f-01.stdout.log" ]
}

@test "run_loop — a passing Preflight walks as before" {
  loop_fixture
  write_preflight 'exit 0'

  run_loop

  [ "$(cat "$DISPATCHED")" = "f/01" ]
  [ "$RUN_STOP_REASON" = "queue-empty" ]
}

@test "run_claimed_loop — a failing Preflight releases the Claim" {
  loop_fixture
  write_preflight 'exit 1'
  announce_claim() { :; }

  run_claimed_loop

  [ -n "$(remote_pause smia)" ]
  [ -z "$(git -C "$SHARED" rev-parse --verify --quiet refs/formann/claims/f || true)" ]
  [ ! -s "$DISPATCHED" ]
}

@test "run_drain — a feature paused by Preflight ends the pass: no later feature is drained" {
  RUNNER_INTERRUPTED=0
  RUN_STOP_REASON=""
  drain_pass_features() { DRAIN_PASS_JSON='["a","b"]'; DISCOVERY_JSON='["a","b"]'; }
  next_eligible_feature() {
    case "$2" in
      "") echo a ;;
      a) echo b ;;
      *) echo "" ;;
    esac
  }
  local drained="$BATS_TEST_TMPDIR/drained"
  drain_one_feature() { echo "$1" >>"$drained"; RUN_STOP_REASON="paused (preflight)"; }

  run_drain

  [ "$(cat "$drained")" = "a" ]
  [ "$RUN_STOP_REASON" = "paused (preflight)" ]
}

@test "drain_claimed_feature — a Preflight pause is recorded as the feature's outcome and leaks to the drain" {
  RUN_FEATURE_OUTCOMES=()
  ensure_mvn_cache_for() { return 0; }
  run_loop() { RUN_STOP_REASON="paused (preflight)"; return 0; }
  maybe_run_post_drain() { :; }
  RUN_STOP_REASON="before"

  drain_claimed_feature f

  [ "$RUN_STOP_REASON" = "paused (preflight)" ]
  [[ " ${RUN_FEATURE_OUTCOMES[*]} " == *"f|paused"* ]]
}

@test "the SUMMARY shows a paused feature with what it dispatched before" {
  RUN_FEATURE_OUTCOMES=("f|paused")
  RUN_DISPATCHES=("f|01|f/01|done|60||1|-")
  run format_multi_feature_summary_md "20261220-120000" "12:00:00" "12:10:00" "ok" "paused (preflight)" \
    <<<"$(print_multi_feature_records)"
  assert_output --partial "## f — paused (Preflight failed before a walk)"
  assert_output --partial "| f/01 | done |"
}

# === Who may set or delete a pause ref =======================================
#
# Structural claim: the Preflight gate is the only runner code that sets a
# pause ref, it sets only its own machine's, and no runner code deletes one.
# pause_ref_violations reads the runner's code (comments skipped) and prints
# one line per breach:
#   - `refs/formann/paused` written in a function other than claim.sh's
#     runner_is_paused (a read), preflight.sh's pause_ref (the ref's name) or
#     preflight.sh's paused_comment_body (text for the maintainer);
#   - pause_ref called from anywhere but preflight_gate;
#   - pause_ref naming anything but this machine (claim_machine, no argument);
#   - a git command that deletes a pause ref (`:refs/formann/paused…`,
#     `--delete`, `update-ref -d`), outside text the runner prints.
pause_ref_violations() {
  local dir="$1" f
  for f in "$dir"/*.sh "$dir"/auto-merge-opt-in "$dir"/issue-commits; do
    [ -f "$f" ] || continue
    awk -v file="$(basename "$f")" '
      /^[[:space:]]*#/ { next }
      /^[a-zA-Z_][a-zA-Z0-9_]*\(\)[[:space:]]*\{/ { fn = $1; sub(/\(\).*/, "", fn) }
      /^\}/ { if (fn == "pause_ref" && !uses_machine) print file ": pause_ref does not name claim_machine"; fn = "" }
      {
        line = $0
        printed = (line ~ /^[[:space:]]*(printf|echo)/)
        if (line ~ /refs\/formann\/paused/) {
          where = file ":" fn
          if (where != "claim.sh:runner_is_paused" && where != "preflight.sh:pause_ref" \
              && where != "preflight.sh:paused_comment_body")
            print where ": names a pause ref"
        }
        if (line ~ /pause_ref([^_a-zA-Z(]|$)/ && line !~ /^pause_ref\(\)/ && fn != "preflight_gate")
          print file ":" fn ": calls pause_ref"
        if (fn == "pause_ref") {
          if (line ~ /claim_machine/) uses_machine = 1
          if (line ~ /\$[{]?[1-9]/) print file ": pause_ref takes an argument"
        }
        if (!printed && line ~ /git/ && (line ~ /:refs\/formann\/paused/ \
            || (line ~ /paused/ && (line ~ /--delete/ || line ~ /update-ref -d/))))
          print file ":" fn ": deletes a pause ref"
      }
    ' "$f"
  done
}

@test "only the Preflight gate sets a pause ref, only its own machine's, and nothing deletes one" {
  run pause_ref_violations "$RUNNER_DIR"
  assert_success
  assert_output ""
}

@test "red: the source check catches another writer, another machine and a delete" {
  local copy="$BATS_TEST_TMPDIR/runner-copy"
  mkdir -p "$copy"
  cp "$RUNNER_DIR"/*.sh "$copy"/

  cat >>"$copy/run-the-queue.sh" <<'EOF'
resume_all() {
  git -C "$HOST_REPO" push origin :refs/formann/paused/all
}
pause_other() {
  git -C "$HOST_REPO" push origin "HEAD:$(pause_ref)"
}
EOF
  sed -i.bak 's/printf .refs\/formann\/paused\/%s\\n. "\$(claim_machine)"/printf "refs\/formann\/paused\/%s\\n" "$1"/' "$copy/preflight.sh"

  run pause_ref_violations "$copy"
  assert_output --partial "run-the-queue.sh:resume_all: names a pause ref"
  assert_output --partial "run-the-queue.sh:resume_all: deletes a pause ref"
  assert_output --partial "run-the-queue.sh:pause_other: calls pause_ref"
  assert_output --partial "preflight.sh: pause_ref takes an argument"
  assert_output --partial "preflight.sh: pause_ref does not name claim_machine"
}
