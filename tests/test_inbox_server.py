"""HTTP integration tests for the same-origin `/inbox` server."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from t3_orch.config import Config
from t3_orch.inbox_server import InboxServer
from t3_orch.store import OrchestratorStore


class _FakeAdapter:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.started: list[tuple[str, str, str | None]] = []

    def status(self) -> dict:
        return {"service": {"installed": True}, "connect": {"enabled": False}, "lan": {"enabled": False}}

    def list_all_threads(self, projects: list[dict]) -> tuple[list[dict], list[dict]]:
        return (
            [
                {
                    "threadId": "aaaa1111-0000-0000-0000-000000000001",
                    "projectId": "p1",
                    "title": "Orchestrator Root",
                    "link": "https://app.t3.codes/threads/env/aaaa1111",
                    "status": "running",
                    "model": "gemini-pro-orchestrator-neon",
                    "parentThreadId": None,
                    "updatedAt": "2026-12-02T08:00:00Z",
                    "_projectName": "demo",
                    "_projectPath": projects[0]["path"] if projects else "",
                }
            ],
            [],
        )

    def build_thread_tree(self, threads: list[dict]) -> list[dict]:
        return [{"thread": t, "children": []} for t in threads]

    def find_native_pending_threads(self, threads: list[dict]) -> list[dict]:
        return []

    def show_thread(self, thread_id: str, messages: int = 10) -> dict:
        return {
            "thread": {
                "threadId": thread_id,
                "title": "Orchestrator Root",
                "status": "running",
                "branch": "main",
                "pendingRequestCount": 0,
                "link": f"https://app.t3.codes/threads/env/{thread_id[:8]}",
            },
            "messages": [{"role": "assistant", "text": "Working on tasks"}],
        }

    def send_message(self, thread_id: str, message: str, wait: bool = False) -> dict:
        self.sent.append((thread_id, message))
        return {"ok": True}

    def start_thread(self, project: str, message: str, title: str | None = None, **kwargs) -> dict:
        self.started.append((project, message, title, kwargs))
        return {"threadId": "dddd4444-0000-0000-0000-000000000004"}


class TestInboxServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.proj_dir = self.tmp_path / "demo"
        self.proj_dir.mkdir(parents=True, exist_ok=True)
        self.cfg = Config(
            t3_web_base_url="https://t3.example.com",
            projects=[{"name": "demo", "path": str(self.proj_dir)}],
        )
        self.store = OrchestratorStore(db_path=self.tmp_path / "orchestrator.db", config=self.cfg)
        self.adapter = _FakeAdapter()
        self.server = InboxServer(
            ("127.0.0.1", 0),
            config=self.cfg,
            store=self.store,
            adapter=self.adapter,  # type: ignore[arg-type]
            token="secret-token-123",
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def _req(self, path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> tuple[int, dict, str]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req_headers = dict(headers or {})
        if data is not None:
            req_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8")
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read().decode("utf-8")

    def test_html_routes_auth_and_escalation_flow(self) -> None:
        # Both / and /inbox serve HTML shell
        st1, _, html1 = self._req("/")
        st2, _, html2 = self._req("/inbox")
        self.assertEqual(st1, 200)
        self.assertEqual(st2, 200)
        self.assertIn("T3 Orchestrator", html1)
        self.assertIn("T3 Orchestrator", html2)

        # Health endpoint open without auth
        st_h, _, raw_h = self._req("/inbox/api/health")
        self.assertEqual(st_h, 200)
        self.assertTrue(json.loads(raw_h)["authRequired"])

        # Protected endpoint rejects missing token
        st_unauth, _, _ = self._req("/inbox/api/overview")
        self.assertEqual(st_unauth, 401)

        # Auth login returns Set-Cookie
        st_auth, hdrs, _ = self._req("/inbox/api/auth", method="POST", body={"token": "secret-token-123"})
        self.assertEqual(st_auth, 200)
        cookie_val = hdrs.get("Set-Cookie", "").split(";")[0]
        self.assertIn("t3_orch_token=secret-token-123", cookie_val)

        # Create escalation and fetch via Bearer token & subpath /inbox/api/overview
        self.store.create_escalation(
            project_path=str(self.proj_dir),
            title="Need DB index confirmation",
            summary="Adding unique index on users.email",
            options=[{"key": "A", "label": "Pre-dedupe first"}, {"key": "B", "label": "Abort"}],
            recommended="A",
            risk_level="high",
            thread_id="aaaa1111-0000-0000-0000-000000000001",
        )

        st_ov, _, raw_ov = self._req(
            "/inbox/api/overview",
            headers={"Authorization": "Bearer secret-token-123"},
        )
        self.assertEqual(st_ov, 200)
        ov = json.loads(raw_ov)
        self.assertEqual(len(ov["escalations"]), 1)
        self.assertEqual(ov["threads"][0]["localPath"], "/env/aaaa1111")
        self.assertEqual(ov["threads"][0]["webLink"], "https://t3.example.com/env/aaaa1111")
        self.assertEqual(ov["threads"][0]["desktopLink"], "t3code://threads/env/aaaa1111")
        self.assertEqual(ov["t3WebPort"], 3773)
        self.assertEqual(ov["inboxPort"], self.port)

        # Settings update (including model tiering) & validation
        st_bad_set, _, _ = self._req(
            "/inbox/api/settings",
            method="POST",
            body={"orchestratorModel": {"provider": "antigravity", "model": "", "options": []}},
            headers={"Authorization": "Bearer secret-token-123"},
        )
        self.assertEqual(st_bad_set, 400)

        st_set, _, raw_set = self._req(
            "/inbox/api/settings",
            method="POST",
            body={
                "t3WebBaseUrl": "http://127.0.0.1:3773",
                "t3WebPort": 3773,
                "orchestratorModel": {
                    "provider": "antigravity",
                    "model": "gemini-pro-orchestrator-neon",
                    "options": ["thought_level=high"],
                },
                "workerModel": {
                    "mode": "explicit",
                    "provider": "antigravity",
                    "model": "claude-sonnet-5-5",
                    "options": [],
                },
            },
            headers={"Authorization": "Bearer secret-token-123"},
        )
        self.assertEqual(st_set, 200)
        set_data = json.loads(raw_set)
        self.assertEqual(set_data["t3WebBaseUrl"], "http://127.0.0.1:3773")
        self.assertEqual(set_data["orchestratorModel"]["model"], "gemini-pro-orchestrator-neon")
        self.assertEqual(set_data["workerModel"]["model"], "claude-sonnet-5-5")

        extra_proj = self.tmp_path / "extra_proj"
        extra_proj.mkdir(parents=True, exist_ok=True)
        st_proj, _, raw_proj = self._req(
            "/inbox/api/projects",
            method="POST",
            body={"path": str(extra_proj), "name": "extra", "initTemplates": True},
            headers={"Authorization": "Bearer secret-token-123"},
        )
        self.assertEqual(st_proj, 200)
        self.assertTrue((extra_proj / ".orchestrator" / "POLICY.md").is_file())
        self.assertEqual(len(json.loads(raw_proj)["projects"]), 2)

        # Task queue create -> dispatch -> status -> delete (verifies orchestrator_model forwarded!)
        st_task, _, raw_task = self._req(
            "/inbox/api/tasks",
            method="POST",
            body={"project": "demo", "goal": "Implement queue worker", "priority": "P0", "dispatchNow": False},
            headers={"Authorization": "Bearer secret-token-123"},
        )
        self.assertEqual(st_task, 200)
        task_id = json.loads(raw_task)["task"]["id"]
        self.assertEqual(task_id, "task-0001")

        st_disp, _, raw_disp = self._req(
            f"/inbox/api/tasks/{task_id}/dispatch",
            method="POST",
            body={"orchestrator": True},
            headers={"Authorization": "Bearer secret-token-123"},
        )
        self.assertEqual(st_disp, 200)
        self.assertEqual(json.loads(raw_disp)["task"]["status"], "running")
        self.assertEqual(self.adapter.started[-1][3]["provider"], "antigravity")
        self.assertEqual(self.adapter.started[-1][3]["model"], "gemini-pro-orchestrator-neon")
        self.assertEqual(self.adapter.started[-1][3]["options"], ["thought_level=high"])
        self.assertIn('"model": "claude-sonnet-5-5"', self.adapter.started[-1][1])

        st_done, _, raw_done = self._req(
            f"/inbox/api/tasks/{task_id}/status",
            method="POST",
            body={"status": "done"},
            headers={"Authorization": "Bearer secret-token-123"},
        )
        self.assertEqual(st_done, 200)
        self.assertEqual(json.loads(raw_done)["task"]["status"], "done")

        # Resolve escalation via cookie auth
        st_res, _, raw_res = self._req(
            "/inbox/api/escalations/esc-0001/resolve",
            method="POST",
            body={"choice": "A", "note": "Dedupe safely", "sendToThread": True},
            headers={"Cookie": cookie_val},
        )
        self.assertEqual(st_res, 200)
        res_data = json.loads(raw_res)
        self.assertTrue(res_data["sentToThread"])
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertIn("Dedupe safely", self.adapter.sent[0][1])

        # Direct thread send & start
        st_send, _, _ = self._req(
            "/api/threads/aaaa1111-0000-0000-0000-000000000001/send",
            method="POST",
            body={"message": "Check status"},
            headers={"Authorization": "Bearer secret-token-123"},
        )
        self.assertEqual(st_send, 200)
        self.assertEqual(len(self.adapter.sent), 2)

        st_start, _, raw_start = self._req(
            "/inbox/api/threads/start",
            method="POST",
            body={"project": "demo", "goal": "Add metrics", "orchestrator": True},
            headers={"Authorization": "Bearer secret-token-123"},
        )
        self.assertEqual(st_start, 200)
        self.assertEqual(json.loads(raw_start)["result"]["threadId"][:8], "dddd4444")

        st_rm, _, raw_rm = self._req(
            "/inbox/api/projects/remove",
            method="POST",
            body={"target": "extra"},
            headers={"Authorization": "Bearer secret-token-123"},
        )
        self.assertEqual(st_rm, 200)
        self.assertEqual(len(json.loads(raw_rm)["projects"]), 1)


if __name__ == "__main__":
    unittest.main()
