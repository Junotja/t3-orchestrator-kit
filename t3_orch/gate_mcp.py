"""Zero-dependency stdio JSON-RPC 2.0 MCP server for T3 Orchestrator gate & ledger."""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path
from typing import Any

from . import __version__
from .beads_adapter import BeadsAdapter
from .config import get_templates_dir, load_config, resolve_effective_models, resolve_project
from .store import (
    OrchestratorStore,
    VALID_INTERACTION_KINDS,
    VALID_INTERACTION_STATUSES,
    format_trust_and_audit_guidance,
    format_worker_model_guidance,
)


SERVER_INFO = {"name": "t3-orchestrator-gate", "version": __version__}
DEFAULT_PROTOCOL_VERSION = "2024-11-05"


def _log_err(msg: str) -> None:
    sys.stderr.write(f"[t3-gate-mcp] {msg}\n")
    sys.stderr.flush()


class GateMCPService:
    """Business logic behind the 8 orchestrator gate & audit MCP tools."""

    def __init__(
        self,
        store: OrchestratorStore | None = None,
        beads: BeadsAdapter | None = None,
    ) -> None:
        self.store = store or OrchestratorStore()
        self.beads = beads or BeadsAdapter()

    def _resolve_proj(self, raw_project: str | None) -> str:
        cfg = load_config()
        return resolve_project(cfg, raw_project or None)

    def tool_orch_get_policy(self, args: dict[str, Any]) -> str:
        project_path = self._resolve_proj(args.get("project"))
        limit = max(1, min(100, int(args.get("recent_decisions", 10))))

        proj_dir = Path(project_path)
        tpl_dir = get_templates_dir()

        proj_policy = proj_dir / ".orchestrator" / "POLICY.md"
        if proj_policy.is_file():
            policy_source = str(proj_policy)
            policy_text = proj_policy.read_text(encoding="utf-8")
        else:
            bundled_policy = tpl_dir / "POLICY.md"
            policy_source = f"bundled:{bundled_policy}"
            policy_text = bundled_policy.read_text(encoding="utf-8") if bundled_policy.is_file() else ""

        proj_workflow = proj_dir / ".orchestrator" / "WORKFLOW.md"
        workflow_text = proj_workflow.read_text(encoding="utf-8") if proj_workflow.is_file() else ""

        decisions = self.store.list_decisions(project_path=project_path, limit=limit)
        decisions_md_path = proj_dir / ".orchestrator" / "decisions.md"
        decisions_md_tail = ""
        if decisions_md_path.is_file():
            lines = decisions_md_path.read_text(encoding="utf-8").splitlines()
            decisions_md_tail = "\n".join(lines[-80:])

        cfg = load_config()
        model_tiering = resolve_effective_models(cfg, project_path)
        worker_guidance = format_worker_model_guidance(model_tiering)
        trust_audit_guidance = format_trust_and_audit_guidance(cfg.trust_mode)

        payload = {
            "project_path": project_path,
            "policy_source": policy_source,
            "policy_markdown": policy_text,
            "workflow_markdown": workflow_text,
            "trust_mode": cfg.trust_mode,
            "trust_audit_guidance": trust_audit_guidance,
            "model_tiering": model_tiering,
            "worker_model_guidance": worker_guidance,
            "recent_decisions": decisions,
            "decisions_md_tail": decisions_md_tail,
        }
        return json.dumps(payload, indent=2, ensure_ascii=False)

    def tool_orch_record_decision(self, args: dict[str, Any]) -> str:
        project_path = self._resolve_proj(args.get("project"))
        topic = str(args.get("topic") or "").strip()
        choice = str(args.get("choice") or "").strip()
        rationale = str(args.get("rationale") or "").strip()
        thread_id = str(args.get("thread_id") or "").strip()
        impact = str(args.get("impact") or "").strip()
        beads_id = str(args.get("beads_id") or "").strip()

        decision = self.store.record_decision(
            project_path=project_path,
            topic=topic,
            choice=choice,
            rationale=rationale,
            thread_id=thread_id,
            impact=impact,
            beads_id=beads_id,
            tier="tier1_auto",
        )
        return json.dumps(
            {
                "ok": True,
                "decision": decision,
                "message": f"Recorded Tier-1 decision {decision['id']} for '{decision['topic']}'.",
            },
            indent=2,
            ensure_ascii=False,
        )

    def tool_orch_escalate_to_human(self, args: dict[str, Any]) -> str:
        cfg = load_config()
        project_path = self._resolve_proj(args.get("project"))
        title = str(args.get("title") or "").strip()
        summary = str(args.get("summary") or "").strip()
        options = args.get("options") if isinstance(args.get("options"), list) else []
        recommended = str(args.get("recommended") or "").strip()
        risk_level = str(args.get("risk_level") or "ambiguity").strip()
        thread_id = str(args.get("thread_id") or "").strip()
        task_id = str(args.get("task_id") or "").strip()
        context = str(args.get("context") or "").strip()
        blocking = bool(args.get("blocking", True))
        beads_id = str(args.get("beads_id") or "").strip()

        res = self.store.create_escalation(
            project_path=project_path,
            title=title,
            summary=summary,
            options=options,
            recommended=recommended,
            risk_level=risk_level,
            thread_id=thread_id,
            task_id=task_id,
            context=context,
            blocking=blocking,
            beads_id=beads_id,
        )
        esc = res["escalation"]
        suggested_choice = (
            esc["recommended"]
            or (esc["options"][0]["key"] if esc["options"] else "")
            or "approve"
        )
        base_url = cfg.effective_t3_web_base_url()
        inbox_url = f"{base_url}/inbox#{esc['id']}" if base_url else f"/inbox#{esc['id']}"

        payload = {
            "ok": True,
            "created": res["created"],
            "escalation": esc,
            "cli_reply_hint": f"t3ctl reply {esc['id']} {suggested_choice}",
            "inbox_url": inbox_url,
            "instruction": (
                "If blocking=true, pause work on this dependent branch and wait for the human "
                "resolution (sent back to this thread or polled via orch_check_escalation)."
            ),
        }
        return json.dumps(payload, indent=2, ensure_ascii=False)

    def tool_orch_check_escalation(self, args: dict[str, Any]) -> str:
        esc_id = str(args.get("escalation_id") or "").strip()
        if not esc_id:
            raise ValueError("escalation_id is required")
        esc = self.store.get_escalation(esc_id)
        if esc is None:
            raise ValueError(f"Escalation '{esc_id}' not found")
        return json.dumps({"ok": True, "escalation": esc}, indent=2, ensure_ascii=False)

    def tool_orch_list_escalations(self, args: dict[str, Any]) -> str:
        raw_project = args.get("project")
        project_path = self._resolve_proj(raw_project) if raw_project else None
        status = str(args.get("status") or "pending").strip()
        items = self.store.list_escalations(status=status, project_path=project_path)
        return json.dumps(
            {"ok": True, "count": len(items), "escalations": items},
            indent=2,
            ensure_ascii=False,
        )

    def tool_orch_ledger_ready(self, args: dict[str, Any]) -> str:
        project_path = self._resolve_proj(args.get("project"))
        result = self.beads.ready(project_path)
        result["project_path"] = project_path
        return json.dumps(result, indent=2, ensure_ascii=False)

    def tool_orch_log_interaction(self, args: dict[str, Any]) -> str:
        project_path = self._resolve_proj(args.get("project"))
        item = self.store.log_interaction(
            project_path=project_path,
            kind=str(args.get("kind") or ""),
            summary=str(args.get("summary") or ""),
            task_id=str(args.get("task_id") or ""),
            parent_thread_id=str(args.get("parent_thread_id") or ""),
            child_thread_id=str(args.get("child_thread_id") or ""),
            worker_name=str(args.get("worker_name") or ""),
            worker_role=str(args.get("worker_role") or ""),
            worker_model=str(args.get("worker_model") or ""),
            status=str(args.get("status") or "info"),
            clause_ids=args.get("clause_ids"),
            detail=str(args.get("detail") or ""),
            files=args.get("files"),
            verification=str(args.get("verification") or ""),
        )
        return json.dumps(
            {
                "ok": True,
                "interaction": item,
                "message": f"Recorded interaction {item['id']} ({item['kind']}): {item['summary'][:80]}",
            },
            indent=2,
            ensure_ascii=False,
        )

    def tool_orch_list_interactions(self, args: dict[str, Any]) -> str:
        raw_project = args.get("project")
        project_path = self._resolve_proj(raw_project) if raw_project else None
        limit = max(1, min(200, int(args.get("limit", 50))))
        items = self.store.list_interactions(
            project_path=project_path,
            task_id=str(args.get("task_id") or "") or None,
            parent_thread_id=str(args.get("parent_thread_id") or "") or None,
            kind=str(args.get("kind") or "") or None,
            limit=limit,
            ascending=True,
        )
        return json.dumps(
            {"ok": True, "count": len(items), "interactions": items},
            indent=2,
            ensure_ascii=False,
        )


