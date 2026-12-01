"""Bounded 1-shot read-only diagnosis for unknown runner stops (#55).

Hard invariants:
  - Healthy runs and known deterministic failure classes NEVER invoke an LLM (0 tokens).
  - Unknown runner stops invoke at most 1 read-only diagnostic turn per run_id
    (no write tools, no retry loop) over the tail of the run log.
  - Results are cached by run_id in Outer Host state so a failure is never
    re-diagnosed.
  - Any diagnostic error degrades gracefully (returns None) without blocking
    health checks or HTML Board rendering.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

from server.core.verbs import DiagnosisResult


MAX_LOG_TAIL_CHARS = 4000
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

# Callable taking a read-only prompt string and returning raw JSON or text output
OneShotLlmRunner = Callable[[str], str]


def _truncate_sentences(text: str, max_sentences: int = 2) -> str:
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return ""
    parts = _SENTENCE_SPLIT_RE.split(cleaned)
    return " ".join(parts[:max_sentences]).strip()


def default_readonly_llm_runner(prompt: str, timeout: int = 30) -> str:
    """Invoke a strictly bounded, 1-turn, zero-tool read-only diagnostic turn."""
    proc = subprocess.run(
        [
            "claude",
            "-p",
            prompt,
            "--max-turns",
            "1",
            "--tools",
            "",
            "--output-format",
            "text",
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"claude exited {proc.returncode}")
    return proc.stdout.strip()


class DiagnosisCache:
    """Persistent JSON cache keyed by `run_id`."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._data: dict[str, dict[str, str]] = {}
        if path is not None and path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._data = loaded
            except json.JSONDecodeError:
                self._data = {}

    def get(self, run_id: str) -> DiagnosisResult | None:
        entry = self._data.get(run_id)
        if not isinstance(entry, dict):
            return None
        hyp = str(entry.get("hypothesis") or "").strip()
        nxt = str(entry.get("next_step") or "").strip()
        if not hyp:
            return None
        return DiagnosisResult(run_id=run_id, hypothesis=hyp, next_step=nxt, cached=True)

    def put(self, result: DiagnosisResult) -> None:
        self._data[result.run_id] = {
            "hypothesis": result.hypothesis,
            "next_step": result.next_step,
        }
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(self._data, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.path)


def _build_diagnostic_prompt(run_id: str, log_tail: str) -> str:
    trimmed = (log_tail or "")[-MAX_LOG_TAIL_CHARS:]
    return (
        "You are a read-only Formann Outer Host diagnostician. "
        "Do NOT propose autonomous code edits or retries. "
        "Respond with a single JSON object containing exactly two string keys: "
        '"hypothesis" (at most 2 concise sentences explaining the root cause) and '
        '"next_step" (one short recommended human next step).\n\n'
        f"Run ID: {run_id}\n"
        f"Log tail:\n{trimmed}\n"
    )


def _parse_llm_response(run_id: str, raw: str) -> DiagnosisResult | None:
    text = (raw or "").strip()
    if not text:
        return None
    # Strip optional markdown code fences
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    try:
        parsed: Any = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    hypothesis = _truncate_sentences(str(parsed.get("hypothesis") or ""), max_sentences=2)
    next_step = " ".join(str(parsed.get("next_step") or "").split()).strip()
    if not hypothesis:
        return None
    return DiagnosisResult(
        run_id=run_id,
        hypothesis=hypothesis,
        next_step=next_step or "Inspect the run log on smia.",
        cached=False,
    )


class BoundedDiagnosisProvider:
    """Implements `DiagnosticProvider` with a strict 1-shot read-only budget and run_id cache."""

    def __init__(
        self,
        *,
        cache_path: Path | None = None,
        llm_runner: OneShotLlmRunner = default_readonly_llm_runner,
    ) -> None:
        self.cache = DiagnosisCache(cache_path)
        self._llm = llm_runner

    def diagnose_unknown_stop(self, run_id: str, log_tail: str) -> DiagnosisResult | None:
        if not run_id:
            return None
        cached = self.cache.get(run_id)
        if cached is not None:
            return cached

        prompt = _build_diagnostic_prompt(run_id, log_tail)
        try:
            raw = self._llm(prompt)
        except Exception:
            return None

        result = _parse_llm_response(run_id, raw)
        if result is None:
            return None
        self.cache.put(result)
        return result

    # Alias matching the brief's camelCase interface name
    diagnoseUnknownStop = diagnose_unknown_stop


def diagnose_unknown_stop(
    run_id: str,
    log_tail: str,
    *,
    cache_path: Path | None = None,
    llm_runner: OneShotLlmRunner = default_readonly_llm_runner,
) -> DiagnosisResult | None:
    return BoundedDiagnosisProvider(cache_path=cache_path, llm_runner=llm_runner).diagnose_unknown_stop(
        run_id,
        log_tail,
    )


diagnoseUnknownStop = diagnose_unknown_stop
