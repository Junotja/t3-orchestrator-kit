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
VALID_WORKER_MODES = ("project_default", "explicit", "inherit")
VALID_TRUST_MODES = ("strict", "balanced", "autonomous")
DEFAULT_TRUST_MODE = "strict"

_CONTRACT_PREFIX_RE = re.compile(
    r"^(?:[-*•]\s+|\d+[.)]\s+|\[[A-Za-z]\d+\]\s*[:\-：.]?\s*|[A-Za-z]\d+(?:\s*[:\-：.]\s*|\s+))"
)


def normalize_trust_mode(raw: Any, *, allow_empty: bool = False) -> str:
    """Normalize and validate trust mode ('strict' | 'balanced' | 'autonomous')."""
    cleaned = str(raw if raw is not None else "").strip().lower()
    if not cleaned:
        return "" if allow_empty else DEFAULT_TRUST_MODE
    if cleaned not in VALID_TRUST_MODES:
        raise ValueError(f"trust_mode must be one of {VALID_TRUST_MODES}, got '{cleaned}'")
    return cleaned


def _strip_contract_prefix(text: str) -> str:
    cleaned = text.strip()
    while cleaned:
        nxt = _CONTRACT_PREFIX_RE.sub("", cleaned, count=1).strip()
        if nxt == cleaned:
            break
        cleaned = nxt
    return cleaned


def normalize_contract_items(raw: Any, prefix: str) -> list[dict[str, str]]:
    """Normalize multi-line text or item lists into [{'id': 'R1', 'text': '...'}, ...]."""
    if raw is None or raw == "":
        return []
    pref = prefix.strip().upper() or "R"

    if isinstance(raw, str):
        raw_items: list[Any] = [line for line in raw.splitlines()]
    elif isinstance(raw, (list, tuple)):
        raw_items = list(raw)
    else:
        raise ValueError(f"Unsupported contract items format: {type(raw).__name__}")

    normalized: list[dict[str, str]] = []
    used_ids: set[str] = set()
    counter = 1

    for entry in raw_items:
        explicit_id = ""
        if isinstance(entry, dict):
            raw_id = str(entry.get("id") or "").strip().upper()
            if raw_id and re.fullmatch(r"[A-Z][A-Z0-9_-]*", raw_id):
                explicit_id = raw_id
            raw_text = str(entry.get("text") or entry.get("label") or entry.get("description") or "")
            cleaned = _strip_contract_prefix(raw_text) if not explicit_id else raw_text.strip()
        else:
            cleaned = _strip_contract_prefix(str(entry))

        if not cleaned:
            continue

        if explicit_id and explicit_id not in used_ids:
            item_id = explicit_id
        else:
            while True:
                candidate = f"{pref}{counter}"
                counter += 1
                if candidate not in used_ids:
                    item_id = candidate
                    break
        used_ids.add(item_id)
        normalized.append({"id": item_id, "text": cleaned})

    return normalized


def default_orchestrator_model() -> dict[str, Any]:
    """Return an empty orchestrator model selection."""
    return {"provider": "", "model": "", "options": []}


def default_worker_model() -> dict[str, Any]:
    """Return default worker model policy (follow T3 project default)."""
    return {"mode": "project_default", "provider": "", "model": "", "options": []}


def parse_option_strings(raw: Any) -> list[str]:
    """Normalize options from list/dict/CSV string into deduplicated ['k=v', ...] list."""
    items: list[str] = []
    if raw is None or raw == "":
        return []
    if isinstance(raw, dict):
        for k, v in raw.items():
            key = str(k).strip()
            if not key:
                continue
            if isinstance(v, bool):
                val = "true" if v else "false"
            else:
                val = str(v).strip()
            items.append(f"{key}={val}")
    elif isinstance(raw, str):
        for part in re.split(r"[\n,]+", raw):
            cleaned = part.strip()
            if cleaned:
                items.append(cleaned)
    elif isinstance(raw, (list, tuple)):
        for entry in raw:
            cleaned = str(entry).strip()
            if cleaned:
                items.append(cleaned)
    else:
        raise ValueError(f"Unsupported options format: {type(raw).__name__}")

    dedup: dict[str, str] = {}
    for opt in items:
        key, sep, val = opt.partition("=")
        k_clean = key.strip()
        v_clean = val.strip()
        if not sep or not k_clean or not v_clean:
            raise ValueError(f"Option must be formatted as key=value, got: '{opt}'")
        dedup[k_clean] = f"{k_clean}={v_clean}"
    return list(dedup.values())


