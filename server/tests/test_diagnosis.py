"""State-machine tests for bounded 1-shot read-only diagnosis on unknown runner stops (#55)."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from server.bindings.board_notifier import BoardNotifierBinding
from server.bindings.diagnosis import BoundedDiagnosisProvider
from server.core.orchestrator import HostOrchestrator
from server.core.verbs import HealthAlert, OuterHostBindings
from server.tests.test_orchestrator import FakeForgeBinding


class TestBoundedDiagnosis(unittest.TestCase):
    def test_healthy_and_known_failures_never_invoke_llm(self) -> None:
        calls: list[str] = []
        provider = BoundedDiagnosisProvider(llm_runner=lambda p: (calls.append(p) or "{}"))
        orch = HostOrchestrator(
            OuterHostBindings(forge=FakeForgeBinding(), diagnostics=provider, repo="omumuas/omumu")
        )
        known_alerts = [
            HealthAlert(
                key="host:runner-down:smia",
                severity="error",
                title="Runner down",
                detail="stopped",
                action="restart",
                run_id="run-known-1",
                known_failure=True,
                log_tail="SIGTERM",
            ),
            HealthAlert(
                key="host:repeat-fail:smia:#49",
                severity="error",
                title="Repeated failure",
                detail="2x",
                action="inspect",
                run_id="run-known-2",
                known_failure=True,
            ),
        ]
        # Healthy tick (0 alerts)
        tick0 = orch.run_tick(alerts=[], now_utc=dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc))
        self.assertEqual(tick0.diagnoses, [])
        # Known-failure tick
        tick1 = orch.run_tick(alerts=known_alerts, now_utc=dt.datetime(2026, 12, 1, 9, 10, tzinfo=dt.timezone.utc))
        self.assertEqual(tick1.diagnoses, [])
        self.assertEqual(calls, [])

    def test_unknown_stop_invokes_once_caches_across_ticks_and_renders_on_board(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache_path = tmp_path / "diag-cache.json"
            board_path = tmp_path / "board.html"
            state_path = tmp_path / "state.json"

            calls: list[str] = []

            def fake_llm(prompt: str) -> str:
                calls.append(prompt)
                return json.dumps(
                    {
                        "hypothesis": (
                            "Docker daemon dropped the overlay mount mid-compile. "
                            "No code defect was observed. "
                            "Extra third sentence should be trimmed."
                        ),
                        "next_step": "Restart Docker on smia and remove the abort marker.",
                    }
                )

            provider = BoundedDiagnosisProvider(cache_path=cache_path, llm_runner=fake_llm)
            notifier = BoardNotifierBinding(
                board_path=board_path,
                state_path=state_path,
                slack_sender=lambda _: True,
            )
            orch = HostOrchestrator(
                OuterHostBindings(
                    forge=FakeForgeBinding(),
                    board_notifier=notifier,
                    diagnostics=provider,
                    repo="omumuas/omumu",
                )
            )
            unknown_alert = HealthAlert(
                key="host:unknown-stop:smia:run-77",
                severity="error",
                title="Unknown runner stop on smia (run-77)",
                detail="exit 137",
                action="inspect",
                run_id="run-77",
                known_failure=False,
                log_tail="overlayfs: stale file handle\nKilled",
            )

            # First tick invokes LLM exactly once
            t1 = orch.run_tick(
                alerts=[unknown_alert],
                now_utc=dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc),
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(t1.diagnoses), 1)
            self.assertFalse(t1.diagnoses[0].cached)
            self.assertNotIn("Extra third sentence", t1.diagnoses[0].hypothesis)

            # HTML Board displays the 2-sentence hypothesis and recommended next step
            html_out = board_path.read_text(encoding="utf-8")
            self.assertIn("Returned to Human — Diagnosis (run-77)", html_out)
            self.assertIn("Docker daemon dropped the overlay mount mid-compile.", html_out)
            self.assertIn("Restart Docker on smia and remove the abort marker.", html_out)

            # Second tick (even with a fresh provider loading persisted cache) -> 0 LLM calls
            provider2 = BoundedDiagnosisProvider(cache_path=cache_path, llm_runner=fake_llm)
            orch2 = HostOrchestrator(
                OuterHostBindings(
                    forge=FakeForgeBinding(),
                    board_notifier=notifier,
                    diagnostics=provider2,
                    repo="omumuas/omumu",
                )
            )
            t2 = orch2.run_tick(
                alerts=[unknown_alert],
                now_utc=dt.datetime(2026, 12, 1, 9, 25, tzinfo=dt.timezone.utc),
            )
            self.assertEqual(len(calls), 1)  # Still 1 — served from cache
            self.assertTrue(t2.diagnoses[0].cached)

    def test_diagnostic_failure_degrades_gracefully_without_blocking_board(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            board_path = tmp_path / "board.html"

            def crashing_llm(prompt: str) -> str:
                raise RuntimeError("LLM CLI unavailable")

            provider = BoundedDiagnosisProvider(llm_runner=crashing_llm)
            notifier = BoardNotifierBinding(
                board_path=board_path,
                state_path=tmp_path / "state.json",
                slack_sender=lambda _: True,
            )
            orch = HostOrchestrator(
                OuterHostBindings(
                    forge=FakeForgeBinding(),
                    board_notifier=notifier,
                    diagnostics=provider,
                    repo="omumuas/omumu",
                )
            )
            alert = HealthAlert(
                key="host:unknown-stop:smia:run-99",
                severity="error",
                title="Unknown stop",
                detail="exit 1",
                action="inspect",
                run_id="run-99",
                known_failure=False,
                log_tail="boom",
            )
            tick = orch.run_tick(
                alerts=[alert],
                now_utc=dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc),
            )
            self.assertEqual(tick.diagnoses, [])
            self.assertTrue(board_path.is_file())


if __name__ == "__main__":
    unittest.main()
