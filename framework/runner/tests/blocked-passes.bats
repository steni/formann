#!/usr/bin/env bats
bats_require_minimum_version 1.5.0

# Both bindings' `blocked-passes` count Blocked comments the same way: the
# shared fixture (fixtures/blocked-passes/) carries each timeline as a
# local-markdown issue file and as a github-issues `gh issue view --json
# comments` response, and expected.tsv holds the one count both must print.

setup() {
  load 'test_helper/bats-support/load'
  load 'test_helper/bats-assert/load'

  HERE="$(cd "$(dirname "$BATS_TEST_FILENAME")" && pwd)"
  BINDINGS="$HERE/../../bindings/issue-tracker"
  LM_BLOCKED_PASSES="$BINDINGS/local-markdown/blocked-passes"
  GH_BLOCKED_PASSES="$BINDINGS/github-issues/blocked-passes"
  FIXTURE="$HERE/fixtures/blocked-passes"

  # gh shim: serves github/<N>.json for `gh issue view <N> … --json comments`.
  FAKE_BIN="$BATS_TEST_TMPDIR/bin"
  mkdir -p "$FAKE_BIN"
  cat >"$FAKE_BIN/gh" <<'SHIM'
#!/usr/bin/env bash
if [ "$1" = "issue" ] && [ "$2" = "view" ]; then
  f="$GH_FIXTURE_DIR/$(printf '%02d' "$3").json"
  [ -f "$f" ] && { cat "$f"; exit 0; }
  echo "shim: no fixture for issue $3" >&2; exit 1
fi
echo "shim: unexpected gh command: $*" >&2
exit 1
SHIM
  chmod +x "$FAKE_BIN/gh"
  export PATH="$FAKE_BIN:$PATH"
  export GH_FIXTURE_DIR="$FIXTURE/github"
  export GH_TRACKER_REPO="test-owner/test-repo"
}

@test "blocked-passes — both bindings print the fixture's expected count for every timeline" {
  local nn expected n=0
  while IFS=$'\t' read -r nn expected; do
    n=$((n + 1))
    TRACKER_ROOT="$HERE/fixtures" run --separate-stderr "$LM_BLOCKED_PASSES" "blocked-passes/$nn"
    assert_success
    [ "$output" = "$expected" ] || fail "local-markdown blocked-passes/$nn: expected $expected, got '$output'"
    run --separate-stderr "$GH_BLOCKED_PASSES" "#$((10#$nn))"
    assert_success
    [ "$output" = "$expected" ] || fail "github-issues #$nn: expected $expected, got '$output'"
  done <"$FIXTURE/expected.tsv"
  [ "$n" -eq 7 ]
}

@test "blocked-passes (local-markdown) — two prior Blocked plus the third pass counts 3" {
  TRACKER_ROOT="$HERE/fixtures" run "$LM_BLOCKED_PASSES" "blocked-passes/03"
  assert_success
  assert_output "3"
}

@test "blocked-passes (local-markdown) — a new Implementation comment resets the count" {
  TRACKER_ROOT="$HERE/fixtures" run "$LM_BLOCKED_PASSES" "blocked-passes/04"
  assert_success
  assert_output "1"
}

@test "blocked-passes (local-markdown) — SNAPSHOT_CHECKOUT_DIR reads the committed file at HEAD, not the working tree" {
  local repo="$BATS_TEST_TMPDIR/repo"
  mkdir -p "$repo/.features/f/issues"
  git init --quiet "$repo"
  cp "$FIXTURE/issues/02-two-blocked-since-implementation.md" "$repo/.features/f/issues/02-x.md"
  git -C "$repo" add -A
  git -C "$repo" -c user.email=t@t -c user.name=t commit --quiet -m init
  # Uncommitted extra Blocked comment: invisible to the runner's view.
  printf '\n### Blocked — 2026-11-09\n\nuncommitted\n' >>"$repo/.features/f/issues/02-x.md"

  SNAPSHOT_CHECKOUT_DIR="$repo" run "$LM_BLOCKED_PASSES" "f/02"
  assert_success
  assert_output "2"

  TRACKER_ROOT="$repo/.features" run "$LM_BLOCKED_PASSES" "f/02"
  assert_success
  assert_output "3"
}

@test "blocked-passes (local-markdown) — missing issue file exits 1" {
  TRACKER_ROOT="$HERE/fixtures" run "$LM_BLOCKED_PASSES" "blocked-passes/99"
  assert_failure 1
}