def options_list_to_dict(options: list[str]) -> dict[str, Any]:
    """Convert ['k=v', ...] into a typed JSON dict (booleans parsed, others string)."""
    result: dict[str, Any] = {}
    for opt in options:
        key, sep, val = str(opt).partition("=")
        k_clean = key.strip()
        v_clean = val.strip()
        if not sep or not k_clean:
            continue
        low = v_clean.lower()
        if low == "true":
            result[k_clean] = True
        elif low == "false":
            result[k_clean] = False
        else:
            result[k_clean] = v_clean
    return result


def validate_model_spec(
    provider: str,
    model: str,
    options: list[str],
    *,
    label: str = "model",
) -> None:
    """Validate T3 CLI / delegate_task model pairing constraints."""
    prov = provider.strip()
    mod = model.strip()
    for opt in options:
        key, sep, val = str(opt).partition("=")
        if not sep or not key.strip() or not val.strip():
            raise ValueError(f"{label}: invalid option '{opt}', expected key=value")
    if prov and not mod:
        raise ValueError(f"{label}: provider '{prov}' requires a model")
    if options and (not prov or not mod):
        raise ValueError(f"{label}: options require both provider and model")


def normalize_orchestrator_model(raw: Any) -> dict[str, Any]:
    """Normalize and validate an orchestrator_model configuration block."""
    if raw is None:
        return default_orchestrator_model()
    if not isinstance(raw, dict):
        raise ValueError("orchestrator_model must be an object")
    provider = str(raw.get("provider") or "").strip()
    model = str(raw.get("model") or "").strip()
    options = parse_option_strings(raw.get("options"))
    validate_model_spec(provider, model, options, label="orchestrator_model")
    return {"provider": provider, "model": model, "options": options}


