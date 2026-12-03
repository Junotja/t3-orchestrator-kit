"""Persistent SQLite + Markdown task, decision, and escalation store."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt  # type: ignore[import-not-found]
except ImportError:
    msvcrt = None  # type: ignore[assignment]

from .config import (
    Config,
    get_db_path,
    get_templates_dir,
    load_config,
    normalize_project_path,
    parse_option_strings,
    resolve_effective_models,
    validate_model_spec,
)


VALID_TASK_PRIORITIES = ("P0", "P1", "P2")
VALID_TASK_STATUSES = ("queued", "running", "waiting_human", "done", "failed", "cancelled")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    project_path TEXT NOT NULL,
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'P1',
    status TEXT NOT NULL DEFAULT 'queued',
    thread_id TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL DEFAULT '[]',
    worktree TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    beads_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_path, status);

CREATE TABLE IF NOT EXISTS escalations (
    id TEXT PRIMARY KEY,
    project_path TEXT NOT NULL,
    thread_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    beads_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    options_json TEXT NOT NULL DEFAULT '[]',
    recommended TEXT NOT NULL DEFAULT '',
    risk_level TEXT NOT NULL DEFAULT 'ambiguity',
    blocking INTEGER NOT NULL DEFAULT 1,
    context TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    human_choice TEXT NOT NULL DEFAULT '',
    human_note TEXT NOT NULL DEFAULT '',
    resolved_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_escalations_status ON escalations(status, created_at);
CREATE INDEX IF NOT EXISTS idx_escalations_thread ON escalations(thread_id, status);

CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    project_path TEXT NOT NULL,
    thread_id TEXT NOT NULL DEFAULT '',
    escalation_id TEXT NOT NULL DEFAULT '',
    beads_id TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL,
    topic TEXT NOT NULL,
    choice TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    impact TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_decisions_project ON decisions(project_path, created_at);
"""


class StoreError(RuntimeError):
    """Raised on invalid store operations or missing records."""


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _acquire_file_lock(lock_fh: Any, timeout_s: float = 5.0) -> None:
    if fcntl is not None:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        return
    if msvcrt is not None:
        lock_fh.seek(0, os.SEEK_END)
        if lock_fh.tell() == 0:
            lock_fh.write(b"\0")
            lock_fh.flush()
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                lock_fh.seek(0)
                msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for store file lock")
                time.sleep(0.025)


def _release_file_lock(lock_fh: Any) -> None:
    if fcntl is not None:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        lock_fh.seek(0)
        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)


def normalize_options(raw_options: list[Any] | None) -> list[dict[str, str]]:
    """Normalize escalation option items into [{key, label, detail}]."""
    normalized: list[dict[str, str]] = []
    for idx, item in enumerate(raw_options or []):
        default_key = chr(ord("A") + idx) if idx < 26 else str(idx + 1)
        if isinstance(item, dict):
            key = str(item.get("key") or default_key).strip()
            label = str(item.get("label") or item.get("title") or key).strip()
            detail = str(item.get("detail") or item.get("description") or "").strip()
        else:
            key = default_key
            label = str(item).strip()
            detail = ""
        normalized.append({"key": key, "label": label, "detail": detail})
    return normalized


