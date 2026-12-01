#!/usr/bin/env python3
"""
Conditional localhost UI-evidence hook for the Sandbox Runner (#50).

Consumers configure UI-file globs and a local UI-verification command (e.g.,
headless Playwright against localhost inside the consumer's Docker image).
When changed files match any configured UI glob, this module invokes the
consumer's command inside the zero-credential sandbox and returns captured
happy-path and error-state screenshot paths to attach to PROOF.json and the
Proof Card. When no UI files changed, the hook is skipped completely with
zero subprocess or browser startup overhead.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence


DEFAULT_UI_GLOBS: tuple[str, ...] = (
    "**/*.html",
    "**/*.htm",
    "**/*.css",
    "**/*.scss",
    "**/*.tsx",
    "**/*.jsx",
    "**/*.vue",
    "**/*.svelte",
)

# Env vars stripped before running consumer UI hooks inside the zero-credential sandbox.
_STRIPPED_CREDENTIAL_ENV_PREFIXES = (
    "GH_",
    "GITHUB_",
    "SLACK_",
    "AWS_",
    "STRIPE_",
    "VIPPS_",
    "OPENAI_",
    "ANTHROPIC_",
    "CLAUDE_CODE_OAUTH_",
)


@dataclass(frozen=True)
class UiEvidenceConfig:
    ui_globs: tuple[str, ...]
    command: tuple[str, ...]
    timeout_seconds: int = 120

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UiEvidenceConfig":
        raw_globs = data.get("ui_globs")
        if not isinstance(raw_globs, list) or not all(isinstance(g, str) and g.strip() for g in raw_globs):
            raise ValueError("ui_globs must be a list of non-empty glob strings")
        raw_cmd = data.get("command")
        if isinstance(raw_cmd, str) and raw_cmd.strip():
            cmd = ("bash", "-c", raw_cmd)
        elif isinstance(raw_cmd, list) and raw_cmd and all(isinstance(x, str) and x for x in raw_cmd):
            cmd = tuple(raw_cmd)
        else:
            raise ValueError("command must be a non-empty string or argv list")
        timeout = int(data.get("timeout_seconds", 120))
        if timeout <= 0:
            raise ValueError("timeout_seconds must be positive")
        return cls(ui_globs=tuple(raw_globs), command=cmd, timeout_seconds=timeout)

    @classmethod
    def from_file(cls, path: Path) -> "UiEvidenceConfig":
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))


@dataclass(frozen=True)
class UiEvidenceResult:
    invoked: bool
    ok: bool
    matched_files: tuple[str, ...]
    screenshots: tuple[str, ...]
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "invoked": self.invoked,
            "ok": self.ok,
            "matched_files": list(self.matched_files),
            "screenshots": list(self.screenshots),
            "error": self.error,
        }


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob supporting **, *, and ? into an anchored regex."""
    norm = pattern.strip().lstrip("./")
    parts: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if ch == "*":
            if i + 1 < n and norm[i + 1] == "*":
                if i + 2 < n and norm[i + 2] == "/":
                    # **/ matches zero or more directory segments
                    parts.append("(?:.+/)?")
                    i += 3
                else:
                    parts.append(".*")
                    i += 2
            else:
                parts.append("[^/]*")
                i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def match_ui_files(changed_files: Iterable[str], ui_globs: Sequence[str]) -> list[str]:
    """Return the subset of changed_files matching any glob in ui_globs."""
    if not ui_globs:
        return []
    compiled = [_glob_to_regex(g) for g in ui_globs if g and g.strip()]
    matched: list[str] = []
    for raw_path in changed_files:
        norm = posixpath.normpath(raw_path.replace("\\", "/")).lstrip("./")
        if any(rx.match(norm) for rx in compiled):
            matched.append(raw_path)
    return matched


def should_run_ui_evidence(changed_files: Iterable[str], ui_globs: Sequence[str]) -> bool:
    """Deterministic matcher deciding whether to invoke the consumer UI hook."""
    return len(match_ui_files(changed_files, ui_globs)) > 0


# Alias matching the brief's camelCase interface name
shouldRunUiEvidence = should_run_ui_evidence


def _sanitized_sandbox_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    src = dict(os.environ if base_env is None else base_env)
    cleaned = {
        k: v
        for k, v in src.items()
        if not any(k.upper().startswith(prefix) for prefix in _STRIPPED_CREDENTIAL_ENV_PREFIXES)
    }
    cleaned["FORMANN_UI_LOCALHOST_ONLY"] = "1"
    cleaned["NO_PROXY"] = "localhost,127.0.0.1"
    return cleaned


def _parse_screenshots_output(stdout: str) -> list[str]:
    """Parse screenshot paths from JSON ({screenshots: [...]} or [...]) or newline list."""
    text = stdout.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict) and isinstance(parsed.get("screenshots"), list):
            return [str(p).strip() for p in parsed["screenshots"] if str(p).strip()]
        if isinstance(parsed, list):
            return [str(p).strip() for p in parsed if str(p).strip()]
    except json.JSONDecodeError:
        pass
    return [line.strip() for line in text.splitlines() if line.strip()]


RunnerFn = Callable[[Sequence[str], Path | None, dict[str, str], int], tuple[int, str, str]]


def _default_runner(
    cmd: Sequence[str],
    cwd: Path | None,
    env: dict[str, str],
    timeout: int,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"UI evidence hook timed out after {timeout}s"
    except FileNotFoundError as exc:
        return 127, "", str(exc)


def run_ui_evidence_hook(
    changed_files: Iterable[str],
    config: UiEvidenceConfig,
    *,
    cwd: Path | None = None,
    runner: RunnerFn = _default_runner,
) -> UiEvidenceResult:
    """Invoke the consumer's localhost UI hook iff changed_files match config.ui_globs."""
    matched = match_ui_files(changed_files, config.ui_globs)
    if not matched:
        return UiEvidenceResult(
            invoked=False,
            ok=True,
            matched_files=(),
            screenshots=(),
        )

    env = _sanitized_sandbox_env()
    env["FORMANN_UI_MATCHED_FILES"] = "\n".join(matched)
    rc, stdout, stderr = runner(config.command, cwd, env, config.timeout_seconds)
    if rc != 0:
        return UiEvidenceResult(
            invoked=True,
            ok=False,
            matched_files=tuple(matched),
            screenshots=(),
            error=(stderr.strip() or f"UI evidence hook exited {rc}"),
        )

    screenshots = _parse_screenshots_output(stdout)
    return UiEvidenceResult(
        invoked=True,
        ok=True,
        matched_files=tuple(matched),
        screenshots=tuple(screenshots),
    )


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Conditional localhost UI-evidence hook runner")
    parser.add_argument("--config", type=Path, required=True, help="Path to consumer ui-evidence.json")
    parser.add_argument("--cwd", type=Path, default=None, help="Working directory for hook execution")
    parser.add_argument("changed_files", nargs="*", help="Changed file paths")
    args = parser.parse_args(argv)

    cfg = UiEvidenceConfig.from_file(args.config)
    result = run_ui_evidence_hook(args.changed_files, cfg, cwd=args.cwd)
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
