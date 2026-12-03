"""Lightweight same-origin `/inbox` HTTP server for mobile & remote approval."""

from __future__ import annotations

import hmac
import http.cookies
import json
import os
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .beads_adapter import BeadsAdapter
from .config import (
    Config,
    DEFAULT_T3_WEB_PORT,
    add_project,
    extract_project_name,
    get_web_dir,
    init_project_workspace,
    load_config,
    normalize_orchestrator_model,
    normalize_trust_mode,
    normalize_worker_model,
    parse_option_strings,
    remove_project,
    resolve_project,
    save_config,
)
from .store import (
    OrchestratorStore,
    StoreError,
    VALID_TASK_STATUSES,
    build_clause_tracker,
    dispatch_task_to_t3,
    format_escalation_resume_message,
    utc_now_iso,
)
from .t3_adapter import T3Adapter, T3AdapterError, build_thread_links


MAX_BODY_BYTES = 1024 * 1024  # 1 MiB
THREAD_CACHE_TTL_S = 2.0


def _strip_subpath(raw_path: str) -> tuple[str, dict[str, list[str]]]:
    parsed = urllib.parse.urlsplit(raw_path)
    path = parsed.path or "/"
    query = urllib.parse.parse_qs(parsed.query)
    if path == "/inbox" or path == "/inbox/":
        return "/", query
    if path.startswith("/inbox/api/"):
        return path[len("/inbox"):], query
    return path, query


def _enrich_thread(thread: dict[str, Any], t3_web_base_url: str) -> dict[str, Any]:
    links = build_thread_links(thread, t3_web_base_url)
    thread.update(links)
    return thread


