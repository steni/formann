"""Deterministic structural claim checks for the Outer Host and Sandbox Runner (#51)."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_CORE_DIR = REPO_ROOT / "server" / "core"
RUNNER_DIR = REPO_ROOT / "framework" / "runner"

FORBIDDEN_CORE_IMPORTS = frozenset(
    {
        "subprocess",
        "urllib",
        "http",
        "socket",
        "requests",
        "httpx",
        "aiohttp",
    }
)


def _iter_imports(py_file: Path) -> list[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append(node.module)
    return found


class TestArchitectureClaims(unittest.TestCase):
    def test_core_has_no_io_or_binding_imports(self) -> None:
        py_files = sorted(SERVER_CORE_DIR.glob("*.py"))
        self.assertGreater(len(py_files), 0)
        for path in py_files:
            for mod in _iter_imports(path):
                top = mod.split(".")[0]
                self.assertNotIn(
                    top,
                    FORBIDDEN_CORE_IMPORTS,
                    msg=f"{path.name} imports forbidden I/O module {mod!r}",
                )
                self.assertFalse(
                    mod.startswith("server.bindings"),
                    msg=f"{path.name} imports concrete binding {mod!r}",
                )

    def test_runner_never_imports_server(self) -> None:
        py_files = sorted(RUNNER_DIR.glob("*.py"))
        self.assertGreater(len(py_files), 0)
        for path in py_files:
            for mod in _iter_imports(path):
                self.assertFalse(
                    mod == "server" or mod.startswith("server."),
                    msg=f"Sandbox Runner {path.name} must not import Outer Host module {mod!r}",
                )


if __name__ == "__main__":
    unittest.main()
