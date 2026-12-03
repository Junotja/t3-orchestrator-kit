"""Configuration management for t3-orchestrator-kit."""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_T3_BIN = "t3"
DEFAULT_T3_WEB_PORT = 3773
DEFAULT_INBOX_HOST = "127.0.0.1"
DEFAULT_INBOX_PORT = 3774


def has_path_separator(value: str) -> bool:
    """Return True if value contains POSIX, Windows, or OS-native path separators."""
    return "/" in value or "\\" in value or os.sep in value


def extract_project_name(raw_path: str) -> str:
    """Extract the final directory name cleanly for both POSIX and Windows paths."""
    cleaned = raw_path.strip().rstrip("/\\")
    if not cleaned:
        return raw_path
    parts = [p for p in re.split(r"[\\/]+", cleaned) if p]
    return parts[-1] if parts else raw_path


def is_path_within(child: str | Path, parent: str | Path) -> bool:
    """Return True if child equals or is inside parent directory."""
    try:
        c = Path(child).expanduser().resolve()
        p = Path(parent).expanduser().resolve()
    except OSError:
        return False
    return c.is_relative_to(p)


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
    t3_web_port: int = DEFAULT_T3_WEB_PORT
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
            name = str(entry.get("name") or extract_project_name(norm_path)).strip()
            projects.append({"name": name, "path": norm_path})

        raw_hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
        hooks = {"on_escalate_cmd": str(raw_hooks.get("on_escalate_cmd") or "")}

        try:
            port = int(data.get("inbox_port", DEFAULT_INBOX_PORT))
        except (TypeError, ValueError):
            port = DEFAULT_INBOX_PORT

        try:
            t3_web_port = int(data.get("t3_web_port", DEFAULT_T3_WEB_PORT))
        except (TypeError, ValueError):
            t3_web_port = DEFAULT_T3_WEB_PORT

        return cls(
            t3_bin=str(data.get("t3_bin") or DEFAULT_T3_BIN),
            t3_base_dir=str(data.get("t3_base_dir") or ""),
            t3_web_base_url=str(data.get("t3_web_base_url") or ""),
            t3_web_port=t3_web_port,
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
            "t3_web_port": self.t3_web_port,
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

    def effective_t3_web_base_url(self) -> str:
        """Return effective T3 Web URL override (T3_WEB_URL env overrides config)."""
        env_url = os.environ.get("T3_WEB_URL", "").strip()
        return (env_url or self.t3_web_base_url).strip().rstrip("/")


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
    proj_name = (name or extract_project_name(norm_path)).strip() or norm_path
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
    norm_target = (
        normalize_project_path(target)
        if (has_path_separator(target) or target in (".", ".."))
        else None
    )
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
        if is_path_within(cur, entry["path"])
    ]
    if matches:
        return max(matches, key=len)
    if len(cfg.projects) == 1:
        return cfg.projects[0]["path"]
    return cur


def init_project_workspace(
    cfg: Config,
    path: str,
    *,
    name: str | None = None,
    force: bool = False,
    save: bool = True,
) -> dict[str, Any]:
    """Validate project dir, copy `.orchestrator` templates, and register in cfg."""
    target_path = Path(path).expanduser().resolve()
    if not target_path.is_dir():
        raise FileNotFoundError(f"Project directory does not exist: {target_path}")

    orch_dir = target_path / ".orchestrator"
    orch_dir.mkdir(parents=True, exist_ok=True)
    tpl_dir = get_templates_dir()

    copied: list[str] = []
    skipped: list[str] = []
    for fname in ("POLICY.md", "WORKFLOW.md", "decisions.md"):
        src = tpl_dir / fname
        dst = orch_dir / fname
        if dst.exists() and not force:
            skipped.append(fname)
            continue
        if src.is_file():
            dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            copied.append(fname)

    entry, changed = add_project(cfg, str(target_path), name=name)
    if save and (changed or not get_config_path().exists()):
        save_config(cfg)

    return {
        "project": entry,
        "changed": changed,
        "orchestratorDir": str(orch_dir),
        "copied": copied,
        "skipped": skipped,
    }
