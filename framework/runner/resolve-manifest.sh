#!/usr/bin/env bash
# resolve-manifest.sh — pure manifest resolver for the AFK runner.
#
# Sourceable. Exports `resolve_manifest`, `manifest_step_kind` and
# `unrunnable_steps`. No globals
# are modified; no I/O beyond the function's own stdin/stdout/stderr.

# manifest_step_kind: what kind of step a resolved manifest entry is.
#
# A `*.md` entry is a prompt, handed to `claude -p`; any other entry is a
# command, executed as it is. Pure: decided from the path alone.
#
# Args:   $1 — the entry's resolved path
# Stdout: `prompt` or `command`
manifest_step_kind() {
  case "$1" in
    *.md) echo "prompt" ;;
    *)    echo "command" ;;
  esac
}

# resolve_manifest: parse and validate a post-implement step manifest.
#
# Each non-comment, non-blank line is a path relative to a step root.
# Resolution searches the consumer root first, then the framework root;
# the first match wins. Consumer files shadow framework steps of the
# same relative path. The step label is derived from the filename without
# its `.md` extension. A `*.md` entry is a prompt step; any other entry is a
# command step (manifest_step_kind), which unrunnable_steps checks.
#
# Validation rules:
#   - Leading `/` is rejected (absolute paths not allowed).
#   - Path segments containing `..` are rejected (no traversal).
#   - A path that resolves in neither root is an unresolved-reference error.
#
# All errors are collected before returning; if any errors are found, no
# output is emitted to stdout and the function exits 1. This ensures the
# caller receives either a complete, valid list or nothing — no partial results.
#
# Args:
#   $1 — manifest_text: the full manifest content (multi-line string)
#   $2 — framework_root: directory containing framework-shipped prompt files
#   $3 — consumer_root:  directory containing the consumer's own prompt files
#
# Stdout: one "<label><TAB><resolved-path>" pair per entry, in manifest order.
#         Empty on an empty (implement-only) manifest.
# Stderr: one diagnostic per validation error.
# Exit:   0 when all entries are valid (including the empty-manifest case);
#         1 when any validation error was found.
resolve_manifest() {
  local manifest_text="$1" fw_root="$2" consumer_root="$3"
  local errors=0 line ref resolved_path label
  # Collect validated output lines; flushed to stdout only if errors == 0.
  local output_buf=""

  while IFS= read -r line; do
    # Strip comment lines (first non-whitespace char is #).
    [[ "$line" =~ ^[[:space:]]*# ]] && continue
    # Strip blank / whitespace-only lines.
    [[ "$line" =~ ^[[:space:]]*$ ]] && continue

    # Trim leading/trailing whitespace to get the path reference.
    ref="$(printf '%s' "$line" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"

    # Validate: no leading /.
    if [[ "$ref" == /* ]]; then
      printf 'resolve_manifest: invalid reference (absolute path not allowed): %s\n' "$ref" >&2
      errors=$((errors + 1))
      continue
    fi

    # Validate: no .. segments (path traversal).
    if [[ "$ref" == ".." ]] || [[ "$ref" == "../"* ]] \
        || [[ "$ref" == *"/.." ]] || [[ "$ref" == *"/../"* ]]; then
      printf 'resolve_manifest: invalid reference (.. segment not allowed): %s\n' "$ref" >&2
      errors=$((errors + 1))
      continue
    fi

    # Resolution: consumer root first, then framework root.
    if [ -f "$consumer_root/$ref" ]; then
      resolved_path="$consumer_root/$ref"
    elif [ -f "$fw_root/$ref" ]; then
      resolved_path="$fw_root/$ref"
    else
      printf 'resolve_manifest: unresolved reference "%s": not found in consumer or framework root\n' "$ref" >&2
      errors=$((errors + 1))
      continue
    fi

    # Label: basename of the path, without the .md extension.
    label="${ref##*/}"
    label="${label%.md}"

    # Buffer the validated pair.
    output_buf="${output_buf}${label}	${resolved_path}"$'\n'
  done <<< "$manifest_text"

  if [ "$errors" -eq 0 ] && [ -n "$output_buf" ]; then
    printf '%s' "$output_buf"
  fi

  [ "$errors" -eq 0 ]
}

# unrunnable_steps: the command steps of a resolved manifest that cannot run.
#
# A post-implement walk runs a command step as it is, so one that is not
# executable is refused at pre-flight rather than failing an issue's walk.
# (The post-drain phase does not call this: a step it cannot run fails that
# feature's phase, not the runner.)
#
# Args:   $1 — resolved manifest (label<TAB>path lines, from resolve_manifest)
# Stderr: one diagnostic per command step that is not executable.
# Exit:   0 when every command step is executable; 1 otherwise.
unrunnable_steps() {
  local resolved="$1" label path errors=0
  while IFS=$'\t' read -r label path; do
    [ -z "$label" ] && continue
    if [ "$(manifest_step_kind "$path")" = "command" ] && [ ! -x "$path" ]; then
      printf 'unrunnable step "%s": %s is neither a prompt (*.md) nor executable\n' "$label" "$path" >&2
      errors=$((errors + 1))
    fi
  done <<< "$resolved"
  [ "$errors" -eq 0 ]
}