def normalize_worker_model(raw: Any) -> dict[str, Any]:
    """Normalize and validate a worker_model configuration block."""
    if raw is None:
        return default_worker_model()
    if not isinstance(raw, dict):
        raise ValueError("worker_model must be an object")
    mode = str(raw.get("mode") or "project_default").strip()
    if mode not in VALID_WORKER_MODES:
        raise ValueError(f"worker_model.mode must be one of {VALID_WORKER_MODES}, got '{mode}'")
    provider = str(raw.get("provider") or "").strip()
    model = str(raw.get("model") or "").strip()
    options = parse_option_strings(raw.get("options"))
    if mode == "explicit" and (not provider or not model):
        raise ValueError("worker_model: explicit mode requires both provider and model")
    if provider or model or options:
        validate_model_spec(provider, model, options, label="worker_model")
    return {"mode": mode, "provider": provider, "model": model, "options": options}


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
    orchestrator_model: dict[str, Any] = field(default_factory=default_orchestrator_model)
    worker_model: dict[str, Any] = field(default_factory=default_worker_model)
    trust_mode: str = DEFAULT_TRUST_MODE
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

        orch_model = normalize_orchestrator_model(data.get("orchestrator_model"))
        wrk_model = normalize_worker_model(data.get("worker_model"))
        trust_mode = normalize_trust_mode(data.get("trust_mode"))

        return cls(
            t3_bin=str(data.get("t3_bin") or DEFAULT_T3_BIN),
            t3_base_dir=str(data.get("t3_base_dir") or ""),
            t3_web_base_url=str(data.get("t3_web_base_url") or ""),
            t3_web_port=t3_web_port,
            orchestrator_model=orch_model,
            worker_model=wrk_model,
            trust_mode=trust_mode,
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
            "orchestrator_model": copy.deepcopy(self.orchestrator_model),
            "worker_model": copy.deepcopy(self.worker_model),
            "trust_mode": self.trust_mode,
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


def _atomic_write_text(path: Path, payload: str, prefix: str = ".tmp-") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return path


def save_config(cfg: Config, config_path: Path | None = None) -> Path:
    """Atomically write config.json to disk."""
    path = config_path or get_config_path()
    payload = json.dumps(cfg.to_dict(), indent=2, ensure_ascii=False) + "\n"
    return _atomic_write_text(path, payload, prefix=".config-")


def get_project_models_path(project_path: str) -> Path:
    """Return `<project>/.orchestrator/models.json`."""
    return Path(normalize_project_path(project_path)) / ".orchestrator" / "models.json"


def load_project_model_overrides(project_path: str) -> dict[str, Any]:
    """Load optional per-project model overrides from `.orchestrator/models.json`."""
    if not project_path:
        return {}
    path = get_project_models_path(project_path)
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    if "orchestrator_model" in data:
        out["orchestrator_model"] = normalize_orchestrator_model(data["orchestrator_model"])
    if "worker_model" in data:
        out["worker_model"] = normalize_worker_model(data["worker_model"])
    return out


def save_project_model_overrides(project_path: str, data: dict[str, Any]) -> Path:
    """Atomically write per-project model overrides into `.orchestrator/models.json`."""
    path = get_project_models_path(project_path)
    existing = load_project_model_overrides(project_path)
    merged = dict(existing)
    if "orchestrator_model" in data:
        if data["orchestrator_model"] is None:
            merged.pop("orchestrator_model", None)
        else:
            merged["orchestrator_model"] = normalize_orchestrator_model(data["orchestrator_model"])
    if "worker_model" in data:
        if data["worker_model"] is None:
            merged.pop("worker_model", None)
        else:
            merged["worker_model"] = normalize_worker_model(data["worker_model"])
    payload = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
    return _atomic_write_text(path, payload, prefix=".models-")


def resolve_effective_models(
    cfg: Config,
    project_path: str = "",
    *,
    task_provider: str = "",
    task_model: str = "",
    task_options: list[str] | None = None,
) -> dict[str, Any]:
    """Resolve effective orchestrator & worker models with precedence: task > project > global."""
    orch_spec = copy.deepcopy(cfg.orchestrator_model)
    orch_source = "global" if (orch_spec.get("provider") or orch_spec.get("model")) else "none"

    wrk_spec = copy.deepcopy(cfg.worker_model)
    wrk_source = "global"

    proj_overrides = load_project_model_overrides(project_path) if project_path else {}
    if "orchestrator_model" in proj_overrides:
        proj_orch = proj_overrides["orchestrator_model"]
        if proj_orch.get("provider") or proj_orch.get("model"):
            orch_spec = copy.deepcopy(proj_orch)
            orch_source = "project"
        elif proj_orch.get("options"):
            orch_spec["options"] = list(proj_orch["options"])
            orch_source = "project"

    if "worker_model" in proj_overrides:
        wrk_spec = copy.deepcopy(proj_overrides["worker_model"])
        wrk_source = "project"

    t_prov = task_provider.strip()
    t_mod = task_model.strip()
    t_opts = parse_option_strings(task_options) if task_options is not None else None

    if t_prov and t_mod:
        orch_spec = {"provider": t_prov, "model": t_mod, "options": list(t_opts or [])}
        orch_source = "task"
    elif t_prov and not t_mod:
        raise ValueError(f"task_model: provider '{t_prov}' requires a model")
    elif t_mod and not t_prov:
        carried_opts = (
            list(t_opts)
            if t_opts is not None
            else (list(orch_spec["options"]) if t_mod == orch_spec.get("model") else [])
        )
        orch_spec = {"provider": orch_spec.get("provider", ""), "model": t_mod, "options": carried_opts}
        orch_source = "task"
    elif t_opts:
        orch_spec["options"] = list(t_opts)
        orch_source = "task"

    validate_model_spec(
        orch_spec.get("provider", ""),
        orch_spec.get("model", ""),
        orch_spec.get("options", []),
        label="orchestrator_model",
    )

    preview: dict[str, Any] | None = None
    if wrk_spec.get("mode") in ("explicit", "project_default") and wrk_spec.get("provider") and wrk_spec.get("model"):
        preview = {
            "providerInstanceId": wrk_spec["provider"],
            "model": wrk_spec["model"],
            "options": options_list_to_dict(wrk_spec.get("options") or []),
        }

    return {
        "orchestrator_model": orch_spec,
        "worker_model": wrk_spec,
        "delegate_target_preview": preview,
        "sources": {"orchestrator": orch_source, "worker": wrk_source},
    }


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
