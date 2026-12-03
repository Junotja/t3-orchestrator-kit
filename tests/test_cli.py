"""End-to-end CLI tests for `bin/t3ctl` including narrow-screen formatting."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN_CLI = ROOT / "bin" / "t3ctl"
if str(ROOT) not in sys.path if "sys" in globals() else False:
    pass
import sys

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from t3_orch.store import OrchestratorStore


MOCK_T3_CLI = """#!/usr/bin/env python3
import json, os, sys

log_file = os.environ.get("MOCK_T3_LOG", "")
args = sys.argv[1:]
stdin_data = sys.stdin.read() if not sys.stdin.isatty() else ""
if log_file:
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"args": args, "stdin": stdin_data}) + "\\n")

if args[:1] == ["status"]:
    print(json.dumps({
        "service": {"supported": True, "installed": False, "installedVersion": None, "otherBaseDir": None},
        "connect": {"enabled": False, "revoked": False},
        "lan": {"enabled": False, "inheritedDefault": False, "hostOverride": None},
    }))
    sys.exit(0)

if args[:2] == ["thread", "list"]:
    print(json.dumps([
        {
            "threadId": "aaaa1111-0000-0000-0000-000000000001",
            "projectId": "proj-1",
            "title": "统筹主线程：重构系统认证模块与测试用例",
            "link": "https://app.t3.codes/threads/env/aaaa1111",
            "status": "running",
            "model": "gemini-pro-orchestrator-neon",
            "parentThreadId": None,
            "relationshipToParent": None,
            "updatedAt": "2026-12-02T08:10:00Z",
        },
        {
            "threadId": "bbbb2222-0000-0000-0000-000000000002",
            "projectId": "proj-1",
            "title": "Subagent: Migrate OAuth callback handler",
            "link": "https://app.t3.codes/threads/env/bbbb2222",
            "status": "waiting",
            "model": "gpt-5-codex",
            "parentThreadId": "aaaa1111-0000-0000-0000-000000000001",
            "relationshipToParent": "delegate",
            "updatedAt": "2026-12-02T08:09:00Z",
        },
    ]))
    sys.exit(0)

if args[:2] == ["thread", "show"]:
    tid = [x for x in args[2:] if not x.startswith("--") and not x.isdigit()][0]
    code_lines = "\\n".join(f"line_{i} = {i}" for i in range(10))
    print(json.dumps({
        "thread": {
            "threadId": tid,
            "projectId": "proj-1",
            "title": "统筹主线程",
            "status": "waiting" if tid.startswith("bbbb") else "running",
            "model": "gemini-pro-orchestrator-neon",
            "branch": "feat/auth",
            "worktreePath": "/tmp/wt-auth",
            "pendingRequestCount": 1 if tid.startswith("bbbb") else 0,
            "itemCount": 2,
            "link": f"https://app.t3.codes/threads/env/{tid[:8]}",
        },
        "messages": [
            {"role": "user", "runId": "r1", "text": "Start task"},
            {"role": "assistant", "runId": "r1", "text": f"Summary\\n```python\\n{code_lines}\\n```\\nDone"},
        ],
    }))
    sys.exit(0)

if args[:2] == ["thread", "start"]:
    print(json.dumps({"threadId": "cccc3333-0000-0000-0000-000000000003", "status": "running"}))
    sys.exit(0)

if args[:2] == ["thread", "send"]:
    print(json.dumps({"threadId": args[-2], "ok": True}))
    sys.exit(0)

