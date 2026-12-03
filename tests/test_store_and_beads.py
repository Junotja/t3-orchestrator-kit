"""Tests for OrchestratorStore (SQLite + decisions.md) and BeadsAdapter."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from t3_orch.beads_adapter import BeadsAdapter
from t3_orch.config import (
    Config,
    normalize_contract_items,
    normalize_trust_mode,
    options_list_to_dict,
    resolve_effective_models,
    save_project_model_overrides,
    validate_model_spec,
)
from t3_orch.store import (
    OrchestratorStore,
    StoreError,
    _acquire_file_lock,
    _release_file_lock,
    build_clause_tracker,
    build_orchestrator_prompt,
    format_trust_and_audit_guidance,
)


MOCK_BD_SCRIPT = """#!/usr/bin/env python3
import json, sys
from pathlib import Path

args = sys.argv[1:]
if args[:1] == ["init"]:
    Path(".beads").mkdir(exist_ok=True)
    print("Initialized .beads")
    sys.exit(0)
if args[:1] == ["ready"]:
    print(json.dumps([{"id": "bd-10", "status": "open", "title": "Wire OAuth"}]))
    sys.exit(0)
if args[:1] == ["list"]:
    print(json.dumps([
        {"id": "bd-10", "status": "open", "title": "Wire OAuth"},
        {"id": "bd-11", "status": "blocked", "title": "Add E2E"},
    ]))
    sys.exit(0)
if args[:1] == ["show"]:
    print(json.dumps({"id": args[1], "status": "open", "title": "Wire OAuth"}))
    sys.exit(0)
