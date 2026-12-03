"""Single anti-corruption layer wrapping the official `t3` CLI `--json` contract."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

from .config import extract_project_name, has_path_separator


REQUIRED_THREAD_LIST_KEYS = ("threadId", "status", "title", "parentThreadId")


def parse_t3_thread_link(thread: dict[str, Any]) -> tuple[str, str]:
    """Extract (environmentId, threadId) from a T3 thread summary or link."""
    raw_link = str(thread.get("link") or "").strip()
    fallback_tid = str(thread.get("threadId") or "").strip()
    if raw_link:
        parsed = urllib.parse.urlsplit(raw_link)
        path = parsed.path or ""
        # Handle t3code://threads/<env>/<tid> where netloc is "threads"
        if parsed.scheme == "t3code" and parsed.netloc == "threads":
            path = f"/threads{path}"
        m_threads = re.match(r"^/threads/([^/?#]+)/([^/?#]+)", path)
        if m_threads:
            return m_threads.group(1), m_threads.group(2)
        m_direct = re.match(r"^/([^/?#]+)/([^/?#]+)$", path)
        if m_direct and m_direct.group(1) != "threads":
            return m_direct.group(1), m_direct.group(2)
    return "", fallback_tid


def build_thread_links(thread: dict[str, Any], t3_web_base_url: str = "") -> dict[str, str]:
    """Build exact local Web route (`/<envId>/<threadId>`), desktop URI, and configured webLink."""
    env_id, tid = parse_t3_thread_link(thread)
    local_path = f"/{env_id}/{tid}" if (env_id and tid) else ""
    desktop_link = f"t3code://threads/{env_id}/{tid}" if (env_id and tid) else ""
    cloud_link = str(thread.get("link") or "")
    base = t3_web_base_url.strip().rstrip("/")
    if base:
        web_link = f"{base}{local_path}" if local_path else base
    else:
        web_link = ""
    return {
        "environmentId": env_id,
        "localPath": local_path,
        "webLink": web_link,
        "desktopLink": desktop_link,
        "cloudLink": cloud_link,
    }


class T3AdapterError(RuntimeError):
    """Raised when invoking the `t3` CLI fails or returns unexpected output."""

    def __init__(self, message: str, returncode: int = -1, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class T3Adapter:
    """Anti-corruption facade over the official `t3` CLI."""

    def __init__(self, t3_bin: str = "t3", base_dir: str = "", timeout_s: int = 30) -> None:
        self.t3_bin = t3_bin or "t3"
        self.base_dir = base_dir or ""
        self.timeout_s = timeout_s

    def _resolve_bin(self) -> str | None:
        if has_path_separator(self.t3_bin):
            candidate = Path(self.t3_bin).expanduser()
            return str(candidate) if candidate.is_file() else None
        return shutil.which(self.t3_bin)

    def _build_cmd(
        self,
        subcmd: list[str],
        flags: list[str] | None = None,
        positionals: list[str] | None = None,
    ) -> list[str]:
        exe = self._resolve_bin() or self.t3_bin
        cmd = [exe, *subcmd]
        if self.base_dir:
            cmd.extend(["--base-dir", self.base_dir])
        if flags:
            cmd.extend(flags)
        if positionals:
            cmd.extend(positionals)
        return cmd

    def _run_json(
        self,
        subcmd: list[str],
        flags: list[str] | None = None,
        positionals: list[str] | None = None,
        stdin_text: str | None = None,
        timeout_s: int | None = None,
    ) -> Any:
        cmd = self._build_cmd(subcmd, flags=flags, positionals=positionals)
        try:
            proc = subprocess.run(
                cmd,
                input=stdin_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s or self.timeout_s,
                check=False,
            )
        except FileNotFoundError as exc:
            raise T3AdapterError(f"t3 binary not found: {self.t3_bin}", returncode=127) from exc
        except subprocess.TimeoutExpired as exc:
            raise T3AdapterError(
                f"t3 command timed out after {timeout_s or self.timeout_s}s: {' '.join(cmd)}",
                returncode=124,
            ) from exc

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            detail = stderr or stdout or f"exit code {proc.returncode}"
            raise T3AdapterError(
                f"t3 command failed ({proc.returncode}): {detail}",
                returncode=proc.returncode,
                stderr=stderr,
            )

        if not stdout:
            raise T3AdapterError(f"t3 returned empty output for: {' '.join(cmd)}", returncode=0)

        try:
            return json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise T3AdapterError(
                f"t3 returned invalid JSON: {exc}; output={stdout[:300]}",
                returncode=0,
                stderr=stderr,
            ) from exc

    def status(self) -> dict[str, Any]:
        """Call `t3 status --json`."""
        data = self._run_json(["status"], flags=["--json"])
        if not isinstance(data, dict):
            raise T3AdapterError(f"Expected dict from `t3 status --json`, got {type(data).__name__}")
        return data

    def list_threads(self, project: str) -> list[dict[str, Any]]:
        """Call `t3 thread list --project <project> --json` and normalize entries."""
        data = self._run_json(["thread", "list"], flags=["--project", project, "--json"])
        if not isinstance(data, list):
            raise T3AdapterError(f"Expected list from `t3 thread list --json`, got {type(data).__name__}")
        return [self._normalize_thread_summary(item) for item in data if isinstance(item, dict)]

    def list_all_threads(
        self, projects: list[dict[str, str]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """List threads across registered projects, isolating per-project failures."""
        all_threads: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        seen_ids: set[str] = set()

        for proj in projects:
            proj_path = proj["path"]
            proj_name = proj.get("name") or extract_project_name(proj_path)
            try:
                rows = self.list_threads(proj_path)
            except T3AdapterError as exc:
                errors.append({"project": proj_name, "path": proj_path, "error": str(exc)})
                continue
            for row in rows:
                tid = str(row.get("threadId") or "")
                if tid and tid in seen_ids:
                    continue
                if tid:
                    seen_ids.add(tid)
                enriched = dict(row)
                enriched["_projectName"] = proj_name
                enriched["_projectPath"] = proj_path
                all_threads.append(enriched)

        all_threads.sort(key=lambda item: str(item.get("updatedAt") or ""), reverse=True)
        return all_threads, errors

    def show_thread(self, thread_id: str, messages: int = 8) -> dict[str, Any]:
        """Call `t3 thread show <thread_id> --messages <messages> --json`."""
        data = self._run_json(
            ["thread", "show"],
            flags=["--messages", str(messages), "--json"],
            positionals=[thread_id],
        )
        if not isinstance(data, dict) or not isinstance(data.get("thread"), dict):
            raise T3AdapterError("Expected {thread, messages} object from `t3 thread show --json`")
        thread = self._normalize_thread_summary(data["thread"])
        raw_msgs = data.get("messages")
        msgs = [m for m in raw_msgs if isinstance(m, dict)] if isinstance(raw_msgs, list) else []
        return {"thread": thread, "messages": msgs}

    def start_thread(
        self,
        project: str,
        message: str,
        *,
        title: str | None = None,
        worktree: str | None = None,
        branch: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        options: list[str] | None = None,
        wait: bool = False,
        timeout_s: int | None = None,
    ) -> dict[str, Any]:
        """Start a thread via `t3 thread start` passing message via stdin (`-`)."""
        flags: list[str] = ["--json"]
        if title:
            flags.extend(["--title", title])
        if worktree:
            flags.extend(["--worktree", worktree])
        if branch:
            flags.extend(["--branch", branch])
        if provider:
            flags.extend(["--provider", provider])
        if model:
            flags.extend(["--model", model])
        for opt in options or []:
            flags.extend(["--option", opt])
        if wait:
            flags.append("--wait")

        data = self._run_json(
            ["thread", "start"],
            flags=flags,
            positionals=[project, "-"],
            stdin_text=message,
            timeout_s=timeout_s or (600 if wait else self.timeout_s),
        )
        return self._normalize_action_result(data)

    def send_message(
        self,
        thread_id: str,
        message: str,
        *,
        wait: bool = False,
        timeout_s: int | None = None,
    ) -> dict[str, Any]:
        """Send a message to an existing thread via `t3 thread send` using stdin (`-`)."""
        flags: list[str] = ["--json"]
        if wait:
            flags.append("--wait")

        data = self._run_json(
            ["thread", "send"],
            flags=flags,
            positionals=[thread_id, "-"],
            stdin_text=message,
            timeout_s=timeout_s or (600 if wait else self.timeout_s),
        )
        return self._normalize_action_result(data)

    @staticmethod
    def _normalize_thread_summary(raw: dict[str, Any]) -> dict[str, Any]:
        norm = dict(raw)
        norm.setdefault("threadId", "")
        norm.setdefault("projectId", "")
        norm.setdefault("title", "(untitled)")
        norm.setdefault("link", "")
        norm.setdefault("status", "unknown")
        norm.setdefault("model", "")
        norm.setdefault("providerInstanceId", "")
        norm.setdefault("parentThreadId", None)
        norm.setdefault("relationshipToParent", None)
        norm.setdefault("pendingRequestCount", 0)
        norm.setdefault("pendingBackgroundTasks", [])
        norm.setdefault("blockedOnThreadWait", False)
        norm.setdefault("settled", False)
        norm.setdefault("updatedAt", "")
        norm.setdefault("createdAt", "")
        return norm

    @staticmethod
    def _normalize_action_result(data: Any) -> dict[str, Any]:
        if isinstance(data, dict):
            result = dict(data)
            if "threadId" not in result and isinstance(result.get("thread"), dict):
                result["threadId"] = result["thread"].get("threadId", "")
            return result
        if isinstance(data, str):
            return {"threadId": data}
        return {"raw": data}

    @staticmethod
    def resolve_thread_ref(ref: str, threads: list[dict[str, Any]]) -> dict[str, Any]:
        """Resolve a full UUID or unique prefix against a list of threads."""
        needle = ref.strip()
        if not needle:
            raise T3AdapterError("Thread reference cannot be empty")

        for item in threads:
            if str(item.get("threadId") or "") == needle:
                return item

        lowered = needle.lower()
        matches = [
            item
            for item in threads
            if str(item.get("threadId") or "").lower().startswith(lowered)
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            preview = ", ".join(str(m.get("threadId"))[:8] for m in matches[:5])
            raise T3AdapterError(f"Ambiguous thread prefix '{needle}': matches {preview}")
        raise T3AdapterError(f"Thread '{needle}' not found in registered projects")

    @staticmethod
    def build_thread_tree(threads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Build a parent->child forest sorted newest-first at each level."""
        by_id: dict[str, dict[str, Any]] = {}
        nodes: dict[str, dict[str, Any]] = {}
        for item in threads:
            tid = str(item.get("threadId") or "")
            if not tid:
                continue
            by_id[tid] = item
            nodes[tid] = {"thread": item, "children": []}

        roots: list[dict[str, Any]] = []
        for item in threads:
            tid = str(item.get("threadId") or "")
            if not tid:
                continue
            parent_id = item.get("parentThreadId")
            if isinstance(parent_id, str) and parent_id in nodes and parent_id != tid:
                nodes[parent_id]["children"].append(nodes[tid])
            else:
                roots.append(nodes[tid])

        def sort_subtree(node: dict[str, Any]) -> None:
            node["children"].sort(key=lambda ch: str(ch["thread"].get("updatedAt") or ""), reverse=True)
            for child in node["children"]:
                sort_subtree(child)

        roots.sort(key=lambda r: str(r["thread"].get("updatedAt") or ""), reverse=True)
        for root in roots:
            sort_subtree(root)
        return roots

    def find_native_pending_threads(self, threads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Inspect active threads via `show_thread` to catch native pendingRequestCount > 0."""
        pending: list[dict[str, Any]] = []
        active_statuses = {"running", "waiting", "preparing", "starting"}
        for item in threads:
            tid = str(item.get("threadId") or "")
            if not tid:
                continue
            status = str(item.get("status") or "").lower()
            raw_pending = int(item.get("pendingRequestCount") or 0)
            if raw_pending > 0:
                enriched = dict(item)
                pending.append(enriched)
                continue
            if status not in active_statuses:
                continue
            try:
                detail = self.show_thread(tid, messages=1)
            except T3AdapterError:
                continue
            th = detail.get("thread") or {}
            count = int(th.get("pendingRequestCount") or 0)
            if count > 0:
                enriched = dict(item)
                enriched.update(th)
                pending.append(enriched)
        return pending

    def doctor(self, sample_project: str | None = None) -> dict[str, Any]:
        """Run read-only upgrade compatibility smoke checks against `t3` CLI."""
        checks: list[dict[str, Any]] = []

        resolved = self._resolve_bin()
        checks.append(
            {
                "name": "t3_binary",
                "ok": bool(resolved),
                "detail": resolved or f"Binary '{self.t3_bin}' not found in PATH",
            }
        )
        if not resolved:
            return {"ok": False, "checks": checks}

        try:
            st = self.status()
            has_keys = all(k in st for k in ("service", "connect", "lan"))
            checks.append(
                {
                    "name": "t3_status_schema",
                    "ok": has_keys,
                    "detail": (
                        f"service.installed={st.get('service', {}).get('installed')}, "
                        f"lan.enabled={st.get('lan', {}).get('enabled')}"
                        if has_keys
                        else f"Missing expected keys in status: {sorted(st.keys())}"
                    ),
                }
            )
        except T3AdapterError as exc:
            checks.append({"name": "t3_status_schema", "ok": False, "detail": str(exc)})
            return {"ok": False, "checks": checks}

        if sample_project:
            try:
                rows = self.list_threads(sample_project)
                if not rows:
                    checks.append(
                        {
                            "name": "t3_thread_list_schema",
                            "ok": True,
                            "detail": f"0 threads in {sample_project} (list schema valid)",
                        }
                    )
                else:
                    first = rows[0]
                    missing = [k for k in REQUIRED_THREAD_LIST_KEYS if k not in first]
                    checks.append(
                        {
                            "name": "t3_thread_list_schema",
                            "ok": not missing,
                            "detail": (
                                f"{len(rows)} thread(s) found; schema keys ok"
                                if not missing
                                else f"Missing keys: {missing}"
                            ),
                        }
                    )
                    first_id = str(first.get("threadId") or "")
                    if first_id:
                        detail_obj = self.show_thread(first_id, messages=1)
                        th = detail_obj["thread"]
                        show_ok = "pendingRequestCount" in th and isinstance(detail_obj["messages"], list)
                        checks.append(
                            {
                                "name": "t3_thread_show_schema",
                                "ok": show_ok,
                                "detail": (
                                    f"thread {first_id[:8]} show ok (pendingRequestCount={th.get('pendingRequestCount')})"
                                    if show_ok
                                    else "Missing pendingRequestCount or messages list"
                                ),
                            }
                        )
            except T3AdapterError as exc:
                checks.append({"name": "t3_thread_list_schema", "ok": False, "detail": str(exc)})

        overall_ok = all(bool(item["ok"]) for item in checks)
        return {"ok": overall_ok, "checks": checks}
