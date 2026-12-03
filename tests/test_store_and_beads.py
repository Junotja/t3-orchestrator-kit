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
    build_orchestrator_prompt,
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


if __name__ == "__main__":
    unittest.main()
