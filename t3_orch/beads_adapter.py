"""Optional Beads (`bd`) CLI wrapper with graceful fallback when unavailable."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .config import has_path_separator


INSTALL_HINT = "Install Beads via `brew install beads` and run `bd init` in the project."


class BeadsAdapter:
    """Wrapper around `bd --json` commands for persistent task DAG tracking."""

    def __init__(self, bd_bin: str | None = None, timeout_s: int = 15) -> None:
        self.bd_bin = (bd_bin or os.environ.get("BD_BIN", "").strip() or "bd")
        self.timeout_s = timeout_s

    def _resolve_bin(self) -> str | None:
        if has_path_separator(self.bd_bin):
            candidate = Path(self.bd_bin).expanduser()
            return str(candidate) if candidate.is_file() else None
        return shutil.which(self.bd_bin)

    def is_available(self) -> bool:
        """Return True if `bd` CLI binary is available."""
        return self._resolve_bin() is not None

    @staticmethod
    def is_initialized(project_path: str) -> bool:
        """Return True if `.beads` exists inside project_path."""
        if not project_path:
            return False
        return (Path(project_path).expanduser().resolve() / ".beads").exists()

    def _unavailable(self, initialized: bool = False, error: str = "") -> dict[str, Any]:
        return {
            "available": self.is_available(),
            "initialized": initialized,
            "items": [],
            "error": error,
            "hint": INSTALL_HINT,
        }

    def _run_bd(self, project_path: str, args: list[str], expect_json: bool = True) -> dict[str, Any]:
        resolved_bin = self._resolve_bin()
        if not resolved_bin:
            return self._unavailable(initialized=self.is_initialized(project_path))
        if not project_path or not Path(project_path).is_dir():
            return self._unavailable(initialized=False, error=f"Project path does not exist: {project_path}")
        if args[:1] != ["init"] and not self.is_initialized(project_path):
            return self._unavailable(initialized=False, error="Beads not initialized in project (.beads missing)")

        cmd = [resolved_bin, *args]
        try:
            proc = subprocess.run(
                cmd,
                cwd=project_path,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "available": True,
                "initialized": self.is_initialized(project_path),
                "items": [],
                "error": str(exc),
                "hint": INSTALL_HINT,
            }

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            return {
                "available": True,
                "initialized": self.is_initialized(project_path),
                "items": [],
                "error": stderr or stdout or f"bd exited with code {proc.returncode}",
                "hint": INSTALL_HINT,
            }

        if not expect_json:
            return {
                "available": True,
                "initialized": self.is_initialized(project_path),
                "output": stdout,
                "error": "",
            }

        if not stdout:
            return {"available": True, "initialized": True, "items": [], "error": ""}

        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError as exc:
            return {
                "available": True,
                "initialized": True,
                "items": [],
                "error": f"Invalid JSON from bd: {exc}",
            }

        if isinstance(parsed, list):
            return {"available": True, "initialized": True, "items": parsed, "error": ""}
        if isinstance(parsed, dict):
            items = parsed.get("items") if isinstance(parsed.get("items"), list) else [parsed]
            return {"available": True, "initialized": True, "items": items, "item": parsed, "error": ""}
        return {"available": True, "initialized": True, "items": [], "raw": parsed, "error": ""}

    def ready(self, project_path: str) -> dict[str, Any]:
        """Run `bd ready --json` in project_path."""
        return self._run_bd(project_path, ["ready", "--json"])

    def list_issues(self, project_path: str) -> dict[str, Any]:
        """Run `bd list --json` in project_path."""
        return self._run_bd(project_path, ["list", "--json"])

    def show_issue(self, project_path: str, issue_id: str) -> dict[str, Any]:
        """Run `bd show <issue_id> --json` in project_path."""
        return self._run_bd(project_path, ["show", issue_id, "--json"])

    def init_project(self, project_path: str) -> dict[str, Any]:
        """Run `bd init` in project_path."""
        if self.is_initialized(project_path):
            return {
                "available": self.is_available(),
                "initialized": True,
                "output": "Beads already initialized (.beads exists).",
                "error": "",
            }
        return self._run_bd(project_path, ["init"], expect_json=False)
