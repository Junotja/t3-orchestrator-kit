"""End-to-end stdio JSON-RPC tests for `bin/t3-gate-mcp`."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN_MCP = ROOT / "bin" / "t3-gate-mcp"


class TestGateMCP(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.home_dir = self.tmp_path / "orch-home"
        self.proj_dir = self.tmp_path / "sample-proj"
        (self.proj_dir / ".orchestrator").mkdir(parents=True, exist_ok=True)
        (self.proj_dir / ".orchestrator" / "POLICY.md").write_text(
            "# Custom Policy\nNever touch prod DB without Tier-2 approval.\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_mcp_stdio_protocol_and_all_six_tools(self) -> None:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "orch_get_policy", "arguments": {"project": str(self.proj_dir)}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "orch_record_decision",
                    "arguments": {
                        "project": str(self.proj_dir),
                        "topic": "HTTP library",
                        "choice": "Use stdlib urllib",
                        "rationale": "Zero external dependency requirement",
                        "thread_id": "aaaa1111",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "orch_escalate_to_human",
                    "arguments": {
                        "project": str(self.proj_dir),
                        "title": "Drop legacy user_tokens table?",
                        "summary": "Table appears unused in code but may hold audit rows.",
                        "options": [
                            {"key": "A", "label": "Archive & keep table"},
                            {"key": "B", "label": "Drop table immediately"},
                        ],
                        "recommended": "A",
                        "risk_level": "critical",
                        "thread_id": "aaaa1111",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "orch_check_escalation", "arguments": {"escalation_id": "esc-0001"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "orch_list_escalations", "arguments": {"project": str(self.proj_dir), "status": "pending"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "orch_ledger_ready", "arguments": {"project": str(self.proj_dir)}},
            },
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "orch_log_interaction",
                    "arguments": {
                        "project": str(self.proj_dir),
                        "parent_thread_id": "aaaa1111",
                        "child_thread_id": "bbbb2222",
                        "worker_name": "worker-api",
                        "worker_role": "implementation",
                        "worker_model": "antigravity/claude-sonnet-5-5",
                        "kind": "delegate",
                        "status": "in_progress",
                        "clause_ids": ["R1"],
                        "summary": "Delegated JWT endpoint refactor",
                        "files": ["api/auth.py"],
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "orch_list_interactions",
                    "arguments": {"project": str(self.proj_dir), "parent_thread_id": "aaaa1111"},
                },
            },
        ]

        stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
        env = dict(os.environ)
        env["T3_ORCH_HOME"] = str(self.home_dir)
        env["BD_BIN"] = "/nonexistent/bd"

        proc = subprocess.run(
            [str(BIN_MCP)],
            input=stdin_payload,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        # 10 requests with id (notification produces 0 replies)
        self.assertEqual(len(lines), 10, msg=f"Unexpected stdout lines: {proc.stdout}")

        responses = {obj["id"]: obj for obj in (json.loads(ln) for ln in lines)}
        self.assertEqual(responses[1]["result"]["protocolVersion"], "2024-11-05")

        tool_names = [t["name"] for t in responses[2]["result"]["tools"]]
        self.assertEqual(
            tool_names,
            [
                "orch_get_policy",
                "orch_record_decision",
                "orch_escalate_to_human",
                "orch_check_escalation",
                "orch_list_escalations",
                "orch_ledger_ready",
                "orch_log_interaction",
                "orch_list_interactions",
            ],
        )

        policy_out = json.loads(responses[3]["result"]["content"][0]["text"])
        self.assertIn("Never touch prod DB", policy_out["policy_markdown"])
        self.assertIn("model_tiering", policy_out)
        self.assertIn("worker_model_guidance", policy_out)
        self.assertEqual(policy_out["trust_mode"], "strict")
        self.assertIn("trust_audit_guidance", policy_out)

        dec_out = json.loads(responses[4]["result"]["content"][0]["text"])
        self.assertTrue(dec_out["ok"])
        self.assertEqual(dec_out["decision"]["id"], "dec-0001")

        esc_out = json.loads(responses[5]["result"]["content"][0]["text"])
        self.assertTrue(esc_out["created"])
        self.assertEqual(esc_out["escalation"]["id"], "esc-0001")
        self.assertEqual(esc_out["cli_reply_hint"], "t3ctl reply esc-0001 A")

        chk_out = json.loads(responses[6]["result"]["content"][0]["text"])
        self.assertEqual(chk_out["escalation"]["status"], "pending")

        lst_out = json.loads(responses[7]["result"]["content"][0]["text"])
        self.assertEqual(lst_out["count"], 1)

        ledger_out = json.loads(responses[8]["result"]["content"][0]["text"])
        self.assertFalse(ledger_out["available"])
        self.assertEqual(ledger_out["items"], [])

        log_int_out = json.loads(responses[9]["result"]["content"][0]["text"])
        self.assertTrue(log_int_out["ok"])
        self.assertEqual(log_int_out["interaction"]["id"], "int-0001")
        self.assertEqual(log_int_out["interaction"]["clause_ids"], ["R1"])

        list_int_out = json.loads(responses[10]["result"]["content"][0]["text"])
        self.assertTrue(list_int_out["ok"])
        self.assertEqual(list_int_out["count"], 1)
        self.assertEqual(list_int_out["interactions"][0]["worker_name"], "worker-api")


if __name__ == "__main__":
    unittest.main()
