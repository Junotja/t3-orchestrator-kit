"""Persistent SQLite + Markdown decision and escalation store."""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Iterator

from .config import Config, get_db_path, get_templates_dir, load_config, normalize_project_path


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS escalations (
    id TEXT PRIMARY KEY,
    project_path TEXT NOT NULL,
    thread_id TEXT NOT NULL DEFAULT '',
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
        with self.lock_path.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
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
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def _ensure_schema(self) -> None:
        with self._locked_conn() as conn:
            conn.executescript(SCHEMA_SQL)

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
    def _row_to_escalation(row: sqlite3.Row) -> dict[str, Any]:
        try:
            options = json.loads(row["options_json"] or "[]")
        except json.JSONDecodeError:
            options = []
        return {
            "id": row["id"],
            "project_path": row["project_path"],
            "thread_id": row["thread_id"],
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
        context: str = "",
        blocking: bool = True,
        beads_id: str = "",
    ) -> dict[str, Any]:
        """Create a pending Tier-2 escalation, deduplicating open (thread_id, title)."""
        norm_proj = normalize_project_path(project_path) if project_path else ""
        clean_title = title.strip()
        clean_summary = summary.strip()
        if not clean_title:
            raise StoreError("Escalation title cannot be empty")

        norm_opts = normalize_options(options)
        now = utc_now_iso()
        norm_risk = risk_level if risk_level in ("high", "critical", "ambiguity", "circuit_breaker") else "ambiguity"

        created = True
        esc_obj: dict[str, Any]
        with self._locked_conn() as conn:
            existing = conn.execute(
                """
                SELECT * FROM escalations
                WHERE status = 'pending' AND thread_id = ? AND title = ? AND project_path = ?
                LIMIT 1
                """,
                (thread_id.strip(), clean_title, norm_proj),
            ).fetchone()

            if existing is not None:
                created = False
                conn.execute(
                    """
                    UPDATE escalations
                    SET summary = ?, options_json = ?, recommended = ?, risk_level = ?,
                        blocking = ?, context = ?, beads_id = ?, updated_at = ?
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
                        id, project_path, thread_id, beads_id, title, summary,
                        options_json, recommended, risk_level, blocking, context,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        esc_id,
                        norm_proj,
                        thread_id.strip(),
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
        """Resolve a pending escalation, record a tier2_human decision, and sync decisions.md."""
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

            conn.execute(
                """
                UPDATE escalations
                SET status = 'resolved', human_choice = ?, human_note = ?,
                    resolved_by = ?, updated_at = ?, resolved_at = ?
                WHERE id = ?
                """,
                (clean_choice, note.strip(), resolved_by.strip(), now, now, row["id"]),
            )
            updated_row = conn.execute("SELECT * FROM escalations WHERE id = ?", (row["id"],)).fetchone()
            esc_obj = self._row_to_escalation(updated_row)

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
            return self._row_to_escalation(updated_row)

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
                    thread_id.strip(),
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
            row = conn.execute("SELECT COUNT(*) AS cnt FROM escalations").fetchone()
            esc_count = int(row["cnt"]) if row else 0
            dec_row = conn.execute("SELECT COUNT(*) AS cnt FROM decisions").fetchone()
            dec_count = int(dec_row["cnt"]) if dec_row else 0
        return {
            "ok": True,
            "db_path": str(self.db_path),
            "escalations": esc_count,
            "decisions": dec_count,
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
        "Proceed with execution using this decision. If additional Tier-1 adjustments are needed, "
        "record them via orch_record_decision and continue driving the remaining tasks."
    )
    return "\n".join(lines)


def build_orchestrator_prompt(
    goal: str,
    project_path: str,
    store: OrchestratorStore,
) -> str:
    """Wrap a user goal with Orchestrator policy, recent decisions, and tool instructions."""
    proj_dir = Path(project_path)
    policy_path = proj_dir / ".orchestrator" / "POLICY.md"
    if not policy_path.is_file():
        policy_path = get_templates_dir() / "POLICY.md"

    policy_excerpt = ""
    if policy_path.is_file():
        policy_lines = policy_path.read_text(encoding="utf-8").splitlines()
        policy_excerpt = "\n".join(policy_lines[:60])

    recent_decisions = store.list_decisions(project_path=project_path, limit=8)
    dec_lines = [
        f"- [{d['id']}] {d['topic']}: {d['choice']} ({d['tier']})"
        for d in recent_decisions
    ]
    dec_block = "\n".join(dec_lines) if dec_lines else "- (none recorded yet)"

    return (
        "You are the **Orchestrator** for this project.\n\n"
        f"## Target Goal\n{goal.strip()}\n\n"
        "## Operating Rules\n"
        "1. Read project policy via `orch_get_policy` (or `.orchestrator/POLICY.md`) and `orch_ledger_ready` if Beads is active.\n"
        "2. Break independent subtasks into parallel worker threads using `delegate_task` with `isolation: \"worktree\"` "
        "(use clear file ownership & interface contracts; serialize conflicting edits).\n"
        "3. Absorb Tier-0/Tier-1 routine decisions yourself and log non-trivial Tier-1 rulings via `orch_record_decision`.\n"
        "4. Only stop and escalate to the human via `orch_escalate_to_human` (with 2-4 concrete options and a `recommended` key) "
        "when hitting Tier-2 gates: irreversible side effects, destructive schema/data changes, true business ambiguity, or retry circuit-breakers.\n"
        "5. Run deterministic verification (build/tests/lint) before reporting completion.\n\n"
        f"## Recent Project Decisions\n{dec_block}\n\n"
        f"## Policy Reference ({policy_path.name})\n{policy_excerpt}\n"
    )
