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
from .config import Config, get_web_dir, load_config, resolve_project
from .store import (
    OrchestratorStore,
    StoreError,
    build_orchestrator_prompt,
    format_escalation_resume_message,
    utc_now_iso,
)
from .t3_adapter import T3Adapter, T3AdapterError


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


def _safe_thread_web_link(thread: dict[str, Any], cfg: Config) -> str:
    raw_link = str(thread.get("link") or "")
    base_override = cfg.t3_web_base_url.strip().rstrip("/")
    if not base_override:
        return raw_link
    if raw_link.startswith(("http://", "https://")):
        parsed = urllib.parse.urlsplit(raw_link)
        return f"{base_override}{parsed.path}" + (f"?{parsed.query}" if parsed.query else "")
    tid = str(thread.get("threadId") or "")
    return f"{base_override}/threads/{tid}" if tid else base_override


class InboxServer(ThreadingHTTPServer):
    """HTTP server exposing `/inbox` UI and JSON approval/fleet APIs."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        config: Config | None = None,
        store: OrchestratorStore | None = None,
        adapter: T3Adapter | None = None,
        beads: BeadsAdapter | None = None,
        token: str = "",
        web_dir: Path | None = None,
    ) -> None:
        self._injected_config = config
        cfg = config or load_config()
        self.store = store or OrchestratorStore(config=cfg)
        self.adapter = adapter or T3Adapter(
            t3_bin=cfg.effective_t3_bin(),
            base_dir=cfg.effective_t3_base_dir(),
        )
        self.beads = beads or BeadsAdapter()
        self.token = token or ""
        self.web_dir = web_dir or get_web_dir()

        self._cache_lock = threading.Lock()
        self._cache_ts = 0.0
        self._cached_threads: list[dict[str, Any]] = []
        self._cached_errors: list[dict[str, str]] = []

        super().__init__(server_address, InboxRequestHandler)

    def current_config(self) -> Config:
        return self._injected_config if self._injected_config is not None else load_config()

    def invalidate_cache(self) -> None:
        with self._cache_lock:
            self._cache_ts = 0.0

    def get_threads_cached(self) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        cfg = self.current_config()
        now = time.monotonic()
        with self._cache_lock:
            if (now - self._cache_ts) < THREAD_CACHE_TTL_S and self._cache_ts > 0.0:
                return list(self._cached_threads), list(self._cached_errors)

        projects = list(cfg.projects)
        if not projects:
            fallback = resolve_project(cfg, None)
            projects = [{"name": Path(fallback).name, "path": fallback}]
        threads, errors = self.adapter.list_all_threads(projects)
        for th in threads:
            th["webLink"] = _safe_thread_web_link(th, cfg)

        with self._cache_lock:
            self._cached_threads = list(threads)
            self._cached_errors = list(errors)
            self._cache_ts = time.monotonic()
        return threads, errors


class InboxRequestHandler(BaseHTTPRequestHandler):
    """Request handler for `/inbox` HTML UI and `/api/*` JSON routes."""

    server: InboxServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep stdout clean for systemd/launchd; route concise access logs to stderr if needed.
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

        if path.startswith("/api/threads/"):
            tid = urllib.parse.unquote(path[len("/api/threads/"):]).strip("/")
            if not tid:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing thread id"})
                return
            messages = int((query.get("messages") or ["10"])[0])
            try:
                detail = self.server.adapter.show_thread(tid, messages=messages)
                cfg = self.server.current_config()
                detail["thread"]["webLink"] = _safe_thread_web_link(detail["thread"], cfg)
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
        threads, errors = self.server.get_threads_cached()
        tree = self.server.adapter.build_thread_tree(threads)
        native_pending = self.server.adapter.find_native_pending_threads(threads)
        for th in native_pending:
            th["webLink"] = _safe_thread_web_link(th, cfg)

        escalations = self.server.store.list_escalations(status="pending", limit=100)
        resolved_count = self.server.store.count_escalations(status="resolved")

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
                "escalations": escalations,
                "resolvedCount": resolved_count,
                "threads": threads,
                "tree": tree,
                "nativePendingThreads": native_pending,
                "t3Status": t3_status,
                "beadsSummary": beads_summary,
                "errors": errors,
                "t3WebBaseUrl": cfg.t3_web_base_url,
                "serverTime": utc_now_iso(),
            },
        )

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
        title = str(body.get("title") or "").strip() or None
        orchestrator = bool(body.get("orchestrator", True))

        if not goal:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "goal is required"})
            return

        prompt = build_orchestrator_prompt(goal, project_path, self.server.store) if orchestrator else goal
        try:
            res = self.server.adapter.start_thread(project_path, prompt, title=title or goal[:60])
        except T3AdapterError as exc:
            self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
            return
        self.server.invalidate_cache()
        self._send_json(HTTPStatus.OK, {"ok": True, "project": project_path, "result": res})


def serve_inbox(host: str = "127.0.0.1", port: int = 3774, token: str = "") -> None:
    """Start the blocking `/inbox` HTTP server."""
    effective_token = token or os.environ.get("T3_ORCH_TOKEN", "")
    server = InboxServer((host, int(port)), token=effective_token)
    print(f"t3-orchestrator /inbox listening on http://{host}:{port}/inbox (auth={'on' if effective_token else 'off'})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down /inbox server...")
    finally:
        server.server_close()
