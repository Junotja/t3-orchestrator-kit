"""Tests for T3Adapter anti-corruption layer."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from t3_orch.config import extract_project_name, has_path_separator
from t3_orch.t3_adapter import T3Adapter, T3AdapterError, build_thread_links, parse_t3_thread_link


MOCK_T3_SCRIPT = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

log_file = os.environ.get("MOCK_T3_LOG", "")
args = sys.argv[1:]
base_dir = ""
cleaned = []
i = 0
while i < len(args):
    if args[i] == "--base-dir" and i + 1 < len(args):
        base_dir = args[i + 1]
        i += 2
        continue
    cleaned.append(args[i])
    i += 1

stdin_data = sys.stdin.read() if not sys.stdin.isatty() else ""
if log_file:
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"base_dir": base_dir, "args": cleaned, "stdin": stdin_data}) + "\\n")

if cleaned[:1] == ["status"]:
    print(json.dumps({
        "service": {"supported": True, "installed": True, "installedVersion": "0.1.0", "otherBaseDir": None},
        "connect": {"enabled": False, "revoked": False},
        "lan": {"enabled": True, "inheritedDefault": False, "hostOverride": None},
    }))
    sys.exit(0)

if cleaned[:2] == ["thread", "list"]:
    print(json.dumps([
        {
            "threadId": "1111aaaa-0000-0000-0000-000000000001",
            "projectId": "proj-1",
            "title": "Root Orchestrator",
            "link": "https://app.t3.codes/threads/env/1111aaaa",
            "createdBy": "user",
            "creationSource": "web",
            "status": "running",
            "latestRunId": "run:1",
            "providerInstanceId": "antigravity",
            "model": "gemini-pro-orchestrator-neon",
            "runtimeMode": "full-access",
            "interactionMode": "default",
            "linkedPullRequest": None,
            "pullRequests": [],
            "pullRequestCount": 0,
            "openPullRequestCount": 0,
            "settled": False,
            "settledAt": None,
            "snoozed": False,
            "snoozedUntil": None,
            "pinned": False,
            "blockedOnThreadWait": False,
            "pendingBackgroundTasks": [],
            "parentThreadId": None,
            "relationshipToParent": None,
            "itemCount": 5,
            "createdAt": "2026-12-02T07:00:00Z",
            "updatedAt": "2026-12-02T08:05:00Z",
        },
        {
            "threadId": "2222bbbb-0000-0000-0000-000000000002",
            "projectId": "proj-1",
            "title": "Worker Auth API",
            "link": "https://app.t3.codes/threads/env/2222bbbb",
            "createdBy": "agent",
            "creationSource": "delegate",
            "status": "waiting",
            "latestRunId": "run:2",
            "providerInstanceId": "codex",
            "model": "gpt-5-codex",
            "runtimeMode": "auto",
            "interactionMode": "default",
            "linkedPullRequest": None,
            "pullRequests": [],
            "pullRequestCount": 0,
            "openPullRequestCount": 0,
            "settled": False,
            "settledAt": None,
            "snoozed": False,
            "snoozedUntil": None,
            "pinned": False,
            "blockedOnThreadWait": False,
            "pendingBackgroundTasks": [],
            "parentThreadId": "1111aaaa-0000-0000-0000-000000000001",
            "relationshipToParent": "delegate",
            "itemCount": 3,
            "createdAt": "2026-12-02T07:10:00Z",
            "updatedAt": "2026-12-02T08:04:00Z",
        },
        {
            "threadId": "1111cccc-0000-0000-0000-000000000003",
            "projectId": "proj-1",
            "title": "Completed Worker",
            "link": "https://app.t3.codes/threads/env/1111cccc",
            "createdBy": "agent",
            "creationSource": "delegate",
            "status": "completed",
            "latestRunId": "run:3",
            "providerInstanceId": "codex",
            "model": "gpt-5-codex",
            "runtimeMode": "auto",
            "interactionMode": "default",
            "linkedPullRequest": None,
            "pullRequests": [],
            "pullRequestCount": 0,
            "openPullRequestCount": 0,
            "settled": False,
            "settledAt": None,
            "snoozed": False,
            "snoozedUntil": None,
            "pinned": False,
            "blockedOnThreadWait": False,
            "pendingBackgroundTasks": [],
            "parentThreadId": "missing-parent",
            "relationshipToParent": "delegate",
            "itemCount": 2,
            "createdAt": "2026-12-02T06:00:00Z",
            "updatedAt": "2026-12-02T06:30:00Z",
        },
    ]))
    sys.exit(0)

if cleaned[:2] == ["thread", "show"]:
    tid = [x for x in cleaned[2:] if not x.startswith("--") and not x.isdigit()][0]
    pending = 1 if tid.startswith("2222") else 0
    print(json.dumps({
        "thread": {
            "threadId": tid,
            "projectId": "proj-1",
            "title": "Worker Auth API" if tid.startswith("2222") else "Root Orchestrator",
            "link": f"https://app.t3.codes/threads/env/{tid[:8]}",
            "status": "waiting" if tid.startswith("2222") else "running",
            "activeRunId": "run:2",
            "branch": "feat/auth",
            "worktreePath": "/tmp/wt-auth",
            "runCount": 2,
            "pendingRequestCount": pending,
            "archived": False,
            "parentThreadId": "1111aaaa-0000-0000-0000-000000000001" if tid.startswith("2222") else None,
        },
        "messages": [
            {"role": "user", "runId": "run:1", "text": "Implement auth"},
            {"role": "assistant", "runId": "run:2", "text": "Waiting for confirmation"},
        ],
    }))
    sys.exit(0)

if cleaned[:2] == ["thread", "start"]:
    print(json.dumps({"threadId": "9999ffff-0000-0000-0000-000000000009", "status": "running"}))
    sys.exit(0)

if cleaned[:2] == ["thread", "send"]:
    print(json.dumps({"threadId": cleaned[-2], "accepted": True}))
    sys.exit(0)

sys.stderr.write(f"Unknown command: {cleaned}\\n")
sys.exit(2)
"""