TOOLS: list[dict[str, Any]] = [
    {
        "name": "orch_get_policy",
        "description": (
            "Read the project's Tier 0/1/2 orchestration policy (POLICY.md), optional WORKFLOW.md, "
            "trust mode audit guidance, and recent human/orchestrator decisions before deciding or escalating."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project path or registered name (optional)"},
                "recent_decisions": {"type": "integer", "description": "Number of recent decisions to return (default 10)"},
            },
        },
    },
    {
        "name": "orch_record_decision",
        "description": (
            "Log a Tier-1 autonomous decision resolved by the Orchestrator (and sync .orchestrator/decisions.md) "
            "so future runs stay consistent without bothering the human."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project path or registered name"},
                "topic": {"type": "string", "description": "Short decision topic"},
                "choice": {"type": "string", "description": "Chosen option or ruling"},
                "rationale": {"type": "string", "description": "Why this satisfies project specs/policy"},
                "thread_id": {"type": "string", "description": "Associated T3 thread UUID (optional)"},
                "impact": {"type": "string", "description": "Affected files or components (optional)"},
                "beads_id": {"type": "string", "description": "Related Beads issue ID (optional)"},
            },
            "required": ["project", "topic", "choice", "rationale"],
        },
    },
    {
        "name": "orch_escalate_to_human",
        "description": (
            "Escalate a Tier-2 high-risk, irreversible, genuinely ambiguous, or circuit-broken decision "
            "to the human with concise options and a recommended choice."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project path or registered name"},
                "title": {"type": "string", "description": "Short 1-line title of the decision needed"},
                "summary": {"type": "string", "description": "1-3 sentence background and trade-off summary"},
                "options": {
                    "type": "array",
                    "description": "2-4 concrete choices: [{key, label, detail}]",
                    "items": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "string"},
                            "label": {"type": "string"},
                            "detail": {"type": "string"},
                        },
                        "required": ["key", "label"],
                    },
                },
                "recommended": {"type": "string", "description": "Recommended option key (e.g. A)"},
                "risk_level": {
                    "type": "string",
                    "enum": ["high", "critical", "ambiguity", "circuit_breaker"],
                    "description": "Escalation category",
                },
                "thread_id": {"type": "string", "description": "Orchestrator or worker T3 thread UUID"},
                "task_id": {"type": "string", "description": "Associated orchestrator task ID (e.g. task-0001, optional)"},
                "context": {"type": "string", "description": "Relevant file paths, command output, or error details"},
                "blocking": {"type": "boolean", "description": "Whether the current thread blocks on this answer"},
                "beads_id": {"type": "string", "description": "Related Beads issue ID (optional)"},
            },
            "required": ["project", "title", "summary", "options", "recommended"],
        },
    },
    {
        "name": "orch_check_escalation",
        "description": "Check the current status and human answer for a specific escalation ID (e.g. esc-0001).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "escalation_id": {"type": "string", "description": "Escalation ID such as esc-0001"},
            },
            "required": ["escalation_id"],
        },
    },
    {
        "name": "orch_list_escalations",
        "description": "List escalation tickets filtered by optional project and status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project path or registered name (optional)"},
                "status": {
                    "type": "string",
                    "enum": ["pending", "resolved", "dismissed", "all"],
                    "description": "Filter status (default pending)",
                },
            },
        },
    },
    {
        "name": "orch_ledger_ready",
        "description": "List unblocked ready tasks from the Beads (`bd ready --json`) persistent ledger.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project path or registered name (optional)"},
            },
        },
    },
    {
        "name": "orch_log_interaction",
        "description": (
            "Record a concise human-readable Orchestrator <-> Worker interaction milestone "
            "(plan, delegate, rework, review, accept, assumption) for `/inbox` Interaction Audit."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project path or registered name (optional)"},
                "task_id": {"type": "string", "description": "Task ID e.g. task-0001 (optional, auto-bound if omitted)"},
                "parent_thread_id": {"type": "string", "description": "Orchestrator thread UUID (optional)"},
                "child_thread_id": {"type": "string", "description": "Worker child thread UUID (optional)"},
                "worker_name": {"type": "string", "description": "Short worker identifier e.g. worker-api, reviewer"},
                "worker_role": {"type": "string", "description": "Worker role e.g. implementation, review, test"},
                "worker_model": {"type": "string", "description": "Provider/model actually used for the worker"},
                "kind": {
                    "type": "string",
                    "enum": list(VALID_INTERACTION_KINDS),
                    "description": "Milestone category",
                },
                "status": {
                    "type": "string",
                    "enum": list(VALID_INTERACTION_STATUSES),
                    "description": "Outcome state (default info)",
                },
                "clause_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Linked goal contract clause IDs e.g. ['R1', 'X1']",
                },
                "summary": {"type": "string", "description": "1-2 sentence human-readable summary of what happened"},
                "detail": {"type": "string", "description": "Optional extra reasoning, rework feedback, or review findings"},
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Modified or inspected file paths (optional)",
                },
                "verification": {"type": "string", "description": "Real command executed and observed outcome (optional)"},
            },
            "required": ["kind", "summary"],
        },
    },
    {
        "name": "orch_list_interactions",
        "description": "List recorded Orchestrator <-> Worker interaction audit milestones chronologically.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project path or registered name (optional)"},
                "task_id": {"type": "string", "description": "Task ID filter e.g. task-0001 (optional)"},
                "parent_thread_id": {"type": "string", "description": "Orchestrator thread UUID filter (optional)"},
                "kind": {
                    "type": "string",
                    "enum": ["all", *VALID_INTERACTION_KINDS],
                    "description": "Filter by interaction kind (optional)",
                },
                "limit": {"type": "integer", "description": "Max entries to return (default 50)"},
            },
        },
    },
]