sys.exit(1)
"""


class TestStoreAndBeads(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.proj_dir = self.tmp_path / "proj"
        self.proj_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.tmp_path / "orchestrator.db"
        self.hook_log = self.tmp_path / "hook.json"
        cfg = Config(
            projects=[{"name": "proj", "path": str(self.proj_dir)}],
            hooks={"on_escalate_cmd": f"cat > {self.hook_log}"},
        )
        self.store = OrchestratorStore(db_path=self.db_path, config=cfg)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_escalation_dedup_hook_resolve_and_markdown_sync(self) -> None:
        res1 = self.store.create_escalation(
            project_path=str(self.proj_dir),
            title="Switch JWT signing algorithm?",
            summary="Legacy clients may fail if switching RS256 -> EdDSA immediately.",
            options=[
                {"key": "A", "label": "Dual-verify RS256 + EdDSA", "detail": "Safe migration"},
                {"key": "B", "label": "Hard switch to EdDSA", "detail": "Breaks old tokens"},
            ],
            recommended="A",
            risk_level="high",
            thread_id="1111aaaa-0000-0000-0000-000000000001",
            beads_id="bd-10",
        )
        self.assertTrue(res1["created"])
        esc_id = res1["escalation"]["id"]
        self.assertEqual(esc_id, "esc-0001")
        self.assertTrue(self.hook_log.is_file())
        hook_data = json.loads(self.hook_log.read_text(encoding="utf-8"))
        self.assertEqual(hook_data["id"], "esc-0001")

        # Deduplication for identical pending (thread_id, title, project_path)
        res2 = self.store.create_escalation(
            project_path=str(self.proj_dir),
            title="Switch JWT signing algorithm?",
            summary="Updated summary",
            options=[{"key": "A", "label": "Dual-verify"}],
            recommended="A",
            risk_level="high",
            thread_id="1111aaaa-0000-0000-0000-000000000001",
        )
        self.assertFalse(res2["created"])
        self.assertEqual(res2["escalation"]["id"], "esc-0001")
        self.assertEqual(res2["escalation"]["summary"], "Updated summary")

        # Short numeric ref lookup
        fetched = self.store.get_escalation("1")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["id"], "esc-0001")

        # Resolve escalation -> records tier2_human decision & appends .orchestrator/decisions.md
        resolved = self.store.resolve_escalation("esc-0001", choice="A", note="Keep backward compat", resolved_by="cli")
        self.assertEqual(resolved["escalation"]["status"], "resolved")
        self.assertEqual(resolved["decision"]["tier"], "tier2_human")

        # Resolving again fails cleanly
        with self.assertRaises(StoreError):
            self.store.resolve_escalation("esc-0001", choice="B")

        # Tier-1 decision recording
        dec1 = self.store.record_decision(
            project_path=str(self.proj_dir),
            topic="Token TTL",
            choice="Keep 15m access token",
            rationale="Matches existing security spec",
            thread_id="1111aaaa-0000-0000-0000-000000000001",
        )
        self.assertEqual(dec1["tier"], "tier1_auto")

        decisions_md = (self.proj_dir / ".orchestrator" / "decisions.md").read_text(encoding="utf-8")
        self.assertIn("Tier-2 Human Approval", decisions_md)
        self.assertIn("Tier-1 Orchestrator", decisions_md)
        self.assertIn("Keep backward compat", decisions_md)
        self.assertIn("Keep 15m access token", decisions_md)

    def test_dismiss_and_concurrent_writes(self) -> None:
        r = self.store.create_escalation(
            project_path=str(self.proj_dir),
            title="Temp question",
            summary="No longer relevant",
        )
        dismissed = self.store.dismiss_escalation(r["escalation"]["id"], reason="Superseded")
        self.assertEqual(dismissed["status"], "dismissed")

        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                self.store.record_decision(
                    project_path=str(self.proj_dir),
                    topic=f"Concurrent topic {idx}",
                    choice=f"Option {idx}",
                )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        all_decs = self.store.list_decisions(project_path=str(self.proj_dir), limit=20)
        self.assertEqual(len(all_decs), 8)

    def test_beads_adapter_fallback_and_mock_bd(self) -> None:
        missing_bd = BeadsAdapter(bd_bin="/nonexistent/bd-binary")
        self.assertFalse(missing_bd.is_available())
        res_missing = missing_bd.ready(str(self.proj_dir))
        self.assertFalse(res_missing["available"])
        self.assertEqual(res_missing["items"], [])
        self.assertIn("brew install beads", res_missing["hint"])

        mock_bd = self.tmp_path / "bd"
        mock_bd.write_text(MOCK_BD_SCRIPT, encoding="utf-8")
        mock_bd.chmod(mock_bd.stat().st_mode | stat.S_IXUSR)

        bd = BeadsAdapter(bd_bin=str(mock_bd))
        self.assertTrue(bd.is_available())
        self.assertFalse(bd.is_initialized(str(self.proj_dir)))

        init_res = bd.init_project(str(self.proj_dir))
        self.assertEqual(init_res["error"], "")
        self.assertTrue(bd.is_initialized(str(self.proj_dir)))

        ready_res = bd.ready(str(self.proj_dir))
        self.assertEqual(len(ready_res["items"]), 1)
        self.assertEqual(ready_res["items"][0]["id"], "bd-10")

        list_res = bd.list_issues(str(self.proj_dir))
        self.assertEqual(len(list_res["items"]), 2)

    def test_tasks_auto_thread_binding_and_v1_schema_migration(self) -> None:
        task = self.store.create_task(
            str(self.proj_dir),
            "Refactor auth flow and add tests",
            priority="P0",
            provider="codex",
            model="gpt-5-codex",
        )
        self.assertEqual(task["id"], "task-0001")
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["priority"], "P0")

        updated = self.store.update_task("1", status="running", thread_id="thread-abc-123")
        self.assertEqual(updated["status"], "running")
        self.assertEqual(updated["thread_id"], "thread-abc-123")

        # Escalate WITHOUT passing thread_id -> store auto-binds latest active thread_id & flips task to waiting_human
        esc_res = self.store.create_escalation(
            project_path=str(self.proj_dir),
            title="Confirm OAuth scope reduction",
            summary="Remove unused offline_access scope?",
            options=[{"key": "A", "label": "Remove"}, {"key": "B", "label": "Keep"}],
            recommended="A",
        )
        self.assertEqual(esc_res["escalation"]["thread_id"], "thread-abc-123")
        waiting_task = self.store.get_task("task-0001")
        self.assertIsNotNone(waiting_task)
        self.assertEqual(waiting_task["status"], "waiting_human")

        # Resolve escalation -> flips task back to running
        self.store.resolve_escalation(esc_res["escalation"]["id"], choice="A", resolved_by="cli")
        resumed_task = self.store.get_task("task-0001")
        self.assertEqual(resumed_task["status"], "running")

        deleted = self.store.delete_task("task-0001")
        self.assertEqual(deleted["id"], "task-0001")
        self.assertIsNone(self.store.get_task("task-0001"))

        # Verify v0.1 DB without task_id column migrates cleanly
        v1_db = self.tmp_path / "v1_legacy.db"
        conn = sqlite3.connect(str(v1_db))
        conn.execute(
            """
            CREATE TABLE escalations (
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
            )
            """
        )
        conn.commit()
        conn.close()

        migrated_store = OrchestratorStore(db_path=v1_db)
        m_res = migrated_store.create_escalation(
            project_path=str(self.proj_dir),
            title="Legacy DB test",
            summary="Should migrate cleanly",
            task_id="task-0009",
        )
        self.assertEqual(m_res["escalation"]["task_id"], "task-0009")

        # Verify lock helper directly
        lock_file = self.tmp_path / "manual.lock"
        with lock_file.open("a+b") as fh:
            _acquire_file_lock(fh)
            _release_file_lock(fh)

    def test_model_tiering_precedence_prompts_and_v2_task_migration(self) -> None:
        # Validation rules
        with self.assertRaises(ValueError):
            validate_model_spec("antigravity", "", [], label="test")
        with self.assertRaises(ValueError):
            validate_model_spec("", "gemini-4", ["thought_level=high"], label="test")
        self.assertEqual(options_list_to_dict(["thought_level=medium", "fastMode=true"]), {
            "thought_level": "medium",
            "fastMode": True,
        })

        # 3-tier precedence: task > project models.json > global config
        cfg = Config(
            orchestrator_model={
                "provider": "antigravity",
                "model": "gemini-pro-orchestrator-neon",
                "options": ["thought_level=high"],
            },
            worker_model={
                "mode": "explicit",
                "provider": "antigravity",
                "model": "gemini-4-carbon",
                "options": [],
            },
        )
        eff_global = resolve_effective_models(cfg, str(self.proj_dir))
        self.assertEqual(eff_global["sources"]["orchestrator"], "global")
        self.assertEqual(eff_global["delegate_target_preview"], {
            "providerInstanceId": "antigravity",
            "model": "gemini-4-carbon",
            "options": {},
        })

        # Explicit prompt injects exact JSON with empty options {} to clear inherited options
        prompt_explicit = build_orchestrator_prompt("Goal A", str(self.proj_dir), self.store, cfg=cfg)
        self.assertIn('"options": {}', prompt_explicit)
        self.assertIn('"model": "gemini-4-carbon"', prompt_explicit)

        # Project override
        save_project_model_overrides(
            str(self.proj_dir),
            {
                "orchestrator_model": {
                    "provider": "antigravity",
                    "model": "claude-opus-5-5",
                    "options": ["thought_level=medium"],
                },
                "worker_model": {
                    "mode": "project_default",
                    "provider": "",
                    "model": "",
                    "options": [],
                },
            },
        )
        eff_proj = resolve_effective_models(cfg, str(self.proj_dir))
        self.assertEqual(eff_proj["sources"]["orchestrator"], "project")
        self.assertEqual(eff_proj["orchestrator_model"]["model"], "claude-opus-5-5")
        self.assertEqual(eff_proj["worker_model"]["mode"], "project_default")

        prompt_proj_def = build_orchestrator_prompt("Goal B", str(self.proj_dir), self.store, cfg=cfg)
        self.assertIn("t3_project_read", prompt_proj_def)

        # Task override (switching to codex clears antigravity thought_level!)
        eff_task = resolve_effective_models(
            cfg,
            str(self.proj_dir),
            task_provider="codex",
            task_model="gpt-5-codex",
        )
        self.assertEqual(eff_task["sources"]["orchestrator"], "task")
        self.assertEqual(eff_task["orchestrator_model"]["options"], [])

        # Verify inherit mode prompt
        cfg_inh = Config(worker_model={"mode": "inherit", "provider": "", "model": "", "options": []})
        prompt_inh = build_orchestrator_prompt(
            "Goal C",
            str(self.proj_dir),
            self.store,
            effective_models=resolve_effective_models(cfg_inh),
        )
        self.assertIn("`inherit`", prompt_inh)

        # Verify v0.2 tasks table without options_json migrates cleanly
        v2_db = self.tmp_path / "v2_legacy.db"
        conn = sqlite3.connect(str(v2_db))
        conn.execute(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                project_path TEXT NOT NULL,
                title TEXT NOT NULL,
                goal TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'P1',
                status TEXT NOT NULL DEFAULT 'queued',
                thread_id TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                worktree TEXT NOT NULL DEFAULT '',
                branch TEXT NOT NULL DEFAULT '',
                beads_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
        conn.close()
        migrated_v2 = OrchestratorStore(db_path=v2_db)
        mtask = migrated_v2.create_task(
            str(self.proj_dir),
            "Legacy task migration",
            provider="antigravity",
            model="gemini-pro-orchestrator-neon",
            options=["thought_level=high"],
        )
        self.assertEqual(mtask["options"], ["thought_level=high"])

    def test_v04_trust_mode_contract_interactions_audit_and_v3_migration(self) -> None:
        # Trust mode & goal contract normalization
        self.assertEqual(normalize_trust_mode(""), "strict")
        self.assertEqual(normalize_trust_mode("", allow_empty=True), "")
        self.assertEqual(normalize_trust_mode("BALANCED"), "balanced")
        with self.assertRaises(ValueError):
            normalize_trust_mode("unsafe")

        reqs = normalize_contract_items("- [R1]: Support JWT rotation\n2) Keep A11y contrast\n", "R")
        self.assertEqual(reqs, [
            {"id": "R1", "text": "Support JWT rotation"},
            {"id": "R2", "text": "Keep A11y contrast"},
        ])
        reds = normalize_contract_items(["X1: Never drop legacy column"], "X")
        self.assertEqual(reds, [{"id": "X1", "text": "Never drop legacy column"}])
        cases = normalize_contract_items(["Expired token returns 401"], "C")
        self.assertEqual(cases, [{"id": "C1", "text": "Expired token returns 401"}])

        # Prompt injection across strict / balanced / autonomous
        p_strict = build_orchestrator_prompt(
            "Harden auth",
            str(self.proj_dir),
            self.store,
            task_id="task-0001",
            trust_mode="strict",
            requirements=reqs,
            redlines=reds,
            acceptance_cases=cases,
        )
        self.assertIn("[Plan Approval]", p_strict)
        self.assertIn('role: "review"', p_strict)
        self.assertIn("orch_log_interaction", p_strict)
        self.assertIn("[R1] Support JWT rotation", p_strict)
        self.assertIn("[X1] Never drop legacy column", p_strict)
        self.assertIn("[C1] Expired token returns 401", p_strict)

        self.assertNotIn("[Plan Approval]", format_trust_and_audit_guidance("balanced"))
        self.assertNotIn("[Plan Approval]", format_trust_and_audit_guidance("autonomous"))

        p_bal = build_orchestrator_prompt("Goal bal", str(self.proj_dir), self.store, trust_mode="balanced")
        self.assertIn("No Pre-Execution Pause", p_bal)
        self.assertNotIn("Mandatory Pre-Execution Plan Gate", p_bal)
        self.assertIn('role: "review"', p_bal)

        p_auto = build_orchestrator_prompt("Goal auto", str(self.proj_dir), self.store, trust_mode="autonomous")
        self.assertNotIn("Mandatory Pre-Execution Plan Gate", p_auto)
        self.assertIn("orch_log_interaction", p_auto)

        # Create structured contract task, bind running thread, and test clause state transitions
        task = self.store.create_task(
            str(self.proj_dir),
            "Implement auth rotation",
            trust_mode="strict",
            requirements=["Support JWT rotation", "Preserve audit trail"],
            redlines=["Do not weaken existing tests"],
            acceptance_cases=["Expired key returns 401"],
        )
        self.store.update_task(task["id"], status="running", thread_id="root-thread-1")

        # Initial: all pending
        t0 = {c["id"]: c["status"] for c in build_clause_tracker(task, [])}
        self.assertEqual(t0, {"R1": "pending", "R2": "pending", "X1": "pending", "C1": "pending"})

        # Delegate R1 (auto-binds task_id & parent_thread_id from project's active running task!)
        ev1 = self.store.log_interaction(
            str(self.proj_dir),
            "delegate",
            "Assigned R1 & C1 to worker-auth",
            worker_name="worker-auth",
            worker_role="implementation",
            worker_model="antigravity/claude-sonnet-5-5",
            status="in_progress",
            clause_ids=["R1", "C1"],
            files=["auth/jwt.py"],
        )
        self.assertEqual(ev1["id"], "int-0001")
        self.assertEqual(ev1["task_id"], task["id"])
        self.assertEqual(ev1["parent_thread_id"], "root-thread-1")

        evs = self.store.list_interactions(task_id=task["id"], ascending=True)
        t1 = {c["id"]: c["status"] for c in build_clause_tracker(task, evs)}
        self.assertEqual(t1["R1"], "in_progress")
        self.assertEqual(t1["R2"], "pending")

        # Rework on R1 -> flips R1 to attention
        self.store.log_interaction(
            str(self.proj_dir),
            "rework",
            "Missing clock skew leeway test for R1",
            parent_thread_id="root-thread-1",
            worker_name="worker-auth",
            status="warn",
            clause_ids=["R1"],
        )
        evs = self.store.list_interactions(task_id=task["id"], ascending=True)
        t2 = {c["id"]: c["status"] for c in build_clause_tracker(task, evs)}
        self.assertEqual(t2["R1"], "attention")

        # Reviewer pass on R1, X1, C1 -> verified
        self.store.log_interaction(
            str(self.proj_dir),
            "review",
            "Read-only reviewer verified diff & tests against R1, X1, C1",
            task_id=task["id"],
            worker_name="reviewer",
            worker_role="review",
            worker_model="antigravity/claude-sonnet-5-5",
            status="pass",
            clause_ids=["R1", "X1", "C1"],
            verification="pytest tests/test_auth.py: 12 passed",
        )
        evs = self.store.list_interactions(task_id=task["id"], ascending=True)
        t3 = {c["id"]: c for c in build_clause_tracker(task, evs)}
        self.assertEqual(t3["R1"]["status"], "verified")
        self.assertEqual(t3["X1"]["status"], "verified")
        self.assertEqual(t3["C1"]["status"], "verified")
        self.assertEqual(t3["R1"]["workers"], ["worker-auth", "reviewer"])
        self.assertEqual(t3["R2"]["status"], "pending")

        # Verify v0.3 DB (with options_json on tasks, missing v0.4 columns & interactions table) migrates cleanly
        v3_db = self.tmp_path / "v3_legacy.db"
        conn = sqlite3.connect(str(v3_db))
        conn.execute(
            """
            CREATE TABLE tasks (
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
            )
            """
        )
        conn.commit()
        conn.close()
        migrated_v3 = OrchestratorStore(db_path=v3_db)
        mt = migrated_v3.create_task(
            str(self.proj_dir),
            "Migrated v0.3 DB task",
            trust_mode="balanced",
            requirements=["Verify v0.3 migration"],
        )
        self.assertEqual(mt["trust_mode"], "balanced")
        self.assertEqual(mt["requirements"], [{"id": "R1", "text": "Verify v0.3 migration"}])
        mi = migrated_v3.log_interaction(
            str(self.proj_dir),
            "plan",
            "Planned migrated task",
            task_id=mt["id"],
            clause_ids=["R1"],
        )
        self.assertEqual(mi["id"], "int-0001")
        self.assertEqual(migrated_v3.health_check()["interactions"], 1)


if __name__ == "__main__":
    unittest.main()