@test "blocked-passes (local-markdown) — a ref without <feature>/<NN> shape is a usage error" {
  TRACKER_ROOT="$HERE/fixtures" run "$LM_BLOCKED_PASSES" "#3"
  assert_failure 2
  TRACKER_ROOT="$HERE/fixtures" run "$LM_BLOCKED_PASSES"
  assert_failure 2
}

@test "blocked-passes (local-markdown) — counts on a feature's parent by the PRD path comment-on-feature prints (#38)" {
  local repo="$BATS_TEST_TMPDIR/repo"
  mkdir -p "$repo/.features/f/issues"
  git init --quiet "$repo"
  printf '# PRD\n\nBody.\n' >"$repo/.features/f/PRD.md"
  git -C "$repo" add -A
  git -C "$repo" -c user.email=t@t -c user.name=t commit --quiet -m init

  local ref n
  for n in 1 2 3; do
    ref="$(printf 'step x blocked\n' | TRACKER_CHECKOUT_DIR="$repo" \
      "$BINDINGS/local-markdown/comment-on-feature" f Blocked)"
    [ "$ref" = ".features/f/PRD.md" ]
    SNAPSHOT_CHECKOUT_DIR="$repo" run --separate-stderr "$LM_BLOCKED_PASSES" "$ref"
    assert_success
    assert_output "$n"
  done
  # A Note on the parent is not a Blocked pass.
  printf 'a note\n' | TRACKER_CHECKOUT_DIR="$repo" "$BINDINGS/local-markdown/comment-on-feature" f Note >/dev/null
  TRACKER_ROOT="$repo/.features" run --separate-stderr "$LM_BLOCKED_PASSES" ".features/f/PRD.md"
  assert_success
  assert_output "3"
  # The runner's Post-drain comment (the phase ended ok or failed) resets it.
  printf 'ended\n' | TRACKER_CHECKOUT_DIR="$repo" "$BINDINGS/local-markdown/comment-on-feature" f Post-drain >/dev/null
  SNAPSHOT_CHECKOUT_DIR="$repo" run --separate-stderr "$LM_BLOCKED_PASSES" ".features/f/PRD.md"
  assert_success
  assert_output "0"
  printf 'step x blocked\n' | TRACKER_CHECKOUT_DIR="$repo" "$BINDINGS/local-markdown/comment-on-feature" f Blocked >/dev/null
  SNAPSHOT_CHECKOUT_DIR="$repo" run --separate-stderr "$LM_BLOCKED_PASSES" ".features/f/PRD.md"
  assert_success
  assert_output "1"
  # No PRD: exit 1, as for a missing issue file.
  TRACKER_ROOT="$repo/.features" run "$LM_BLOCKED_PASSES" ".features/g/PRD.md"
  assert_failure 1
}

# A github-only timeline: comments with an author association each, served
# as issue 50. Args: pairs of <association> <Kind>.
github_timeline() {
  export GH_FIXTURE_DIR="$BATS_TEST_TMPDIR/github"
  mkdir -p "$GH_FIXTURE_DIR"
  local entries="" assoc kind
  while [ "$#" -gt 0 ]; do
    assoc="$1"; kind="$2"; shift 2
    entries="$entries${entries:+,}{\"authorAssociation\":\"$assoc\",\"body\":\"### $kind — 2026-12-04\\n\\ntext\"}"
  done
  printf '{"comments":[%s]}' "$entries" >"$GH_FIXTURE_DIR/50.json"
}

@test "blocked-passes (github-issues) — a reset comment from someone outside the repository does not restart the count" {
  github_timeline OWNER Blocked COLLABORATOR Blocked NONE Post-drain CONTRIBUTOR Implementation MEMBER Blocked
  run --separate-stderr "$GH_BLOCKED_PASSES" "#50"
  assert_success
  assert_output "3"
}

@test "blocked-passes (github-issues) — Blocked comments from someone outside the repository are not passes" {
  github_timeline NONE Blocked FIRST_TIME_CONTRIBUTOR Blocked OWNER Blocked
  run --separate-stderr "$GH_BLOCKED_PASSES" "#50"
  assert_success
  assert_output "1"
}

@test "blocked-passes (github-issues) — the repository's own reset still restarts the count" {
  github_timeline OWNER Blocked OWNER Blocked COLLABORATOR Post-drain OWNER Blocked
  run --separate-stderr "$GH_BLOCKED_PASSES" "#50"
  assert_success
  assert_output "1"
}