class OrchestratorStore:
    """Cross-process safe SQLite store plus project `.orchestrator/decisions.md` sync."""

    def __init__(self, db_path: Path | None = None, config: Config | None = None) -> None:
        self.db_path = Path(db_path) if db_path else get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.db_path.with_suffix(".lock")
        self._config = config
        self._ensure_schema()

    def _get_config(self) -> Config:
        return self._config if self._config is not None else load_config()

    @contextlib.contextmanager
    def _locked_conn(self) -> Iterator[sqlite3.Connection]:
        mode = "r+b" if self.lock_path.exists() else "a+b"
        try:
            lock_fh = self.lock_path.open(mode)
        except FileNotFoundError:
            lock_fh = self.lock_path.open("a+b")

        with lock_fh:
            _acquire_file_lock(lock_fh)
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=5000")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
                _release_file_lock(lock_fh)

    def _ensure_schema(self) -> None:
        with self._locked_conn() as conn:
            conn.executescript(SCHEMA_SQL)
            esc_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(escalations)").fetchall()
            }
            if "task_id" not in esc_cols:
                conn.execute(
                    "ALTER TABLE escalations ADD COLUMN task_id TEXT NOT NULL DEFAULT ''"
                )
            task_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "options_json" not in task_cols:
                conn.execute(
                    "ALTER TABLE tasks ADD COLUMN options_json TEXT NOT NULL DEFAULT '[]'"
                )

    @staticmethod
    def _next_id(conn: sqlite3.Connection, counter_name: str, prefix: str) -> str:
        conn.execute(
            "INSERT INTO counters(name, value) VALUES (?, 0) ON CONFLICT(name) DO NOTHING",
            (counter_name,),
        )
        conn.execute(
            "UPDATE counters SET value = value + 1 WHERE name = ?",
            (counter_name,),
        )
        row = conn.execute(
            "SELECT value FROM counters WHERE name = ?", (counter_name,)
        ).fetchone()
        num = int(row["value"]) if row else 1
        return f"{prefix}-{num:04d}"

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        raw_opts = row["options_json"] if "options_json" in keys else "[]"
        try:
            options = json.loads(raw_opts or "[]")
        except json.JSONDecodeError:
            options = []
        return {
            "id": row["id"],
            "project_path": row["project_path"],
            "title": row["title"],
            "goal": row["goal"],
            "priority": row["priority"],
            "status": row["status"],
            "thread_id": row["thread_id"],
            "provider": row["provider"],
            "model": row["model"],
            "options": options if isinstance(options, list) else [],
            "worktree": row["worktree"],
            "branch": row["branch"],
            "beads_id": row["beads_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_escalation(row: sqlite3.Row) -> dict[str, Any]:
        try:
            options = json.loads(row["options_json"] or "[]")
        except json.JSONDecodeError:
            options = []
        keys = row.keys()
        return {
            "id": row["id"],
            "project_path": row["project_path"],
            "thread_id": row["thread_id"],
            "task_id": row["task_id"] if "task_id" in keys else "",
            "beads_id": row["beads_id"],
            "title": row["title"],
            "summary": row["summary"],
            "options": options,
            "recommended": row["recommended"],
            "risk_level": row["risk_level"],
            "blocking": bool(row["blocking"]),
            "context": row["context"],
            "status": row["status"],
            "human_choice": row["human_choice"],
            "human_note": row["human_note"],
            "resolved_by": row["resolved_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "resolved_at": row["resolved_at"],
        }

    @staticmethod
    def _row_to_decision(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "project_path": row["project_path"],
            "thread_id": row["thread_id"],
            "escalation_id": row["escalation_id"],
            "beads_id": row["beads_id"],
            "tier": row["tier"],
            "topic": row["topic"],
            "choice": row["choice"],
            "rationale": row["rationale"],
            "impact": row["impact"],
            "created_at": row["created_at"],
        }

    @staticmethod
    def _normalize_esc_ref(ref: str) -> str:
        cleaned = ref.strip().lower()
        m = re.fullmatch(r"(?:esc-)?(\d+)", cleaned)
        if m:
            return f"esc-{int(m.group(1)):04d}"
        return cleaned

    @staticmethod
    def _normalize_task_ref(ref: str) -> str:
        cleaned = ref.strip().lower()
        m = re.fullmatch(r"(?:task-)?(\d+)", cleaned)
        if m:
            return f"task-{int(m.group(1)):04d}"
        return cleaned

    def create_task(
        self,
        project_path: str,
        goal: str,
        *,
        title: str = "",
        priority: str = "P1",
        provider: str = "",
        model: str = "",
        options: list[str] | None = None,
        worktree: str = "",
        branch: str = "",
        beads_id: str = "",
        status: str = "queued",
        thread_id: str = "",
    ) -> dict[str, Any]:
        """Create a task in the persistent backlog/dispatch queue."""
        clean_goal = goal.strip()
        if not clean_goal:
            raise StoreError("Task goal cannot be empty")
        norm_proj = normalize_project_path(project_path) if project_path else ""
        clean_title = (title.strip() or clean_goal.splitlines()[0].strip())[:80]
        norm_prio = priority.strip().upper() if priority.strip().upper() in VALID_TASK_PRIORITIES else "P1"
        norm_status = status.strip() if status.strip() in VALID_TASK_STATUSES else "queued"
        clean_prov = provider.strip()
        clean_mod = model.strip()
        norm_opts = parse_option_strings(options)
        if clean_prov and not clean_mod:
            raise StoreError(f"task: provider '{clean_prov}' requires a model")
        now = utc_now_iso()

        with self._locked_conn() as conn:
            task_id = self._next_id(conn, "tasks", "task")
            conn.execute(
                """
                INSERT INTO tasks(
                    id, project_path, title, goal, priority, status, thread_id,
                    provider, model, options_json, worktree, branch, beads_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    norm_proj,
                    clean_title,
                    clean_goal,
                    norm_prio,
                    norm_status,
                    thread_id.strip(),
                    clean_prov,
                    clean_mod,
                    json.dumps(norm_opts, ensure_ascii=False),
                    worktree.strip(),
                    branch.strip(),
                    beads_id.strip(),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row)

    def get_task(self, ref: str) -> dict[str, Any] | None:
        """Fetch a task by ID (`task-0001`) or numeric suffix (`1` / `0001`)."""
        norm = self._normalize_task_ref(ref)
        with self._locked_conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (norm,)).fetchone()
            return self._row_to_task(row) if row else None

    def list_tasks(
        self,
        status: str | None = None,
        project_path: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List tasks filtered by optional status and project_path."""
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if project_path:
            clauses.append("project_path = ?")
            params.append(normalize_project_path(project_path))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tasks {where} ORDER BY updated_at DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._locked_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_task(r) for r in rows]

    def update_task(
        self,
        task_id: str,
        *,
        status: str | None = None,
        thread_id: str | None = None,
        title: str | None = None,
        priority: str | None = None,
    ) -> dict[str, Any]:
        """Update mutable task fields."""
        norm = self._normalize_task_ref(task_id)
        now = utc_now_iso()
        with self._locked_conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (norm,)).fetchone()
            if row is None:
                raise StoreError(f"Task '{task_id}' not found")
            updates: list[str] = ["updated_at = ?"]
            params: list[Any] = [now]
            if status is not None:
                clean_status = status.strip()
                if clean_status not in VALID_TASK_STATUSES:
                    raise StoreError(f"Invalid task status: {status}")
                updates.append("status = ?")
                params.append(clean_status)
            if thread_id is not None:
                updates.append("thread_id = ?")
                params.append(thread_id.strip())
            if title is not None and title.strip():
                updates.append("title = ?")
                params.append(title.strip()[:80])
            if priority is not None:
                clean_prio = priority.strip().upper()
                if clean_prio not in VALID_TASK_PRIORITIES:
                    raise StoreError(f"Invalid task priority: {priority}")
                updates.append("priority = ?")
                params.append(clean_prio)

            params.append(row["id"])
            conn.execute(f"UPDATE tasks SET {', '.join(updates)} WHERE id = ?", params)
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone()
            return self._row_to_task(updated)

    def delete_task(self, task_id: str) -> dict[str, Any]:
        """Delete a task from the queue."""
        norm = self._normalize_task_ref(task_id)
        with self._locked_conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (norm,)).fetchone()
            if row is None:
                raise StoreError(f"Task '{task_id}' not found")
            task_obj = self._row_to_task(row)
            conn.execute("DELETE FROM tasks WHERE id = ?", (row["id"],))
            return task_obj

    @staticmethod
    def _find_latest_active_thread_id_conn(
        conn: sqlite3.Connection,
        project_path: str,
        task_id: str = "",
    ) -> str:
        if task_id.strip():
            norm_tid = OrchestratorStore._normalize_task_ref(task_id)
            t_row = conn.execute("SELECT thread_id FROM tasks WHERE id = ?", (norm_tid,)).fetchone()
            if t_row and t_row["thread_id"]:
                return str(t_row["thread_id"])
        if project_path:
            row = conn.execute(
                """
                SELECT thread_id FROM tasks
                WHERE project_path = ? AND thread_id != '' AND status IN ('running', 'waiting_human')
                ORDER BY updated_at DESC, id DESC
                LIMIT 1
                """,
                (project_path,),
            ).fetchone()
            if row and row["thread_id"]:
                return str(row["thread_id"])
        return ""

    def find_latest_active_thread_id(self, project_path: str, task_id: str = "") -> str:
        """Look up the active thread_id bound to task_id or latest running task in project_path."""
        norm_proj = normalize_project_path(project_path) if project_path else ""
        with self._locked_conn() as conn:
            return self._find_latest_active_thread_id_conn(conn, norm_proj, task_id=task_id)

    def get_escalation(self, ref: str) -> dict[str, Any] | None:
        """Fetch an escalation by ID (`esc-0001`) or numeric suffix (`1` / `0001`)."""
        norm = self._normalize_esc_ref(ref)
        with self._locked_conn() as conn:
            row = conn.execute("SELECT * FROM escalations WHERE id = ?", (norm,)).fetchone()
            return self._row_to_escalation(row) if row else None

    def create_escalation(
        self,
        project_path: str,
        title: str,
        summary: str,
        options: list[Any] | None = None,
        recommended: str = "",
        risk_level: str = "ambiguity",
        thread_id: str = "",
        task_id: str = "",
        context: str = "",
        blocking: bool = True,
        beads_id: str = "",
    ) -> dict[str, Any]:
        """Create a pending Tier-2 escalation, auto-binding thread_id & syncing task status."""
        norm_proj = normalize_project_path(project_path) if project_path else ""
        clean_title = title.strip()
        clean_summary = summary.strip()
        if not clean_title:
            raise StoreError("Escalation title cannot be empty")

        norm_opts = normalize_options(options)
        now = utc_now_iso()
        norm_risk = risk_level if risk_level in ("high", "critical", "ambiguity", "circuit_breaker") else "ambiguity"
        norm_task_id = self._normalize_task_ref(task_id) if task_id.strip() else ""

        created = True
        esc_obj: dict[str, Any]
        with self._locked_conn() as conn:
            resolved_thread_id = thread_id.strip()
            if not resolved_thread_id:
                resolved_thread_id = self._find_latest_active_thread_id_conn(
                    conn, norm_proj, task_id=norm_task_id
                )

            existing = conn.execute(
                """
                SELECT * FROM escalations
                WHERE status = 'pending' AND thread_id = ? AND title = ? AND project_path = ?
                LIMIT 1
                """,
                (resolved_thread_id, clean_title, norm_proj),
            ).fetchone()

            if existing is not None:
                created = False
                eff_task_id = norm_task_id or str(existing["task_id"] or "")
                conn.execute(
                    """
                    UPDATE escalations
                    SET summary = ?, options_json = ?, recommended = ?, risk_level = ?,
                        blocking = ?, context = ?, beads_id = ?, task_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        clean_summary,
                        json.dumps(norm_opts, ensure_ascii=False),
                        recommended.strip(),
                        norm_risk,
                        1 if blocking else 0,
                        context.strip(),
                        beads_id.strip(),
                        eff_task_id,
                        now,
                        existing["id"],
                    ),
                )
                row = conn.execute("SELECT * FROM escalations WHERE id = ?", (existing["id"],)).fetchone()
                esc_obj = self._row_to_escalation(row)
            else:
                esc_id = self._next_id(conn, "escalations", "esc")
                conn.execute(
                    """
                    INSERT INTO escalations(
                        id, project_path, thread_id, task_id, beads_id, title, summary,
                        options_json, recommended, risk_level, blocking, context,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        esc_id,
                        norm_proj,
                        resolved_thread_id,
                        norm_task_id,
                        beads_id.strip(),
                        clean_title,
                        clean_summary,
                        json.dumps(norm_opts, ensure_ascii=False),
                        recommended.strip(),
                        norm_risk,
                        1 if blocking else 0,
                        context.strip(),
                        now,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM escalations WHERE id = ?", (esc_id,)).fetchone()
                esc_obj = self._row_to_escalation(row)

            if norm_task_id:
                conn.execute(
                    "UPDATE tasks SET status = 'waiting_human', updated_at = ? WHERE id = ? AND status IN ('queued', 'running')",
                    (now, norm_task_id),
                )
            elif resolved_thread_id:
                conn.execute(
                    "UPDATE tasks SET status = 'waiting_human', updated_at = ? WHERE thread_id = ? AND status = 'running'",
                    (now, resolved_thread_id),
                )

        if created:
            self._run_on_escalate_hook(esc_obj)

        return {"created": created, "escalation": esc_obj}

    def _run_on_escalate_hook(self, escalation: dict[str, Any]) -> None:
        cfg = self._get_config()
        cmd_str = (cfg.hooks.get("on_escalate_cmd") or "").strip()
        if not cmd_str:
            return
        try:
            subprocess.run(
                cmd_str,
                shell=True,
                input=json.dumps(escalation, ensure_ascii=False),
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=10,
                check=False,
            )
        except Exception:
            # Hook failures must never break escalation persistence.
            pass

    def resolve_escalation(
        self,
        esc_id: str,
        choice: str,
        note: str = "",
        resolved_by: str = "cli",
    ) -> dict[str, Any]:
        """Resolve a pending escalation, auto-bind thread_id if empty, log decision, and sync decisions.md."""
        norm_id = self._normalize_esc_ref(esc_id)
        clean_choice = choice.strip()
        if not clean_choice:
            raise StoreError("Resolution choice cannot be empty")
        now = utc_now_iso()

        with self._locked_conn() as conn:
            row = conn.execute("SELECT * FROM escalations WHERE id = ?", (norm_id,)).fetchone()
            if row is None:
                raise StoreError(f"Escalation '{esc_id}' not found")
            if row["status"] != "pending":
                raise StoreError(f"Escalation '{row['id']}' is already {row['status']}")

            eff_thread_id = str(row["thread_id"] or "")
            eff_task_id = str(row["task_id"] or "") if "task_id" in row.keys() else ""
            if not eff_thread_id:
                eff_thread_id = self._find_latest_active_thread_id_conn(
                    conn, str(row["project_path"] or ""), task_id=eff_task_id
                )

            conn.execute(
                """
                UPDATE escalations
                SET status = 'resolved', human_choice = ?, human_note = ?,
                    resolved_by = ?, thread_id = ?, updated_at = ?, resolved_at = ?
                WHERE id = ?
                """,
                (clean_choice, note.strip(), resolved_by.strip(), eff_thread_id, now, now, row["id"]),
            )
            updated_row = conn.execute("SELECT * FROM escalations WHERE id = ?", (row["id"],)).fetchone()
            esc_obj = self._row_to_escalation(updated_row)

            if eff_task_id:
                conn.execute(
                    "UPDATE tasks SET status = 'running', updated_at = ? WHERE id = ? AND status = 'waiting_human'",
                    (now, eff_task_id),
                )
            elif eff_thread_id:
                conn.execute(
                    "UPDATE tasks SET status = 'running', updated_at = ? WHERE thread_id = ? AND status = 'waiting_human'",
                    (now, eff_thread_id),
                )

            dec_id = self._next_id(conn, "decisions", "dec")
            rationale = note.strip() or f"Human decision via {resolved_by}"
            conn.execute(
                """
                INSERT INTO decisions(
                    id, project_path, thread_id, escalation_id, beads_id,
                    tier, topic, choice, rationale, impact, created_at
                ) VALUES (?, ?, ?, ?, ?, 'tier2_human', ?, ?, ?, ?, ?)
                """,
                (
                    dec_id,
                    esc_obj["project_path"],
                    esc_obj["thread_id"],
                    esc_obj["id"],
                    esc_obj["beads_id"],
                    esc_obj["title"],
                    clean_choice,
                    rationale,
                    f"risk={esc_obj['risk_level']}",
                    now,
                ),
            )
            dec_row = conn.execute("SELECT * FROM decisions WHERE id = ?", (dec_id,)).fetchone()
            dec_obj = self._row_to_decision(dec_row)

            self._append_decision_markdown(dec_obj)

        return {"escalation": esc_obj, "decision": dec_obj}

    def dismiss_escalation(
        self,
        esc_id: str,
        reason: str = "",
        resolved_by: str = "cli",
    ) -> dict[str, Any]:
        """Dismiss a pending escalation without recording an active policy decision."""
        norm_id = self._normalize_esc_ref(esc_id)
        now = utc_now_iso()
        with self._locked_conn() as conn:
            row = conn.execute("SELECT * FROM escalations WHERE id = ?", (norm_id,)).fetchone()
            if row is None:
                raise StoreError(f"Escalation '{esc_id}' not found")
            if row["status"] != "pending":
                raise StoreError(f"Escalation '{row['id']}' is already {row['status']}")

            conn.execute(
                """
                UPDATE escalations
                SET status = 'dismissed', human_note = ?, resolved_by = ?,
                    updated_at = ?, resolved_at = ?
                WHERE id = ?
                """,
                (reason.strip(), resolved_by.strip(), now, now, row["id"]),
            )
            updated_row = conn.execute("SELECT * FROM escalations WHERE id = ?", (row["id"],)).fetchone()
            esc_obj = self._row_to_escalation(updated_row)

            eff_task_id = esc_obj.get("task_id") or ""
            eff_thread_id = esc_obj.get("thread_id") or ""
            if eff_task_id:
                conn.execute(
                    "UPDATE tasks SET status = 'running', updated_at = ? WHERE id = ? AND status = 'waiting_human'",
                    (now, eff_task_id),
                )
            elif eff_thread_id:
                conn.execute(
                    "UPDATE tasks SET status = 'running', updated_at = ? WHERE thread_id = ? AND status = 'waiting_human'",
                    (now, eff_thread_id),
                )
            return esc_obj

    def record_decision(
        self,
        project_path: str,
        topic: str,
        choice: str,
        rationale: str = "",
        thread_id: str = "",
        impact: str = "",
        beads_id: str = "",
        tier: str = "tier1_auto",
    ) -> dict[str, Any]:
        """Record an orchestrator decision in SQLite and sync `.orchestrator/decisions.md`."""
        norm_proj = normalize_project_path(project_path) if project_path else ""
        if not topic.strip() or not choice.strip():
            raise StoreError("Decision topic and choice cannot be empty")
        norm_tier = tier if tier in ("tier1_auto", "tier2_human") else "tier1_auto"
        now = utc_now_iso()

        with self._locked_conn() as conn:
            resolved_thread_id = thread_id.strip() or self._find_latest_active_thread_id_conn(conn, norm_proj)
            dec_id = self._next_id(conn, "decisions", "dec")
            conn.execute(
                """
                INSERT INTO decisions(
                    id, project_path, thread_id, escalation_id, beads_id,
                    tier, topic, choice, rationale, impact, created_at
                ) VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dec_id,
                    norm_proj,
                    resolved_thread_id,
                    beads_id.strip(),
                    norm_tier,
                    topic.strip(),
                    choice.strip(),
                    rationale.strip(),
                    impact.strip(),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM decisions WHERE id = ?", (dec_id,)).fetchone()
            dec_obj = self._row_to_decision(row)
            self._append_decision_markdown(dec_obj)

        return dec_obj

    def list_escalations(
        self,
        status: str | None = None,
        project_path: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List escalations filtered by optional status and project_path."""
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if project_path:
            clauses.append("project_path = ?")
            params.append(normalize_project_path(project_path))

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM escalations {where} ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))

        with self._locked_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_escalation(r) for r in rows]

    def count_escalations(self, status: str | None = None, project_path: str | None = None) -> int:
        """Count escalations matching optional status and project_path."""
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if project_path:
            clauses.append("project_path = ?")
            params.append(normalize_project_path(project_path))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._locked_conn() as conn:
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM escalations {where}", params).fetchone()
            return int(row["cnt"]) if row else 0

    def list_decisions(
        self,
        project_path: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List recorded decisions newest first."""
        clauses: list[str] = []
        params: list[Any] = []
        if project_path:
            clauses.append("project_path = ?")
            params.append(normalize_project_path(project_path))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM decisions {where} ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))

        with self._locked_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_decision(r) for r in rows]

    def _append_decision_markdown(self, dec: dict[str, Any]) -> None:
        proj_str = dec.get("project_path") or ""
        if not proj_str:
            return
        proj_dir = Path(proj_str)
        if not proj_dir.is_dir():
            return

        orch_dir = proj_dir / ".orchestrator"
        orch_dir.mkdir(parents=True, exist_ok=True)
        md_path = orch_dir / "decisions.md"
        if not md_path.exists():
            tpl = get_templates_dir() / "decisions.md"
            if tpl.exists():
                md_path.write_text(tpl.read_text(encoding="utf-8"), encoding="utf-8")
            else:
                md_path.write_text(
                    "# Orchestrator Decisions Ledger\n\n"
                    "Append-only log of Tier-1 orchestrator rulings and Tier-2 human approvals.\n\n",
                    encoding="utf-8",
                )

        tier_label = "Tier-2 Human Approval" if dec["tier"] == "tier2_human" else "Tier-1 Orchestrator"
        lines = [
            f"## [{dec['id']}] {dec['topic']} ({tier_label})",
            f"- **Time:** {dec['created_at']}",
            f"- **Choice:** {dec['choice']}",
        ]
        if dec.get("rationale"):
            lines.append(f"- **Rationale:** {dec['rationale']}")
        if dec.get("impact"):
            lines.append(f"- **Impact:** {dec['impact']}")
        if dec.get("thread_id"):
            lines.append(f"- **Thread:** `{dec['thread_id']}`")
        if dec.get("escalation_id"):
            lines.append(f"- **Escalation:** `{dec['escalation_id']}`")
        if dec.get("beads_id"):
            lines.append(f"- **Beads:** `{dec['beads_id']}`")
        lines.append("")

        existing = md_path.read_text(encoding="utf-8")
        sep = "\n" if existing and not existing.endswith("\n\n") else ""
        if existing and not existing.endswith("\n"):
            sep = "\n\n"
        with md_path.open("a", encoding="utf-8") as fh:
            fh.write(sep + "\n".join(lines) + "\n")

    def health_check(self) -> dict[str, Any]:
        """Verify SQLite read/write and lock acquisition."""
        with self._locked_conn() as conn:
            esc_row = conn.execute("SELECT COUNT(*) AS cnt FROM escalations").fetchone()
            dec_row = conn.execute("SELECT COUNT(*) AS cnt FROM decisions").fetchone()
            task_row = conn.execute("SELECT COUNT(*) AS cnt FROM tasks").fetchone()
        return {
            "ok": True,
            "db_path": str(self.db_path),
            "escalations": int(esc_row["cnt"]) if esc_row else 0,
            "decisions": int(dec_row["cnt"]) if dec_row else 0,
            "tasks": int(task_row["cnt"]) if task_row else 0,
        }


def format_escalation_resume_message(
    escalation: dict[str, Any],
    choice: str,
    note: str = "",
) -> str:
    """Build a concise resume instruction sent back to the Orchestrator thread."""
    label = ""
    for opt in escalation.get("options") or []:
        if str(opt.get("key") or "").lower() == choice.strip().lower():
            label = str(opt.get("label") or "")
            break
    chosen_text = f"{choice} ({label})" if label else choice
    lines = [
        f"[Human Resolution for {escalation['id']}: {escalation['title']}]",
        f"Decision: {chosen_text}",
    ]
    if note.strip():
        lines.append(f"Note: {note.strip()}")
    lines.append(
        "Proceed with execution using this decision. Record any further Tier-1 rulings via "
        "`orch_record_decision` (or `t3ctl gate decision`) and continue driving the remaining subtasks."
    )
    return "\n".join(lines)


def format_worker_model_guidance(effective_models: dict[str, Any]) -> str:
    """Format anti-inheritance instructions for `delegate_task` worker models."""
    wrk = effective_models.get("worker_model") or {}
    mode = str(wrk.get("mode") or "project_default")
    preview = effective_models.get("delegate_target_preview")

    if mode == "explicit" and preview:
        target_json = json.dumps(preview, ensure_ascii=False)
        return (
            "Worker model mode is **`explicit`** (do NOT let workers inherit the Orchestrator's heavy model/options).\n"
            "Call `orchestrator_capabilities` once per thread, then ALWAYS pass this exact `target` on `delegate_task` "
            "(notice `\"options\": {}` when empty explicitly clears inherited thought/effort options):\n"
            f"```json\n{target_json}\n```"
        )

    if mode == "inherit":
        return (
            "Worker model mode is **`inherit`**: delegated workers may inherit the Orchestrator's model and options "
            "directly (omit `target` unless a specific subtask needs a different model)."
        )

    lines = [
        "Worker model mode is **`project_default`**.",
        "IMPORTANT: In T3 Code, `delegate_task` inherits the parent Orchestrator's model and options by default if `target` is omitted. "
        "To prevent worker agents from inheriting heavy Orchestrator settings:",
        "1. Call `t3_project_read` first to inspect `defaultModelSelection` for this project, and call `orchestrator_capabilities` once.",
        "2. If `defaultModelSelection` defines a provider/model, pass it explicitly in `delegate_task.target` "
        "(pass `\"options\": {}` if `defaultModelSelection.options` is empty/unset to clear inherited options).",
    ]
    if preview:
        fallback_json = json.dumps(preview, ensure_ascii=False)
        lines.append(
            f"3. If `defaultModelSelection` is unset on the project, pass this fallback `target` instead:\n```json\n{fallback_json}\n```"
        )
    else:
        lines.append(
            "3. If `defaultModelSelection` is unset on the project, pick a fast coding model from `orchestrator_capabilities` "
            "and pass `target` explicitly (or omit only if no distinct worker model is available)."
        )
    return "\n".join(lines)


def build_orchestrator_prompt(
    goal: str,
    project_path: str,
    store: OrchestratorStore,
    task_id: str = "",
    *,
    cfg: Config | None = None,
    effective_models: dict[str, Any] | None = None,
) -> str:
    """Wrap a user goal with Orchestrator policy, worker model guidance, and dual-channel gate tools."""
    proj_dir = Path(project_path)
    policy_path = proj_dir / ".orchestrator" / "POLICY.md"
    if not policy_path.is_file():
        policy_path = get_templates_dir() / "POLICY.md"

    policy_excerpt = ""
    if policy_path.is_file():
        policy_lines = policy_path.read_text(encoding="utf-8").splitlines()
        policy_excerpt = "\n".join(policy_lines[:60])

    active_cfg = cfg or store._get_config()
    eff = effective_models or resolve_effective_models(active_cfg, project_path)
    worker_guidance = format_worker_model_guidance(eff)

    recent_decisions = store.list_decisions(project_path=project_path, limit=8)
    dec_lines = [
        f"- [{d['id']}] {d['topic']}: {d['choice']} ({d['tier']})"
        for d in recent_decisions
    ]
    dec_block = "\n".join(dec_lines) if dec_lines else "- (none recorded yet)"
    task_line = f"\n- **Task ID:** `{task_id}`" if task_id else ""
    task_flag = f" --task {task_id}" if task_id else ""

    return (
        "You are the **Orchestrator** for this project.\n\n"
        f"## Target Goal\n{goal.strip()}\n"
        f"{task_line}\n- **Project Path:** `{project_path}`\n\n"
        "## Operating Rules (Dual-Channel Gate: MCP preferred, CLI fallback)\n"
        "1. Load policy & decisions first via `orch_get_policy` (fallback: `t3ctl gate policy --project .` or read `.orchestrator/POLICY.md`), "
        "and check `orch_ledger_ready` if Beads is active.\n"
        "2. Break independent subtasks into parallel worker threads using `delegate_task` with `isolation: \"worktree\"` "
        "(assign clear file ownership & interface contracts; serialize conflicting edits).\n"
        "3. Absorb Tier-0/Tier-1 routine decisions yourself and log non-trivial Tier-1 rulings via `orch_record_decision` "
        "(or fallback CLI: `t3ctl gate decision --project . --topic \"...\" --choice \"...\" --rationale \"...\"`).\n"
        "4. Only stop and escalate to the human when hitting Tier-2 gates (irreversible side effects, destructive schema/data changes, "
        "true business ambiguity, or 2-retry circuit-breakers) via `orch_escalate_to_human` "
        f"(or fallback CLI: `t3ctl gate escalate --project .{task_flag} --title \"...\" --summary \"...\" --option \"A:...\" --option \"B:...\" --recommended A`).\n"
        "5. Run deterministic verification (build/tests/lint) before reporting completion.\n\n"
        f"## Worker Model Delegation Policy\n{worker_guidance}\n\n"
        f"## Recent Project Decisions\n{dec_block}\n\n"
        f"## Policy Reference ({policy_path.name})\n{policy_excerpt}\n"
    )


def dispatch_task_to_t3(
    store: OrchestratorStore,
    adapter: Any,
    task_id: str,
    *,
    orchestrator: bool = True,
    options: list[str] | None = None,
    wait: bool = False,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Start a T3 thread for a stored task with resolved model tiering and bind thread_id."""
    task = store.get_task(task_id)
    if task is None:
        raise StoreError(f"Task '{task_id}' not found")

    active_cfg = cfg or store._get_config()
    eff: dict[str, Any] | None = None
    if orchestrator:
        eff = resolve_effective_models(
            active_cfg,
            task["project_path"],
            task_provider=task.get("provider", ""),
            task_model=task.get("model", ""),
            task_options=options if options is not None else task.get("options"),
        )
        orch_m = eff["orchestrator_model"]
        provider = orch_m.get("provider") or None
        model = orch_m.get("model") or None
        eff_opts = orch_m.get("options") or None
        prompt = build_orchestrator_prompt(
            task["goal"],
            task["project_path"],
            store,
            task_id=task["id"],
            cfg=active_cfg,
            effective_models=eff,
        )
    else:
        provider = task.get("provider") or None
        model = task.get("model") or None
        raw_opts = options if options is not None else task.get("options")
        eff_opts = parse_option_strings(raw_opts) or None
        validate_model_spec(provider or "", model or "", eff_opts or [], label="plain_task")
        prompt = task["goal"]

    result = adapter.start_thread(
        task["project_path"],
        prompt,
        title=task["title"],
        worktree=task.get("worktree") or None,
        branch=task.get("branch") or None,
        provider=provider,
        model=model,
        options=eff_opts,
        wait=wait,
    )
    tid = str(result.get("threadId") or "").strip()
    updated = store.update_task(task["id"], status="running", thread_id=tid)
    return {"task": updated, "result": result, "effectiveModels": eff}