sys.exit(2)
"""


class TestCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.home_dir = self.tmp_path / "orch-home"
        self.proj_dir = self.tmp_path / "demo-proj"
        self.proj_dir.mkdir(parents=True, exist_ok=True)
        self.mock_t3 = self.tmp_path / "t3"
        self.mock_t3.write_text(MOCK_T3_CLI, encoding="utf-8")
        self.mock_t3.chmod(self.mock_t3.stat().st_mode | stat.S_IXUSR)
        self.log_file = self.tmp_path / "t3-calls.jsonl"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(self, *args: str, columns: int = 45) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["T3_ORCH_HOME"] = str(self.home_dir)
        env["T3_BIN"] = str(self.mock_t3)
        env["MOCK_T3_LOG"] = str(self.log_file)
        env["BD_BIN"] = "/nonexistent/bd"
        env["COLUMNS"] = str(columns)
        return subprocess.run(
            [str(BIN_CLI), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )

    def test_full_cli_lifecycle_and_mobile_width(self) -> None:
        init_res = self._run_cli("init-project", str(self.proj_dir), "--name", "demo")
        self.assertEqual(init_res.returncode, 0, msg=init_res.stderr)
        self.assertTrue((self.proj_dir / ".orchestrator" / "POLICY.md").is_file())
        self.assertTrue((self.proj_dir / ".orchestrator" / "WORKFLOW.md").is_file())
        self.assertTrue((self.proj_dir / ".orchestrator" / "decisions.md").is_file())

        proj_ls = self._run_cli("project", "ls")
        self.assertEqual(proj_ls.returncode, 0)
        self.assertIn("demo", proj_ls.stdout)

        # Create a pending Tier-2 escalation directly in store
        store = OrchestratorStore(db_path=self.home_dir / "orchestrator.db")
        store.create_escalation(
            project_path=str(self.proj_dir),
            title="Approve prod webhook migration?",
            summary="Changes webhook signature header.",
            options=[{"key": "A", "label": "Dual headers"}, {"key": "B", "label": "Replace header"}],
            recommended="A",
            risk_level="high",
            thread_id="aaaa1111-0000-0000-0000-000000000001",
        )

        ls_res = self._run_cli("ls", "--all", columns=45)
        self.assertEqual(ls_res.returncode, 0, msg=ls_res.stderr)
        self.assertIn("aaaa11", ls_res.stdout)
        self.assertIn("(!)", ls_res.stdout)

        tree_res = self._run_cli("tree", "--all", columns=45)
        self.assertEqual(tree_res.returncode, 0)
        self.assertIn("└─", tree_res.stdout)

        show_compact = self._run_cli("show", "aaaa11")
        self.assertEqual(show_compact.returncode, 0)
        self.assertIn("[code block: 10 lines — use --raw]", show_compact.stdout)

        show_raw = self._run_cli("show", "aaaa11", "--raw")
        self.assertEqual(show_raw.returncode, 0)
        self.assertIn("line_9 = 9", show_raw.stdout)

        pend_res = self._run_cli("pending")
        self.assertEqual(pend_res.returncode, 0, msg=pend_res.stderr)
        self.assertIn("esc-0001", pend_res.stdout)
        self.assertIn("pendingReq=1", pend_res.stdout)

        # Resolve escalation via reply -> writes decisions.md and calls `t3 thread send`
        reply_res = self._run_cli("reply", "esc-0001", "A", "--note", "Keep legacy header 30d")
        self.assertEqual(reply_res.returncode, 0, msg=reply_res.stderr)
        self.assertIn("Resolved esc-0001", reply_res.stdout)
        self.assertIn("Resumed thread aaaa1111", reply_res.stdout)

        dec_md = (self.proj_dir / ".orchestrator" / "decisions.md").read_text(encoding="utf-8")
        self.assertIn("Keep legacy header 30d", dec_md)

        decs_cli = self._run_cli("decisions")
        self.assertEqual(decs_cli.returncode, 0)
        self.assertIn("dec-0001", decs_cli.stdout)

        # Launch a new orchestrator thread
        run_res = self._run_cli("run", "Build metrics exporter", "--project", "demo")
        self.assertEqual(run_res.returncode, 0, msg=run_res.stderr)
        self.assertIn("cccc3333", run_res.stdout)

        calls = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines()]
        send_calls = [c for c in calls if c["args"][:2] == ["thread", "send"]]
        self.assertEqual(len(send_calls), 1)
        self.assertIn("esc-0001", send_calls[0]["stdin"])

        start_calls = [c for c in calls if c["args"][:2] == ["thread", "start"]]
        self.assertEqual(len(start_calls), 1)
        self.assertIn("You are the **Orchestrator**", start_calls[0]["stdin"])

        watch_res = self._run_cli("watch", "aaaa11", "--interval", "0.2", "--max-ticks", "2")
        self.assertEqual(watch_res.returncode, 0, msg=watch_res.stderr)
        self.assertIn("[watch] aaaa1111", watch_res.stdout)

        doc_res = self._run_cli("doctor")
        self.assertEqual(doc_res.returncode, 0, msg=doc_res.stderr)
        self.assertIn("[PASS] t3_binary", doc_res.stdout)
        self.assertIn("[PASS] t3_thread_show_schema", doc_res.stdout)

        # CLI Task queue + CLI Dual-Channel Gate workflow
        t_add = self._run_cli("task", "add", "Add billing webhook", "--project", "demo", "--priority", "P0")
        self.assertEqual(t_add.returncode, 0, msg=t_add.stderr)
        self.assertIn("task-0002", t_add.stdout)  # task-0001 was created by `t3ctl run` above

        t_disp = self._run_cli("task", "dispatch", "task-0002")
        self.assertEqual(t_disp.returncode, 0, msg=t_disp.stderr)
        self.assertIn("task-0002 -> thread cccc3333", t_disp.stdout)

        g_pol = self._run_cli("gate", "policy", "--project", "demo", "--json")
        self.assertEqual(g_pol.returncode, 0, msg=g_pol.stderr)
        self.assertIn("Tier 0", g_pol.stdout)

        g_dec = self._run_cli(
            "gate",
            "decision",
            "--project",
            "demo",
            "--topic",
            "Webhook retry",
            "--choice",
            "Exponential backoff",
            "--rationale",
            "Matches policy",
        )
        self.assertEqual(g_dec.returncode, 0, msg=g_dec.stderr)
        self.assertIn("Recorded dec-", g_dec.stdout)

        g_esc = self._run_cli(
            "gate",
            "escalate",
            "--project",
            "demo",
            "--task",
            "task-0002",
            "--title",
            "Enable billing webhook in prod?",
            "--summary",
            "Sends live customer events.",
            "--option",
            "A:Enable shadow mode:Log only first",
            "--option",
            "B:Enable live:Immediate dispatch",
            "--recommended",
            "A",
            "--risk",
            "critical",
        )
        self.assertEqual(g_esc.returncode, 0, msg=g_esc.stderr)
        self.assertIn("esc-0002", g_esc.stdout)
        # Auto-bound thread_id from task-0002!
        self.assertIn("thread=cccc3333", g_esc.stdout)

        g_chk = self._run_cli("gate", "check", "esc-0002", "--json")
        self.assertEqual(g_chk.returncode, 0, msg=g_chk.stderr)
        chk_data = json.loads(g_chk.stdout)
        self.assertEqual(chk_data["escalation"]["thread_id"][:8], "cccc3333")

        t_done = self._run_cli("task", "done", "task-0002")
        self.assertEqual(t_done.returncode, 0, msg=t_done.stderr)
        self.assertIn("done", t_done.stdout)

        # Model tiering CLI commands + enforcement on `t3ctl run` vs `--plain`
        m_orch = self._run_cli(
            "model",
            "set-orchestrator",
            "--provider",
            "antigravity",
            "--model",
            "gemini-pro-orchestrator-neon",
            "--option",
            "thought_level=high",
        )
        self.assertEqual(m_orch.returncode, 0, msg=m_orch.stderr)

        m_wrk = self._run_cli(
            "model",
            "set-worker",
            "--mode",
            "explicit",
            "--provider",
            "antigravity",
            "--model",
            "claude-sonnet-5-5",
        )
        self.assertEqual(m_wrk.returncode, 0, msg=m_wrk.stderr)

        m_show = self._run_cli("model", "show", "--json")
        self.assertEqual(m_show.returncode, 0, msg=m_show.stderr)
        m_data = json.loads(m_show.stdout)
        self.assertEqual(m_data["effective"]["orchestrator_model"]["model"], "gemini-pro-orchestrator-neon")
        self.assertEqual(m_data["effective"]["delegate_target_preview"]["model"], "claude-sonnet-5-5")
        self.assertEqual(m_data["effective"]["delegate_target_preview"]["options"], {})

        run_tiered = self._run_cli("run", "Tiered orchestrator goal", "--project", "demo")
        self.assertEqual(run_tiered.returncode, 0, msg=run_tiered.stderr)

        run_plain = self._run_cli("run", "Plain goal", "--project", "demo", "--plain", "--no-task")
        self.assertEqual(run_plain.returncode, 0, msg=run_plain.stderr)

        all_calls = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines()]
        tiered_call = [
            c for c in all_calls
            if c["args"][:2] == ["thread", "start"] and "Tiered orchestrator goal" in c["stdin"]
        ][-1]
        self.assertIn("--provider", tiered_call["args"])
        self.assertIn("gemini-pro-orchestrator-neon", tiered_call["args"])
        self.assertIn("thought_level=high", tiered_call["args"])
        self.assertIn('"model": "claude-sonnet-5-5"', tiered_call["stdin"])
        self.assertIn('"options": {}', tiered_call["stdin"])

        plain_call = [
            c for c in all_calls
            if c["args"][:2] == ["thread", "start"] and c["stdin"] == "Plain goal"
        ][-1]
        self.assertNotIn("--provider", plain_call["args"])
        self.assertNotIn("gemini-pro-orchestrator-neon", plain_call["args"])

        # Project-level override
        m_proj = self._run_cli(
            "model",
            "set-orchestrator",
            "--project",
            "demo",
            "--provider",
            "antigravity",
            "--model",
            "claude-opus-5-5",
        )
        self.assertEqual(m_proj.returncode, 0, msg=m_proj.stderr)
        m_show_proj = self._run_cli("model", "show", "--project", "demo", "--json")
        self.assertEqual(json.loads(m_show_proj.stdout)["effective"]["orchestrator_model"]["model"], "claude-opus-5-5")

        # Trust mode & Goal Contracts & Interaction Audit CLI
        tr_show = self._run_cli("trust", "show")
        self.assertEqual(tr_show.returncode, 0, msg=tr_show.stderr)
        self.assertIn("strict", tr_show.stdout)

        tr_set_bal = self._run_cli("trust", "set", "balanced")
        self.assertEqual(tr_set_bal.returncode, 0, msg=tr_set_bal.stderr)
        tr_show_json = self._run_cli("trust", "show", "--json")
        self.assertEqual(json.loads(tr_show_json.stdout)["trust_mode"], "balanced")

        tr_set_strict = self._run_cli("trust", "set", "strict")
        self.assertEqual(tr_set_strict.returncode, 0, msg=tr_set_strict.stderr)

        c_add = self._run_cli(
            "task",
            "add",
            "Audit-tracked billing fix",
            "--project",
            "demo",
            "--trust",
            "strict",
            "--req",
            "Preserve webhook signature",
            "--redline",
            "Never delete billing tests",
            "--case",
            "Invalid HMAC returns 401",
            "--json",
        )
        self.assertEqual(c_add.returncode, 0, msg=c_add.stderr)
        c_task = json.loads(c_add.stdout)["task"]
        self.assertEqual(c_task["requirements"][0]["id"], "R1")
        self.assertEqual(c_task["redlines"][0]["id"], "X1")
        self.assertEqual(c_task["acceptance_cases"][0]["id"], "C1")

        c_disp = self._run_cli("task", "dispatch", c_task["id"])
        self.assertEqual(c_disp.returncode, 0, msg=c_disp.stderr)

        g_log_del = self._run_cli(
            "gate",
            "log",
            "--project",
            "demo",
            "--task",
            c_task["id"],
            "--kind",
            "delegate",
            "--worker",
            "worker-billing",
            "--model",
            "antigravity/claude-sonnet-5-5",
            "--clause",
            "R1",
            "--clause",
            "C1",
            "--summary",
            "Delegated HMAC validation to worker-billing",
            "--file",
            "billing/webhook.py",
        )
        self.assertEqual(g_log_del.returncode, 0, msg=g_log_del.stderr)
        self.assertIn("DELEGATE", g_log_del.stdout)

        g_log_rev = self._run_cli(
            "gate",
            "log",
            "--project",
            "demo",
            "--task",
            c_task["id"],
            "--kind",
            "review",
            "--status",
            "pass",
            "--worker",
            "reviewer",
            "--role",
            "review",
            "--clause",
            "R1",
            "--clause",
            "X1",
            "--clause",
            "C1",
            "--summary",
            "Independent reviewer verified diff & tests",
            "--verification",
            "unittest passed",
        )
        self.assertEqual(g_log_rev.returncode, 0, msg=g_log_rev.stderr)

        audit_txt = self._run_cli("audit", c_task["id"])
        self.assertEqual(audit_txt.returncode, 0, msg=audit_txt.stderr)
        self.assertIn("Goal Clauses", audit_txt.stdout)
        self.assertIn("[R1]", audit_txt.stdout)
        self.assertIn("worker-billing", audit_txt.stdout)

        audit_json = self._run_cli("audit", c_task["id"], "--json")
        self.assertEqual(audit_json.returncode, 0, msg=audit_json.stderr)
        a_data = json.loads(audit_json.stdout)
        self.assertEqual(a_data["effectiveTrustMode"], "strict")
        self.assertEqual({c["id"]: c["status"] for c in a_data["clauses"]}, {
            "R1": "verified",
            "X1": "verified",
            "C1": "verified",
        })
        self.assertGreaterEqual(len(a_data["interactions"]), 2)


if __name__ == "__main__":
    unittest.main()
