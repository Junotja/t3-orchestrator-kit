"""Configuration management for t3-orchestrator-kit."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_T3_BIN = "t3"
DEFAULT_INBOX_HOST = "127.0.0.1"
DEFAULT_INBOX_PORT = 3774


def get_package_root() -> Path:
    """Return the root directory of the t3-orchestrator-kit repository."""
    return Path(__file__).resolve().parent.parent


def get_templates_dir() -> Path:
    """Return the path to bundled orchestration templates."""
    return get_package_root() / "templates"


def get_web_dir() -> Path:
    """Return the path to bundled /inbox web assets."""
    return get_package_root() / "web"


def get_home_dir() -> Path:
    """Return T3_ORCH_HOME if set, otherwise ~/.t3-orchestrator."""
    env_home = os.environ.get("T3_ORCH_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".t3-orchestrator").resolve()


def get_config_path() -> Path:
    """Return the path to config.json inside T3_ORCH_HOME."""
    return get_home_dir() / "config.json"


def get_db_path() -> Path:
    """Return the path to orchestrator.db inside T3_ORCH_HOME."""
    return get_home_dir() / "orchestrator.db"


@dataclass
class Config:
    """Persistent configuration for t3-orchestrator-kit."""

    t3_bin: str = DEFAULT_T3_BIN
    t3_base_dir: str = ""
    t3_web_base_url: str = ""
    projects: list[dict[str, str]] = field(default_factory=list)
    inbox_host: str = DEFAULT_INBOX_HOST
    inbox_port: int = DEFAULT_INBOX_PORT
    hooks: dict[str, str] = field(default_factory=lambda: {"on_escalate_cmd": ""})

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Config":
        """Build a Config from raw dictionary values with defaults."""
        raw_projects = data.get("projects") or []
        projects: list[dict[str, str]] = []
        seen_paths: set[str] = set()
        for entry in raw_projects:
            if not isinstance(entry, dict):
                continue
            raw_path = str(entry.get("path") or "").strip()
            if not raw_path:
                continue
            norm_path = str(Path(raw_path).expanduser().resolve())
            if norm_path in seen_paths:
                continue
            seen_paths.add(norm_path)
            name = str(entry.get("name") or Path(norm_path).name).strip()
            projects.append({"name": name, "path": norm_path})

        raw_hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
        hooks = {"on_escalate_cmd": str(raw_hooks.get("on_escalate_cmd") or "")}

        try:
            port = int(data.get("inbox_port", DEFAULT_INBOX_PORT))
        except (TypeError, ValueError):
            port = DEFAULT_INBOX_PORT

        return cls(
            t3_bin=str(data.get("t3_bin") or DEFAULT_T3_BIN),
            t3_base_dir=str(data.get("t3_base_dir") or ""),
            t3_web_base_url=str(data.get("t3_web_base_url") or ""),
            projects=projects,
            inbox_host=str(data.get("inbox_host") or DEFAULT_INBOX_HOST),
            inbox_port=port,
            hooks=hooks,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize Config to a JSON-compatible dictionary."""
        return {
            "t3_bin": self.t3_bin,
            "t3_base_dir": self.t3_base_dir,
            "t3_web_base_url": self.t3_web_base_url,
            "projects": copy.deepcopy(self.projects),
            "inbox_host": self.inbox_host,
            "inbox_port": self.inbox_port,
            "hooks": dict(self.hooks),
        }

    def effective_t3_bin(self) -> str:
        """Return effective t3 binary (T3_BIN env overrides config)."""
        env_bin = os.environ.get("T3_BIN", "").strip()
        return env_bin or self.t3_bin or DEFAULT_T3_BIN

    def effective_t3_base_dir(self) -> str:
        """Return effective T3CODE_HOME / --base-dir (env overrides config)."""
        env_dir = os.environ.get("T3CODE_HOME", "").strip()
        return env_dir or self.t3_base_dir


def load_config(config_path: Path | None = None) -> Config:
    """Load config from disk, returning defaults if file does not exist."""
    path = config_path or get_config_path()
    if not path.exists():
        return Config()
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        return Config()
    return Config.from_dict(data)


def save_config(cfg: Config, config_path: Path | None = None) -> Path:
    """Atomically write config.json to disk."""
    path = config_path or get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg.to_dict(), indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return path


def normalize_project_path(raw_path: str) -> str:
    """Resolve and normalize a filesystem path for project lookup."""
    return str(Path(raw_path).expanduser().resolve())


def add_project(cfg: Config, path: str, name: str | None = None) -> tuple[dict[str, str], bool]:
    """Register a project in cfg if not already present. Returns (entry, added)."""
    norm_path = normalize_project_path(path)
    proj_name = (name or Path(norm_path).name).strip() or norm_path
    for existing in cfg.projects:
        if existing["path"] == norm_path:
            if name and existing["name"] != proj_name:
                existing["name"] = proj_name
                return existing, True
            return existing, False
    entry = {"name": proj_name, "path": norm_path}
    cfg.projects.append(entry)
    return entry, True


def remove_project(cfg: Config, name_or_path: str) -> dict[str, str] | None:
    """Remove a project matching name or path from cfg."""
    target = name_or_path.strip()
    norm_target = normalize_project_path(target) if ("/" in target or target in (".", "..")) else None
    for idx, entry in enumerate(cfg.projects):
        if entry["name"] == target or entry["path"] == target or (norm_target and entry["path"] == norm_target):
            return cfg.projects.pop(idx)
    return None


def resolve_project(cfg: Config, ref: str | None = None, cwd: str | None = None) -> str:
    """Resolve a project reference (name, path, or cwd) to an absolute path string."""
    if ref:
        candidate = ref.strip()
        for entry in cfg.projects:
            if entry["name"].lower() == candidate.lower():
                return entry["path"]
        return normalize_project_path(candidate)

    cur = normalize_project_path(cwd or os.getcwd())
    # Match if cwd is inside a registered project (prefer deepest matching prefix)
    matches = [
        entry["path"]
        for entry in cfg.projects
        if cur == entry["path"] or cur.startswith(entry["path"].rstrip("/") + "/")
    ]
    if matches:
        return max(matches, key=len)
    if len(cfg.projects) == 1:
        return cfg.projects[0]["path"]
    return cur