class MCPServer:
    """Newline-delimited JSON-RPC 2.0 stdio transport."""

    def __init__(self, service: GateMCPService | None = None, stdout: Any = None) -> None:
        self.service = service or GateMCPService()
        self.stdout = stdout or sys.stdout
        self.dispatch = {
            "orch_get_policy": self.service.tool_orch_get_policy,
            "orch_record_decision": self.service.tool_orch_record_decision,
            "orch_escalate_to_human": self.service.tool_orch_escalate_to_human,
            "orch_check_escalation": self.service.tool_orch_check_escalation,
            "orch_list_escalations": self.service.tool_orch_list_escalations,
            "orch_ledger_ready": self.service.tool_orch_ledger_ready,
            "orch_log_interaction": self.service.tool_orch_log_interaction,
            "orch_list_interactions": self.service.tool_orch_list_interactions,
        }

    def _send(self, payload: dict[str, Any]) -> None:
        self.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.stdout.flush()

    def _reply(self, req_id: Any, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _reply_error(self, req_id: Any, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def handle_request(self, req: dict[str, Any]) -> None:
        """Process a single JSON-RPC 2.0 message."""
        method = str(req.get("method") or "")
        req_id = req.get("id")
        if req_id is None:
            return  # Notification: never send a JSON-RPC reply

        try:
            if method == "initialize":
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                proto = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
                self._reply(
                    req_id,
                    {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": SERVER_INFO,
                    },
                )
            elif method == "ping":
                self._reply(req_id, {})
            elif method == "tools/list":
                self._reply(req_id, {"tools": TOOLS})
            elif method == "tools/call":
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                name = str(params.get("name") or "")
                fn = self.dispatch.get(name)
                if not fn:
                    self._reply_error(req_id, -32602, f"Unknown tool: {name}")
                    return
                args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                try:
                    text = fn(args)
                    self._reply(
                        req_id,
                        {"content": [{"type": "text", "text": text}], "isError": False},
                    )
                except Exception as exc:
                    _log_err(f"Tool {name} failed: {exc}")
                    self._reply(
                        req_id,
                        {
                            "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                            "isError": True,
                        },
                    )
            else:
                self._reply_error(req_id, -32601, f"Unsupported method: {method}")
        except Exception:
            _log_err(traceback.format_exc())
            self._reply_error(req_id, -32603, "Internal server error")

    def run(self, stdin: Any = None) -> None:
        """Read newline-delimited JSON-RPC requests until EOF."""
        stream = stdin or sys.stdin
        for line in stream:
            raw = line.strip()
            if not raw:
                continue
            try:
                req = json.loads(raw)
            except json.JSONDecodeError as exc:
                _log_err(f"Ignored invalid JSON line: {exc}")
                continue
            if not isinstance(req, dict):
                continue
            self.handle_request(req)


def main() -> None:
    """Entry point for `t3-gate-mcp`."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass
    MCPServer().run()