class TestT3Adapter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.mock_t3 = self.tmp_path / "t3"
        self.mock_t3.write_text(MOCK_T3_SCRIPT, encoding="utf-8")
        self.mock_t3.chmod(self.mock_t3.stat().st_mode | stat.S_IXUSR)
        self.log_file = self.tmp_path / "calls.jsonl"
        os.environ["MOCK_T3_LOG"] = str(self.log_file)
        self.adapter = T3Adapter(t3_bin=str(self.mock_t3), base_dir="/tmp/fake-t3-home")

    def tearDown(self) -> None:
        os.environ.pop("MOCK_T3_LOG", None)
        self.tmp.cleanup()

    def test_status_and_base_dir_passing(self) -> None:
        st = self.adapter.status()
        self.assertTrue(st["service"]["installed"])
        self.assertTrue(st["lan"]["enabled"])
        calls = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[0]["base_dir"], "/tmp/fake-t3-home")

    def test_list_show_start_send_and_tree(self) -> None:
        rows = self.adapter.list_threads("/tmp/proj")
        self.assertEqual(len(rows), 3)

        forest = self.adapter.build_thread_tree(rows)
        # 1111aaaa has child 2222bbbb; 1111cccc has missing parent -> treated as root
        self.assertEqual(len(forest), 2)
        self.assertEqual(forest[0]["thread"]["threadId"][:8], "1111aaaa")
        self.assertEqual(len(forest[0]["children"]), 1)
        self.assertEqual(forest[0]["children"][0]["thread"]["threadId"][:8], "2222bbbb")

        native_pend = self.adapter.find_native_pending_threads(rows)
        self.assertEqual(len(native_pend), 1)
        self.assertEqual(native_pend[0]["threadId"][:8], "2222bbbb")

        started = self.adapter.start_thread(
            "/tmp/proj",
            "Goal via stdin",
            title="Test Title",
            worktree="main",
            branch="feat/x",
            provider="codex",
            model="gpt-5-codex",
            options=["effort=high"],
        )
        self.assertEqual(started["threadId"][:8], "9999ffff")

        sent = self.adapter.send_message("1111aaaa-0000-0000-0000-000000000001", "Proceed with A")
        self.assertTrue(sent["accepted"])

        calls = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        start_call = [c for c in calls if c["args"][:2] == ["thread", "start"]][0]
        self.assertEqual(start_call["stdin"], "Goal via stdin")
        self.assertIn("--worktree", start_call["args"])
        self.assertIn("--option", start_call["args"])

    def test_resolve_thread_ref_exact_prefix_ambiguous_missing(self) -> None:
        rows = self.adapter.list_threads("/tmp/proj")
        exact = self.adapter.resolve_thread_ref("2222bbbb-0000-0000-0000-000000000002", rows)
        self.assertEqual(exact["title"], "Worker Auth API")

        uniq = self.adapter.resolve_thread_ref("2222", rows)
        self.assertEqual(uniq["title"], "Worker Auth API")

        with self.assertRaises(T3AdapterError):
            self.adapter.resolve_thread_ref("1111", rows)

        with self.assertRaises(T3AdapterError):
            self.adapter.resolve_thread_ref("deadbeef", rows)

    def test_doctor_passes_with_mock_t3_and_fails_when_missing(self) -> None:
        report = self.adapter.doctor(sample_project="/tmp/proj")
        self.assertTrue(report["ok"])
        names = [c["name"] for c in report["checks"]]
        self.assertIn("t3_binary", names)
        self.assertIn("t3_status_schema", names)
        self.assertIn("t3_thread_list_schema", names)
        self.assertIn("t3_thread_show_schema", names)

        broken = T3Adapter(t3_bin="/nonexistent/t3-missing-bin")
        bad_report = broken.doctor()
        self.assertFalse(bad_report["ok"])

    def test_thread_link_parsing_and_windows_path_helpers(self) -> None:
        cloud_th = {
            "threadId": "1b8dca8d-0cc5-43df-9379-67d2c87a50b9",
            "link": "https://app.t3.codes/threads/2a8f3708-e028-4ca9-aa44-90c8efd6cca5/1b8dca8d-0cc5-43df-9379-67d2c87a50b9",
        }
        env_id, tid = parse_t3_thread_link(cloud_th)
        self.assertEqual(env_id, "2a8f3708-e028-4ca9-aa44-90c8efd6cca5")
        self.assertEqual(tid, "1b8dca8d-0cc5-43df-9379-67d2c87a50b9")

        links_unconfigured = build_thread_links(cloud_th, "")
        self.assertEqual(
            links_unconfigured["localPath"],
            "/2a8f3708-e028-4ca9-aa44-90c8efd6cca5/1b8dca8d-0cc5-43df-9379-67d2c87a50b9",
        )
        self.assertEqual(
            links_unconfigured["desktopLink"],
            "t3code://threads/2a8f3708-e028-4ca9-aa44-90c8efd6cca5/1b8dca8d-0cc5-43df-9379-67d2c87a50b9",
        )
        self.assertEqual(links_unconfigured["webLink"], "")

        links_configured = build_thread_links(cloud_th, "http://127.0.0.1:3773/")
        self.assertEqual(
            links_configured["webLink"],
            "http://127.0.0.1:3773/2a8f3708-e028-4ca9-aa44-90c8efd6cca5/1b8dca8d-0cc5-43df-9379-67d2c87a50b9",
        )

        self.assertTrue(has_path_separator("C:\\code\\demo"))
        self.assertTrue(has_path_separator("/tmp/demo"))
        self.assertFalse(has_path_separator("t3"))
        self.assertEqual(extract_project_name("C:\\code\\demo\\"), "demo")
        self.assertEqual(extract_project_name("/Users/dev/myproj"), "myproj")


if __name__ == "__main__":
    unittest.main()