class InboxServer(ThreadingHTTPServer):
    """HTTP server exposing `/inbox` UI and JSON approval/task/fleet APIs."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        config: Config | None = None,
        config_path: Path | None = None,
        store: OrchestratorStore | None = None,
        adapter: T3Adapter | None = None,
        beads: BeadsAdapter | None = None,
        token: str = "",
        t3_web_base_url: str = "",
        web_dir: Path | None = None,
    ) -> None:
        self._injected_config = config
        self.config_path = config_path
        cfg = config or load_config(config_path)
        self.store = store or OrchestratorStore(config=cfg)
        self.adapter = adapter or T3Adapter(
            t3_bin=cfg.effective_t3_bin(),
            base_dir=cfg.effective_t3_base_dir(),
        )
        self.beads = beads or BeadsAdapter()
        self.token = token or ""
        self.t3_web_base_url_override = t3_web_base_url.strip().rstrip("/")
        self.web_dir = web_dir or get_web_dir()

        self._cache_lock = threading.Lock()
        self._cache_ts = 0.0
        self._cached_threads: list[dict[str, Any]] = []
        self._cached_errors: list[dict[str, str]] = []

        super().__init__(server_address, InboxRequestHandler)

    def current_config(self) -> Config:
        return self._injected_config if self._injected_config is not None else load_config(self.config_path)

    def save_runtime_config(self, cfg: Config) -> None:
        if self._injected_config is not None:
            self._injected_config = cfg
            if self.config_path is not None:
                save_config(cfg, self.config_path)
            return
        save_config(cfg, self.config_path)

    def effective_t3_web_base_url(self, cfg: Config | None = None) -> str:
        active = cfg or self.current_config()
        return self.t3_web_base_url_override or active.effective_t3_web_base_url()

    def invalidate_cache(self) -> None:
        with self._cache_lock:
            self._cache_ts = 0.0

    def get_threads_cached(self) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        cfg = self.current_config()
        t3_base = self.effective_t3_web_base_url(cfg)
        now = time.monotonic()
        with self._cache_lock:
            if (now - self._cache_ts) < THREAD_CACHE_TTL_S and self._cache_ts > 0.0:
                return list(self._cached_threads), list(self._cached_errors)

        projects = list(cfg.projects)
        if not projects:
            fallback = resolve_project(cfg, None)
            projects = [{"name": extract_project_name(fallback), "path": fallback}]
        threads, errors = self.adapter.list_all_threads(projects)
        for th in threads:
            _enrich_thread(th, t3_base)

        with self._cache_lock:
            self._cached_threads = list(threads)
            self._cached_errors = list(errors)
            self._cache_ts = time.monotonic()
        return threads, errors


class InboxRequestHandler(BaseHTTPRequestHandler):
    """Request handler for `/inbox` HTML UI and `/api/*` JSON routes."""

    server: InboxServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html_path: Path) -> None:
        if not html_path.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "web/index.html not found"})
            return
        body = html_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError("Request body too large or invalid")
        if length == 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _is_authorized(self) -> bool:
        expected = self.server.token
        if not expected:
            return True

        auth_hdr = self.headers.get("Authorization", "")
        if auth_hdr.startswith("Bearer "):
            candidate = auth_hdr[len("Bearer "):].strip()
            if hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8")):
                return True

        hdr_token = self.headers.get("X-T3-Orch-Token", "").strip()
        if hdr_token and hmac.compare_digest(hdr_token.encode("utf-8"), expected.encode("utf-8")):
            return True

        cookie_hdr = self.headers.get("Cookie", "")
        if cookie_hdr:
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(cookie_hdr)
            except http.cookies.CookieError:
                jar = http.cookies.SimpleCookie()
            morsel = jar.get("t3_orch_token")
            if morsel and hmac.compare_digest(morsel.value.encode("utf-8"), expected.encode("utf-8")):
                return True

        return False

    def _require_auth(self) -> bool:
        if self._is_authorized():
            return True
        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {"ok": False, "error": "Unauthorized", "authRequired": True},
        )
        return False

    def do_GET(self) -> None:  # noqa: N802
        path, query = _strip_subpath(self.path)

        if path == "/":
            self._send_html(self.server.web_dir / "index.html")
            return

        if path == "/api/health":
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "authRequired": bool(self.server.token), "serverTime": utc_now_iso()},
            )
            return

        if not path.startswith("/api/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Not found: {path}"})
            return

        if not self._require_auth():
            return

        if path == "/api/overview":
            self._handle_overview()
            return

        if path == "/api/settings":
            cfg = self.server.current_config()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "t3WebBaseUrl": self.server.effective_t3_web_base_url(cfg),
                    "t3WebPort": cfg.t3_web_port,
                    "inboxPort": self.server.server_address[1],
                    "orchestratorModel": cfg.orchestrator_model,
                    "workerModel": cfg.worker_model,
                    "trustMode": cfg.trust_mode,
                },
            )
            return

        if path == "/api/projects":
            cfg = self.server.current_config()
            self._send_json(HTTPStatus.OK, {"ok": True, "projects": cfg.projects})
            return

        if path == "/api/tasks":
            status = (query.get("status") or ["all"])[0]
            project = (query.get("project") or [""])[0] or None
            limit = int((query.get("limit") or ["100"])[0])
            items = self.server.store.list_tasks(status=status, project_path=project, limit=limit)
            self._send_json(HTTPStatus.OK, {"ok": True, "tasks": items})
            return

        if path.startswith("/api/tasks/") and path.endswith("/audit"):
            task_id = urllib.parse.unquote(path[len("/api/tasks/"):-len("/audit")]).strip("/")
            messages = max(1, min(50, int((query.get("messages") or ["8"])[0])))
            self._handle_audit(task_id=task_id, messages_limit=messages)
            return

        if path == "/api/interactions":
            project = (query.get("project") or [""])[0] or None
            task_id = (query.get("task_id") or query.get("taskId") or [""])[0] or None
            parent_tid = (query.get("parent_thread_id") or query.get("parentThreadId") or [""])[0] or None
            kind = (query.get("kind") or [""])[0] or None
            limit = max(1, min(500, int((query.get("limit") or ["100"])[0])))
            try:
                items = self.server.store.list_interactions(
                    project_path=project,
                    task_id=task_id,
                    parent_thread_id=parent_tid,
                    kind=kind,
                    limit=limit,
                    ascending=True,
                )
            except StoreError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "interactions": items})
            return

        if path == "/api/escalations":
            status = (query.get("status") or ["pending"])[0]
            project = (query.get("project") or [""])[0] or None
            limit = int((query.get("limit") or ["50"])[0])
            items = self.server.store.list_escalations(status=status, project_path=project, limit=limit)
            self._send_json(HTTPStatus.OK, {"ok": True, "escalations": items})
            return

        if path == "/api/decisions":
            project = (query.get("project") or [""])[0] or None
            limit = int((query.get("limit") or ["50"])[0])
            items = self.server.store.list_decisions(project_path=project, limit=limit)
            self._send_json(HTTPStatus.OK, {"ok": True, "decisions": items})
            return

        if path.startswith("/api/threads/") and path.endswith("/audit"):
            tid = urllib.parse.unquote(path[len("/api/threads/"):-len("/audit")]).strip("/")
            messages = max(1, min(50, int((query.get("messages") or ["8"])[0])))
            self._handle_audit(thread_id=tid, messages_limit=messages)
            return

        if path.startswith("/api/threads/"):
            tid = urllib.parse.unquote(path[len("/api/threads/"):]).strip("/")
            if not tid:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing thread id"})
                return
            messages = int((query.get("messages") or ["10"])[0])
            try:
                detail = self.server.adapter.show_thread(tid, messages=messages)
                cfg = self.server.current_config()
                _enrich_thread(detail["thread"], self.server.effective_t3_web_base_url(cfg))
                self._send_json(HTTPStatus.OK, {"ok": True, **detail})
            except T3AdapterError as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown endpoint: {path}"})

    def do_POST(self) -> None:  # noqa: N802
        path, _ = _strip_subpath(self.path)

        if path == "/api/auth":
            try:
                body = self._read_json_body()
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            candidate = str(body.get("token") or "").strip()
            expected = self.server.token
            if expected and not hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8")):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid token"})
                return
            headers = (
                {"Set-Cookie": f"t3_orch_token={expected}; Path=/; HttpOnly; SameSite=Strict"}
                if expected
                else None
            )
            self._send_json(HTTPStatus.OK, {"ok": True}, extra_headers=headers)
            return

        if not path.startswith("/api/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Not found: {path}"})
            return

        if not self._require_auth():
            return

        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        if path == "/api/settings":
            self._handle_update_settings(body)
            return

        if path == "/api/projects":
            self._handle_add_project(body)
            return

        if path == "/api/projects/remove":
            self._handle_remove_project(body)
            return

        if path == "/api/tasks":
            self._handle_create_task(body)
            return

        if path == "/api/interactions":
            self._handle_create_interaction(body)
            return

        if path.startswith("/api/tasks/") and path.endswith("/dispatch"):
            task_id = path[len("/api/tasks/"):-len("/dispatch")].strip("/")
            self._handle_dispatch_task(task_id, body)
            return

        if path.startswith("/api/tasks/") and path.endswith("/status"):
            task_id = path[len("/api/tasks/"):-len("/status")].strip("/")
            self._handle_update_task_status(task_id, body)
            return

        if path.startswith("/api/tasks/") and path.endswith("/delete"):
            task_id = path[len("/api/tasks/"):-len("/delete")].strip("/")
            self._handle_delete_task(task_id)
            return

        if path.startswith("/api/escalations/") and path.endswith("/resolve"):
            esc_id = path[len("/api/escalations/"):-len("/resolve")].strip("/")
            self._handle_resolve_escalation(esc_id, body)
            return

        if path.startswith("/api/escalations/") and path.endswith("/dismiss"):
            esc_id = path[len("/api/escalations/"):-len("/dismiss")].strip("/")
            self._handle_dismiss_escalation(esc_id, body)
            return

        if path == "/api/threads/start":
            self._handle_start_thread(body)
            return

        if path.startswith("/api/threads/") and path.endswith("/send"):
            tid = urllib.parse.unquote(path[len("/api/threads/"):-len("/send")]).strip("/")
            self._handle_send_thread(tid, body)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown endpoint: {path}"})

    def _handle_overview(self) -> None:
        cfg = self.server.current_config()
        t3_base = self.server.effective_t3_web_base_url(cfg)
        threads, errors = self.server.get_threads_cached()
        tree = self.server.adapter.build_thread_tree(threads)
        native_pending = self.server.adapter.find_native_pending_threads(threads)
        for th in native_pending:
            _enrich_thread(th, t3_base)

        escalations = self.server.store.list_escalations(status="pending", limit=100)
        resolved_count = self.server.store.count_escalations(status="resolved")

        thread_by_id = {str(t.get("threadId") or ""): t for t in threads if t.get("threadId")}
        all_interactions = self.server.store.list_interactions(limit=500)
        ids_by_task: dict[str, set[str]] = {}
        ids_by_thread: dict[str, set[str]] = {}
        for ev in all_interactions:
            eid = str(ev.get("id") or "")
            if not eid:
                continue
            tid = str(ev.get("task_id") or "")
            pid = str(ev.get("parent_thread_id") or "")
            if tid:
                ids_by_task.setdefault(tid, set()).add(eid)
            if pid:
                ids_by_thread.setdefault(pid, set()).add(eid)

        tasks = self.server.store.list_tasks(limit=100)
        for task in tasks:
            th_id = str(task.get("thread_id") or "")
            th = thread_by_id.get(th_id)
            if th:
                task["threadStatus"] = th.get("status", "")
                task["localPath"] = th.get("localPath", "")
                task["webLink"] = th.get("webLink", "")
                task["desktopLink"] = th.get("desktopLink", "")
            else:
                task["threadStatus"] = ""
                task["localPath"] = ""
                task["webLink"] = ""
                task["desktopLink"] = ""
            matched_ids = set(ids_by_task.get(task["id"], ()))
            if th_id:
                matched_ids |= ids_by_thread.get(th_id, set())
            task["interactionCount"] = len(matched_ids)
            task["effectiveTrustMode"] = task.get("trust_mode") or cfg.trust_mode

        try:
            t3_status: dict[str, Any] = self.server.adapter.status()
        except T3AdapterError as exc:
            t3_status = {"error": str(exc)}

        beads_summary: list[dict[str, Any]] = []
        beads_avail = self.server.beads.is_available()
        for proj in cfg.projects:
            init = self.server.beads.is_initialized(proj["path"])
            ready_count = 0
            if beads_avail and init:
                res = self.server.beads.ready(proj["path"])
                ready_count = len(res.get("items") or [])
            beads_summary.append(
                {
                    "project": proj["name"],
                    "path": proj["path"],
                    "available": beads_avail,
                    "initialized": init,
                    "readyCount": ready_count,
                }
            )

        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "projects": cfg.projects,
                "tasks": tasks,
                "escalations": escalations,
                "resolvedCount": resolved_count,
                "threads": threads,
                "tree": tree,
                "nativePendingThreads": native_pending,
                "t3Status": t3_status,
                "beadsSummary": beads_summary,
                "errors": errors,
                "t3WebBaseUrl": t3_base,
                "t3WebPort": cfg.t3_web_port,
                "inboxPort": self.server.server_address[1],
                "orchestratorModel": cfg.orchestrator_model,
                "workerModel": cfg.worker_model,
                "trustMode": cfg.trust_mode,
                "serverTime": utc_now_iso(),
            },
        )

    def _handle_update_settings(self, body: dict[str, Any]) -> None:
        cfg = self.server.current_config()
        try:
            if "t3WebBaseUrl" in body:
                val = str(body.get("t3WebBaseUrl") or "").strip().rstrip("/")
                cfg.t3_web_base_url = val
                self.server.t3_web_base_url_override = val
            if "t3WebPort" in body and body.get("t3WebPort") not in (None, ""):
                port_val = int(body["t3WebPort"])
                if not (1 <= port_val <= 65535):
                    raise ValueError("t3WebPort must be between 1 and 65535")
                cfg.t3_web_port = port_val
            if "orchestratorModel" in body:
                cfg.orchestrator_model = normalize_orchestrator_model(body.get("orchestratorModel"))
            if "workerModel" in body:
                cfg.worker_model = normalize_worker_model(body.get("workerModel"))
            if "trustMode" in body:
                cfg.trust_mode = normalize_trust_mode(body.get("trustMode"))
        except (TypeError, ValueError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        self.server.save_runtime_config(cfg)
        self.server.invalidate_cache()
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "t3WebBaseUrl": self.server.effective_t3_web_base_url(cfg),
                "t3WebPort": cfg.t3_web_port,
                "orchestratorModel": cfg.orchestrator_model,
                "workerModel": cfg.worker_model,
                "trustMode": cfg.trust_mode,
            },
        )

    def _handle_add_project(self, body: dict[str, Any]) -> None:
        raw_path = str(body.get("path") or "").strip()
        name = str(body.get("name") or "").strip() or None
        init_tpl = bool(body.get("initTemplates", True))
        if not raw_path:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "path is required"})
            return

        cfg = self.server.current_config()
        try:
            if init_tpl:
                info = init_project_workspace(cfg, raw_path, name=name, force=False, save=False)
                entry = info["project"]
            else:
                target = Path(raw_path).expanduser().resolve()
                if not target.is_dir():
                    raise FileNotFoundError(f"Project directory does not exist: {target}")
                entry, _ = add_project(cfg, str(target), name=name)
                info = {"project": entry, "copied": [], "skipped": []}
        except FileNotFoundError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        self.server.save_runtime_config(cfg)
        self.server.invalidate_cache()
        self._send_json(HTTPStatus.OK, {"ok": True, "projects": cfg.projects, **info})

    def _handle_remove_project(self, body: dict[str, Any]) -> None:
        target = str(body.get("target") or "").strip()
        if not target:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "target is required"})
            return
        cfg = self.server.current_config()
        removed = remove_project(cfg, target)
        if removed is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Project '{target}' not found"})
            return
        self.server.save_runtime_config(cfg)
        self.server.invalidate_cache()
        self._send_json(HTTPStatus.OK, {"ok": True, "removed": removed, "projects": cfg.projects})

    def _handle_create_task(self, body: dict[str, Any]) -> None:
        cfg = self.server.current_config()
        goal = str(body.get("goal") or "").strip()
        if not goal:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "goal is required"})
            return

        new_path = str(body.get("projectPath") or "").strip()
        new_name = str(body.get("projectName") or "").strip() or None
        if new_path:
            try:
                info = init_project_workspace(cfg, new_path, name=new_name, force=False, save=False)
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            self.server.save_runtime_config(cfg)
            self.server.invalidate_cache()
            project_path = info["project"]["path"]
        else:
            raw_proj = str(body.get("project") or "").strip() or None
            project_path = resolve_project(cfg, raw_proj)

        try:
            parsed_opts = parse_option_strings(body.get("options"))
            raw_trust = "" if body.get("trustMode") is None else str(body.get("trustMode")).strip()
            task = self.server.store.create_task(
                project_path,
                goal,
                title=str(body.get("title") or "").strip(),
                priority=str(body.get("priority") or "P1").strip(),
                provider=str(body.get("provider") or "").strip(),
                model=str(body.get("model") or "").strip(),
                options=parsed_opts,
                trust_mode=raw_trust,
                requirements=body.get("requirements"),
                redlines=body.get("redlines"),
                acceptance_cases=body.get("acceptanceCases") if "acceptanceCases" in body else body.get("acceptance_cases"),
                worktree=str(body.get("worktree") or "").strip(),
                branch=str(body.get("branch") or "").strip(),
                beads_id=str(body.get("beadsId") or "").strip(),
            )
        except (StoreError, ValueError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        dispatch_now = bool(body.get("dispatchNow", False))
        orchestrator = bool(body.get("orchestrator", True))
        dispatch_res = None
        if dispatch_now:
            try:
                dispatched = dispatch_task_to_t3(
                    self.server.store,
                    self.server.adapter,
                    task["id"],
                    orchestrator=orchestrator,
                    cfg=cfg,
                )
                task = dispatched["task"]
                dispatch_res = dispatched["result"]
            except (StoreError, ValueError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "task": task, "error": str(exc)},
                )
                return
            except T3AdapterError as exc:
                self._send_json(
                    HTTPStatus.BAD_GATEWAY,
                    {"ok": False, "task": task, "error": str(exc)},
                )
                return

        self.server.invalidate_cache()
        self._send_json(
            HTTPStatus.OK,
            {"ok": True, "task": task, "result": dispatch_res, "projects": cfg.projects},
        )

    def _handle_dispatch_task(self, task_id: str, body: dict[str, Any]) -> None:
        cfg = self.server.current_config()
        orchestrator = bool(body.get("orchestrator", True))
        try:
            dispatched = dispatch_task_to_t3(
                self.server.store,
                self.server.adapter,
                task_id,
                orchestrator=orchestrator,
                cfg=cfg,
            )
        except (StoreError, ValueError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        except T3AdapterError as exc:
            self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
            return
        self.server.invalidate_cache()
        self._send_json(HTTPStatus.OK, {"ok": True, **dispatched})

    def _handle_update_task_status(self, task_id: str, body: dict[str, Any]) -> None:
        status = str(body.get("status") or "").strip()
        if status not in VALID_TASK_STATUSES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid status: {status}"})
            return
        try:
            task = self.server.store.update_task(task_id, status=status)
        except StoreError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        self.server.invalidate_cache()
        self._send_json(HTTPStatus.OK, {"ok": True, "task": task})

    def _handle_delete_task(self, task_id: str) -> None:
        try:
            task = self.server.store.delete_task(task_id)
        except StoreError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        self.server.invalidate_cache()
        self._send_json(HTTPStatus.OK, {"ok": True, "task": task})

    def _handle_resolve_escalation(self, esc_id: str, body: dict[str, Any]) -> None:
        choice = str(body.get("choice") or "").strip()
        note = str(body.get("note") or "").strip()
        send_to_thread = bool(body.get("sendToThread", True))
        try:
            res = self.server.store.resolve_escalation(
                esc_id,
                choice=choice,
                note=note,
                resolved_by="web",
            )
        except StoreError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        esc = res["escalation"]
        sent = False
        send_error = ""
        if send_to_thread and esc.get("thread_id"):
            msg = format_escalation_resume_message(esc, choice, note)
            try:
                self.server.adapter.send_message(esc["thread_id"], msg, wait=False)
                sent = True
            except T3AdapterError as exc:
                send_error = str(exc)

        self.server.invalidate_cache()
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "escalation": esc,
                "decision": res["decision"],
                "sentToThread": sent,
                "sendError": send_error,
            },
        )

    def _handle_dismiss_escalation(self, esc_id: str, body: dict[str, Any]) -> None:
        reason = str(body.get("reason") or "").strip()
        try:
            esc = self.server.store.dismiss_escalation(esc_id, reason=reason, resolved_by="web")
        except StoreError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        self.server.invalidate_cache()
        self._send_json(HTTPStatus.OK, {"ok": True, "escalation": esc})

    def _handle_send_thread(self, thread_id: str, body: dict[str, Any]) -> None:
        message = str(body.get("message") or "").strip()
        if not thread_id or not message:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "thread_id and message are required"})
            return
        try:
            res = self.server.adapter.send_message(thread_id, message, wait=False)
        except T3AdapterError as exc:
            self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
            return
        self.server.invalidate_cache()
        self._send_json(HTTPStatus.OK, {"ok": True, "result": res})

    def _handle_start_thread(self, body: dict[str, Any]) -> None:
        cfg = self.server.current_config()
        raw_project = str(body.get("project") or "").strip() or None
        project_path = resolve_project(cfg, raw_project)
        goal = str(body.get("goal") or "").strip()
        title = str(body.get("title") or "").strip()
        orchestrator = bool(body.get("orchestrator", True))

        if not goal:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "goal is required"})
            return

        try:
            parsed_opts = parse_option_strings(body.get("options"))
            raw_trust = "" if body.get("trustMode") is None else str(body.get("trustMode")).strip()
            task = self.server.store.create_task(
                project_path,
                goal,
                title=title or goal[:60],
                priority=str(body.get("priority") or "P1").strip(),
                provider=str(body.get("provider") or "").strip(),
                model=str(body.get("model") or "").strip(),
                options=parsed_opts,
                trust_mode=raw_trust,
                requirements=body.get("requirements"),
                redlines=body.get("redlines"),
                acceptance_cases=body.get("acceptanceCases") if "acceptanceCases" in body else body.get("acceptance_cases"),
                worktree=str(body.get("worktree") or "").strip(),
                branch=str(body.get("branch") or "").strip(),
            )
            dispatched = dispatch_task_to_t3(
                self.server.store,
                self.server.adapter,
                task["id"],
                orchestrator=orchestrator,
                cfg=cfg,
            )
        except (StoreError, ValueError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        except T3AdapterError as exc:
            self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "task": task, "error": str(exc)})
            return
        self.server.invalidate_cache()
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "project": project_path,
                "task": dispatched["task"],
                "result": dispatched["result"],
            },
        )

    def _handle_create_interaction(self, body: dict[str, Any]) -> None:
        cfg = self.server.current_config()
        raw_proj = str(body.get("project") or "").strip() or None
        raw_task_id = str(body.get("taskId") or body.get("task_id") or "").strip()
        if raw_proj:
            project_path = resolve_project(cfg, raw_proj)
        elif raw_task_id:
            existing_task = self.server.store.get_task(raw_task_id)
            project_path = existing_task["project_path"] if existing_task else resolve_project(cfg, None)
        else:
            project_path = resolve_project(cfg, None)

        try:
            item = self.server.store.log_interaction(
                project_path=project_path,
                kind=str(body.get("kind") or ""),
                summary=str(body.get("summary") or ""),
                task_id=raw_task_id,
                parent_thread_id=str(body.get("parentThreadId") or body.get("parent_thread_id") or ""),
                child_thread_id=str(body.get("childThreadId") or body.get("child_thread_id") or ""),
                worker_name=str(body.get("workerName") or body.get("worker_name") or ""),
                worker_role=str(body.get("workerRole") or body.get("worker_role") or ""),
                worker_model=str(body.get("workerModel") or body.get("worker_model") or ""),
                status=str(body.get("status") or "info"),
                clause_ids=body.get("clauseIds") if "clauseIds" in body else body.get("clause_ids"),
                detail=str(body.get("detail") or ""),
                files=body.get("files"),
                verification=str(body.get("verification") or ""),
            )
        except (StoreError, ValueError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        self.server.invalidate_cache()
        self._send_json(HTTPStatus.OK, {"ok": True, "interaction": item})

    def _handle_audit(
        self,
        *,
        task_id: str = "",
        thread_id: str = "",
        messages_limit: int = 8,
    ) -> None:
        cfg = self.server.current_config()
        t3_base = self.server.effective_t3_web_base_url(cfg)
        task: dict[str, Any] | None = None
        root_tid = thread_id.strip()

        if task_id:
            task = self.server.store.get_task(task_id)
            if task is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Task '{task_id}' not found"})
                return
            if not root_tid:
                root_tid = str(task.get("thread_id") or "").strip()
            norm_task_id = str(task["id"])
        else:
            if not root_tid:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing task or thread id"})
                return
            for candidate in self.server.store.list_tasks(limit=300):
                if str(candidate.get("thread_id") or "").strip() == root_tid:
                    task = candidate
                    break
            norm_task_id = str(task["id"]) if task else ""

        interactions = self.server.store.list_interactions(
            task_id=norm_task_id or None,
            parent_thread_id=root_tid or None,
            limit=300,
            ascending=True,
            match_either=bool(norm_task_id and root_tid),
        )

        all_escs = self.server.store.list_escalations(status="all", limit=300)
        escalations = [
            e
            for e in all_escs
            if (norm_task_id and e.get("task_id") == norm_task_id) or (root_tid and e.get("thread_id") == root_tid)
        ]
        escalations.sort(key=lambda e: (str(e.get("created_at") or ""), str(e.get("id") or "")))
        esc_ids = {str(e.get("id") or "") for e in escalations}

        all_decs = self.server.store.list_decisions(limit=300)
        decisions = [
            d
            for d in all_decs
            if (root_tid and d.get("thread_id") == root_tid)
            or (d.get("escalation_id") and str(d.get("escalation_id")) in esc_ids)
        ]
        decisions.sort(key=lambda d: (str(d.get("created_at") or ""), str(d.get("id") or "")))

        clauses = build_clause_tracker(task, interactions)

        timeline: list[dict[str, Any]] = []
        for ev in interactions:
            timeline.append({**ev, "entryType": "interaction", "timestamp": ev.get("created_at") or ""})
        for esc in escalations:
            timeline.append({**esc, "entryType": "escalation", "timestamp": esc.get("created_at") or ""})
        for dec in decisions:
            if dec.get("tier") != "tier2_human" or not dec.get("escalation_id"):
                timeline.append({**dec, "entryType": "decision", "timestamp": dec.get("created_at") or ""})
        timeline.sort(key=lambda item: (str(item.get("timestamp") or ""), str(item.get("id") or "")))

        thread_conversations: list[dict[str, Any]] = []
        if root_tid:
            child_ids: list[str] = []
            seen_ids: set[str] = {root_tid}
            try:
                cached_threads, _ = self.server.get_threads_cached()
                for th in cached_threads:
                    cid = str(th.get("threadId") or "").strip()
                    if str(th.get("parentThreadId") or "").strip() == root_tid and cid and cid not in seen_ids:
                        seen_ids.add(cid)
                        child_ids.append(cid)
            except Exception:
                pass
            for ev in interactions:
                cid = str(ev.get("child_thread_id") or "").strip()
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    child_ids.append(cid)

            for role, tid in [("orchestrator", root_tid), *[("worker", c) for c in child_ids[:6]]]:
                try:
                    detail = self.server.adapter.show_thread(tid, messages=messages_limit)
                    _enrich_thread(detail["thread"], t3_base)
                    thread_conversations.append(
                        {
                            "role": role,
                            "thread": detail["thread"],
                            "messages": detail["messages"],
                        }
                    )
                except T3AdapterError as exc:
                    thread_conversations.append({"role": role, "threadId": tid, "error": str(exc)})

        effective_trust = normalize_trust_mode(
            (task.get("trust_mode") if task else "") or cfg.trust_mode
        )

        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "task": task,
                "rootThreadId": root_tid,
                "effectiveTrustMode": effective_trust,
                "clauses": clauses,
                "interactions": interactions,
                "escalations": escalations,
                "decisions": decisions,
                "timeline": timeline,
                "threadConversations": thread_conversations,
            },
        )


def serve_inbox(
    host: str = "127.0.0.1",
    port: int = 3774,
    token: str = "",
    t3_web_base_url: str = "",
) -> None:
    """Start the blocking `/inbox` HTTP server."""
    effective_token = token or os.environ.get("T3_ORCH_TOKEN", "")
    cfg = load_config()
    eff_t3_url = t3_web_base_url or cfg.effective_t3_web_base_url()
    server = InboxServer(
        (host, int(port)),
        token=effective_token,
        t3_web_base_url=eff_t3_url,
    )
    default_t3_hint = eff_t3_url or f"http://{host}:{cfg.t3_web_port or DEFAULT_T3_WEB_PORT}"
    print(
        f"t3-orchestrator /inbox listening on http://{host}:{port}/inbox "
        f"(auth={'on' if effective_token else 'off'}, t3_web={default_t3_hint})"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down /inbox server...")
    finally:
        server.server_close()
