"""Mobile narrow-screen SSH CLI (`t3ctl`) for Zero-Fork T3 Code orchestration."""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import shutil
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

from . import __version__
from .beads_adapter import BeadsAdapter
from .config import (
    Config,
    VALID_TRUST_MODES,
    VALID_WORKER_MODES,
    add_project,
    default_orchestrator_model,
    default_worker_model,
    extract_project_name,
    get_config_path,
    init_project_workspace,
    is_path_within,
    load_config,
    load_project_model_overrides,
    normalize_contract_items,
    normalize_orchestrator_model,
    normalize_project_path,
    normalize_trust_mode,
    normalize_worker_model,
    parse_option_strings,
    remove_project,
    resolve_effective_models,
    resolve_project,
    save_config,
    save_project_model_overrides,
    validate_model_spec,
)
from .gate_mcp import GateMCPService
from .store import (
    OrchestratorStore,
    StoreError,
    VALID_INTERACTION_KINDS,
    VALID_INTERACTION_STATUSES,
    VALID_TASK_PRIORITIES,
    VALID_TASK_STATUSES,
    build_clause_tracker,
    build_orchestrator_prompt,
    dispatch_task_to_t3,
    format_escalation_resume_message,
)
from .t3_adapter import T3Adapter, T3AdapterError


STATUS_BADGES = {
    "running": "[RUN]",
    "waiting": "[WAIT]",
    "preparing": "[PREP]",
    "starting": "[PREP]",
    "queued": "[QUE]",
    "completed": "[DONE]",
    "idle": "[IDLE]",
    "failed": "[ERR]",
    "interrupted": "[STOP]",
    "cancelled": "[CANC]",
    "rolled_back": "[RBAK]",
}


def _term_width() -> int:
    cols = shutil.get_terminal_size((50, 24)).columns
    return max(36, min(cols, 120))


def _char_width(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_width(text: str) -> int:
    return sum(_char_width(ch) for ch in text)


def _truncate(text: str, max_cols: int) -> str:
    clean = " ".join(text.split())
    if max_cols <= 0:
        return ""
    if _display_width(clean) <= max_cols:
        return clean
    if max_cols <= 3:
        return "." * max_cols
    budget = max_cols - 1
    out: list[str] = []
    used = 0
    for ch in clean:
        w = _char_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def _format_age(iso_str: str) -> str:
    if not iso_str:
        return "-"
    try:
        parsed = dt.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        delta = max(0, int((dt.datetime.now(dt.timezone.utc) - parsed).total_seconds()))
    except ValueError:
        return "-"
    if delta < 60:
        return f"{delta}s"
    if delta < 3600:
        return f"{delta // 60}m"
    if delta < 86400:
        return f"{delta // 3600}h"
    return f"{delta // 86400}d"


def _compact_fenced_blocks(text: str, max_lines: int = 6) -> str:
    pattern = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)

    def _repl(match: re.Match[str]) -> str:
        body = match.group(1).rstrip("\n")
        line_count = len(body.splitlines()) if body else 0
        if line_count > max_lines:
            return f"[code block: {line_count} lines — use --raw]"
        return match.group(0)

    return pattern.sub(_repl, text)


def _short_model(model: str) -> str:
    if not model:
        return "-"
    if len(model) <= 18:
        return model
    parts = model.split("-")
    if len(parts) >= 3:
        return "-".join(parts[:2])
    return model[:17] + "…"


def _badge(status: str) -> str:
    return STATUS_BADGES.get(status.lower(), f"[{status[:4].upper()}]")


def _select_projects_scope(
    cfg: Config,
    project_arg: str | None,
    all_flag: bool,
) -> list[dict[str, str]]:
    if project_arg:
        resolved = resolve_project(cfg, project_arg)
        name = next((p["name"] for p in cfg.projects if p["path"] == resolved), extract_project_name(resolved))
        return [{"name": name, "path": resolved}]
    if all_flag:
        if cfg.projects:
            return list(cfg.projects)
        cur = resolve_project(cfg, None)
        return [{"name": extract_project_name(cur), "path": cur}]
    cur = normalize_project_path(os.getcwd())
    for p in cfg.projects:
        if is_path_within(cur, p["path"]):
            return [p]
    if cfg.projects:
        return list(cfg.projects)
    return [{"name": extract_project_name(cur), "path": cur}]


def _collect_threads_for_lookup(
    cfg: Config,
    adapter: T3Adapter,
    project_arg: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    projects = _select_projects_scope(cfg, project_arg, all_flag=not bool(project_arg))
    cur = normalize_project_path(os.getcwd())
    if not project_arg and all(p["path"] != cur for p in projects):
        if Path(cur).is_dir():
            projects.append({"name": extract_project_name(cur), "path": cur})
    return adapter.list_all_threads(projects)


def _print_json(obj: Any) -> None:
    import json

    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _make_runtime() -> tuple[Config, T3Adapter, OrchestratorStore, BeadsAdapter]:
    cfg = load_config()
    adapter = T3Adapter(t3_bin=cfg.effective_t3_bin(), base_dir=cfg.effective_t3_base_dir())
    store = OrchestratorStore(config=cfg)
    beads = BeadsAdapter()
    return cfg, adapter, store, beads


def cmd_ls(args: argparse.Namespace) -> int:
    cfg, adapter, store, _ = _make_runtime()
    projects = _select_projects_scope(cfg, args.project, args.all)
    threads, errors = adapter.list_all_threads(projects)
    open_escs = store.list_escalations(status="pending")
    esc_threads = {e["thread_id"] for e in open_escs if e.get("thread_id")}

    if args.waiting:
        threads = [
            t
            for t in threads
            if t.get("status") == "waiting"
            or t.get("threadId") in esc_threads
            or int(t.get("pendingRequestCount") or 0) > 0
            or bool(t.get("blockedOnThreadWait"))
        ]

    if args.json:
        _print_json({"threads": threads, "errors": errors, "openEscalations": len(open_escs)})
        return 0

    width = _term_width()
    if not threads:
        print("No threads found.")
    else:
        for t in threads:
            tid = str(t.get("threadId") or "")
            short_id = tid[:6] if tid else "------"
            badge = _badge(str(t.get("status") or "unknown"))
            needs_attn = (
                tid in esc_threads
                or int(t.get("pendingRequestCount") or 0) > 0
                or str(t.get("status") or "").lower() == "waiting"
            )
            flag = "(!)" if needs_attn else "   "
            age = _format_age(str(t.get("updatedAt") or ""))
            prefix = f"{badge:<6} {flag} {short_id} "
            suffix = f" {age:>3}"
            title_budget = max(10, width - len(prefix) - len(suffix))
            title = _truncate(str(t.get("title") or "(untitled)"), title_budget)
            print(f"{prefix}{title}{suffix}")

    for err in errors:
        print(f"[warn] {err['project']}: {err['error']}", file=sys.stderr)
    return 0


def cmd_tree(args: argparse.Namespace) -> int:
    cfg, adapter, store, _ = _make_runtime()
    projects = _select_projects_scope(cfg, args.project, args.all)
    threads, errors = adapter.list_all_threads(projects)
    forest = adapter.build_thread_tree(threads)
    open_escs = store.list_escalations(status="pending")
    esc_threads = {e["thread_id"] for e in open_escs if e.get("thread_id")}

    if args.json:
        _print_json({"tree": forest, "errors": errors})
        return 0

    width = _term_width()
    if not forest:
        print("No threads found.")
        return 0

    def _render_node(node: dict[str, Any], prefix: str = "", is_last: bool = True, is_root: bool = True) -> None:
        th = node["thread"]
        tid = str(th.get("threadId") or "")
        badge = _badge(str(th.get("status") or ""))
        attn = "!" if (tid in esc_threads or int(th.get("pendingRequestCount") or 0) > 0) else ""
        branch_glyph = "" if is_root else ("└─ " if is_last else "├─ ")
        head = f"{prefix}{branch_glyph}{badge}{attn} {tid[:6]} "
        model_tag = f" ({_short_model(str(th.get('model') or ''))})" if width >= 56 else ""
        budget = max(10, width - _display_width(head) - len(model_tag))
        title = _truncate(str(th.get("title") or "(untitled)"), budget)
        print(f"{head}{title}{model_tag}")

        child_prefix = "" if is_root else (prefix + ("   " if is_last else "│  "))
        children = node.get("children") or []
        for idx, ch in enumerate(children):
            _render_node(ch, prefix=child_prefix, is_last=(idx == len(children) - 1), is_root=False)

    for idx, root in enumerate(forest):
        _render_node(root, is_root=True, is_last=(idx == len(forest) - 1))

    for err in errors:
        print(f"[warn] {err['project']}: {err['error']}", file=sys.stderr)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    cfg, adapter, store, _ = _make_runtime()
    threads, _ = _collect_threads_for_lookup(cfg, adapter)
    target = adapter.resolve_thread_ref(args.id, threads)
    tid = str(target["threadId"])
    detail = adapter.show_thread(tid, messages=args.messages)
    th = detail["thread"]
    msgs = detail["messages"]
    linked_escs = [
        e for e in store.list_escalations(status="pending") if e.get("thread_id") == tid
    ]

    if args.json:
        _print_json({"thread": th, "messages": msgs, "pendingEscalations": linked_escs})
        return 0

    width = _term_width()
    print(_truncate(f"{_badge(str(th.get('status') or ''))} {tid[:8]} {th.get('title')}", width))
    meta_parts = [f"model={th.get('model') or '-'}"]
    if th.get("branch"):
        meta_parts.append(f"branch={th['branch']}")
    if th.get("worktreePath"):
        meta_parts.append(f"wt={Path(str(th['worktreePath'])).name}")
    meta_parts.append(f"pendingReq={th.get('pendingRequestCount', 0)}")
    print(_truncate(" ".join(meta_parts), width))

    if linked_escs:
        print("-" * min(width, 44))
        for esc in linked_escs:
            print(f"[!] {esc['id']} ({esc['risk_level']}): {_truncate(esc['title'], width - 16)}")

    print("-" * min(width, 44))
    for msg in msgs:
        role = str(msg.get("role") or "unknown").upper()
        text = str(msg.get("text") or "").strip()
        if not args.raw:
            text = _compact_fenced_blocks(text, max_lines=6)
        print(f"[{role}]")
        print(text if text else "(empty)")
        print()
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    cfg, adapter, store, _ = _make_runtime()
    threads, _ = _collect_threads_for_lookup(cfg, adapter)
    target = adapter.resolve_thread_ref(args.id, threads)
    tid = str(target["threadId"])

    last_status = None
    last_pending_req = None
    last_msg_count = 0
    last_esc_sig: tuple[tuple[str, str, str], ...] = ()
    ticks = 0

    try:
        while True:
            detail = adapter.show_thread(tid, messages=5)
            th = detail["thread"]
            msgs = detail["messages"]
            status = str(th.get("status") or "")
            pending_req = int(th.get("pendingRequestCount") or 0)
            msg_count = int(th.get("itemCount") or len(msgs))
            escs = [e for e in store.list_escalations(status="all") if e.get("thread_id") == tid]
            esc_sig = tuple((e["id"], e["status"], e["updated_at"]) for e in escs)

            if ticks == 0:
                print(f"[watch] {tid[:8]} {th.get('title')} | status={status} pendingReq={pending_req}")
                if msgs:
                    latest = msgs[-1]
                    snippet = _compact_fenced_blocks(str(latest.get("text") or "").strip(), max_lines=4)
                    print(f"[{str(latest.get('role') or '').upper()}] {snippet[:400]}")
            else:
                if status != last_status or pending_req != last_pending_req:
                    print(f"[delta] status={status} pendingReq={pending_req}")
                if msg_count > last_msg_count and msgs:
                    latest = msgs[-1]
                    snippet = _compact_fenced_blocks(str(latest.get("text") or "").strip(), max_lines=4)
                    print(f"[new {str(latest.get('role') or '').upper()}] {snippet[:400]}")
                if esc_sig != last_esc_sig:
                    for e in escs:
                        if e["status"] == "pending":
                            print(f"[!] Escalation {e['id']} ({e['risk_level']}): {e['title']}")

            last_status = status
            last_pending_req = pending_req
            last_msg_count = msg_count
            last_esc_sig = esc_sig
            ticks += 1
            if args.max_ticks > 0 and ticks >= args.max_ticks:
                break
            time.sleep(max(0.2, float(args.interval)))
    except KeyboardInterrupt:
        print("\n[watch stopped]")
    return 0


def cmd_pending(args: argparse.Namespace) -> int:
    cfg, adapter, store, _ = _make_runtime()
    proj_filter = resolve_project(cfg, args.project) if args.project else None
    escs = store.list_escalations(status="pending", project_path=proj_filter)

    projects = _select_projects_scope(cfg, args.project, all_flag=not bool(args.project))
    threads, errors = adapter.list_all_threads(projects)
    native_pending = adapter.find_native_pending_threads(threads)

    if args.json:
        _print_json(
            {
                "escalations": escs,
                "nativePendingThreads": native_pending,
                "errors": errors,
            }
        )
        return 0

    width = _term_width()
    if not escs and not native_pending:
        print("All clear: no pending escalations or blocked threads.")
        return 0

    if escs:
        print(f"== Tier-2 Escalations ({len(escs)}) ==")
        for esc in escs:
            proj_name = Path(esc["project_path"]).name if esc.get("project_path") else "-"
            print(f"\n[{esc['id']}] ({esc['risk_level']}) {proj_name}")
            print(_truncate(esc["title"], width))
            if esc.get("summary"):
                print(esc["summary"])
            for opt in esc.get("options") or []:
                star = "★ " if esc.get("recommended") == opt["key"] else "  "
                detail = f" - {opt['detail']}" if opt.get("detail") else ""
                print(f"  {star}{opt['key']}) {opt['label']}{detail}")
            rec = esc.get("recommended") or (esc["options"][0]["key"] if esc.get("options") else "approve")
            print(f"  Reply: t3ctl reply {esc['id']} {rec}")

    if native_pending:
        print(f"\n== Native T3 Pending Requests ({len(native_pending)}) ==")
        for th in native_pending:
            tid = str(th.get("threadId") or "")
            print(
                f"  (!) {tid[:8]} pendingReq={th.get('pendingRequestCount')} "
                f"| {_truncate(str(th.get('title') or ''), max(12, width - 30))}"
            )
            if th.get("link"):
                print(f"      Open in Web UI: {th['link']}")

    for err in errors:
        print(f"[warn] {err['project']}: {err['error']}", file=sys.stderr)
    return 0


def cmd_reply(args: argparse.Namespace) -> int:
    cfg, adapter, store, _ = _make_runtime()
    target = args.target.strip()
    message = args.message.strip()

    is_esc_syntax = bool(re.fullmatch(r"(?:esc-)?\d+", target, re.IGNORECASE))
    esc = store.get_escalation(target) if is_esc_syntax else None

    if is_esc_syntax and esc is None:
        raise StoreError(f"Escalation '{target}' not found")

    if esc is not None:
        res = store.resolve_escalation(
            esc["id"],
            choice=message,
            note=args.note or "",
            resolved_by="cli",
        )
        resolved_esc = res["escalation"]
        decision = res["decision"]
        sent = False
        send_result: dict[str, Any] | None = None
        send_error = ""

        if not args.no_send and resolved_esc.get("thread_id"):
            resume_text = format_escalation_resume_message(resolved_esc, message, args.note or "")
            try:
                send_result = adapter.send_message(
                    resolved_esc["thread_id"],
                    resume_text,
                    wait=args.wait,
                )
                sent = True
            except T3AdapterError as exc:
                send_error = str(exc)

        payload = {
            "ok": True,
            "escalation": resolved_esc,
            "decision": decision,
            "sentToThread": sent,
            "sendResult": send_result,
            "sendError": send_error,
        }
        if args.json:
            _print_json(payload)
        else:
            print(f"Resolved {resolved_esc['id']} -> choice='{resolved_esc['human_choice']}' (logged as {decision['id']})")
            if sent:
                print(f"Resumed thread {resolved_esc['thread_id'][:8]}")
            elif send_error:
                print(f"[warn] Failed to send resume message to thread: {send_error}", file=sys.stderr)
        return 0

    threads, _ = _collect_threads_for_lookup(cfg, adapter)
    th = adapter.resolve_thread_ref(target, threads)
    send_res = adapter.send_message(str(th["threadId"]), message, wait=args.wait)
    if args.json:
        _print_json({"ok": True, "threadId": th["threadId"], "sendResult": send_res})
    else:
        print(f"Sent message to thread {str(th['threadId'])[:8]} ({th.get('title')})")
    return 0


def cmd_dismiss(args: argparse.Namespace) -> int:
    _, _, store, _ = _make_runtime()
    esc = store.dismiss_escalation(args.esc_id, reason=args.reason or "", resolved_by="cli")
    if args.json:
        _print_json({"ok": True, "escalation": esc})
    else:
        print(f"Dismissed {esc['id']} ({esc['title']})")
    return 0


def cmd_decisions(args: argparse.Namespace) -> int:
    cfg, _, store, _ = _make_runtime()
    proj_filter = resolve_project(cfg, args.project) if args.project else None
    items = store.list_decisions(project_path=proj_filter, limit=args.limit)
    if args.json:
        _print_json({"decisions": items})
        return 0

    width = _term_width()
    if not items:
        print("No decisions recorded yet.")
        return 0
    for d in items:
        tier_tag = "T2" if d["tier"] == "tier2_human" else "T1"
        age = _format_age(d["created_at"])
        line = f"[{d['id']} {tier_tag}] {d['topic']} -> {d['choice']} ({age})"
        print(_truncate(line, width))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg, adapter, store, _ = _make_runtime()
    project_path = resolve_project(cfg, args.project)
    goal = args.goal.strip()
    if not goal:
        raise ValueError("Goal message cannot be empty")

    title = args.title or _truncate(goal, 60)
    task_opts = parse_option_strings(args.option)
    trust_override = normalize_trust_mode(args.trust or "", allow_empty=True)
    reqs_input = args.req or []
    redlines_input = args.redline or []
    cases_input = args.case or []

    if args.no_task:
        if args.plain:
            validate_model_spec(args.provider or "", args.model or "", task_opts, label="plain_run")
            prompt = goal
            prov = args.provider
            mod = args.model
            opts = task_opts or None
        else:
            eff = resolve_effective_models(
                cfg,
                project_path,
                task_provider=args.provider or "",
                task_model=args.model or "",
                task_options=args.option,
            )
            orch_m = eff["orchestrator_model"]
            prov = orch_m.get("provider") or None
            mod = orch_m.get("model") or None
            opts = orch_m.get("options") or None
            prompt = build_orchestrator_prompt(
                goal,
                project_path,
                store,
                cfg=cfg,
                effective_models=eff,
                trust_mode=trust_override,
                requirements=normalize_contract_items(reqs_input, "R"),
                redlines=normalize_contract_items(redlines_input, "X"),
                acceptance_cases=normalize_contract_items(cases_input, "C"),
            )
        result = adapter.start_thread(
            project_path,
            prompt,
            title=title,
            worktree=args.worktree,
            branch=args.branch,
            provider=prov,
            model=mod,
            options=opts,
            wait=args.wait,
        )
        task_obj = None
    else:
        created_task = store.create_task(
            project_path,
            goal,
            title=title,
            priority=args.priority,
            provider=args.provider or "",
            model=args.model or "",
            options=task_opts,
            trust_mode=trust_override,
            requirements=reqs_input,
            redlines=redlines_input,
            acceptance_cases=cases_input,
            worktree=args.worktree or "",
            branch=args.branch or "",
        )
        dispatched = dispatch_task_to_t3(
            store,
            adapter,
            created_task["id"],
            orchestrator=not args.plain,
            options=task_opts if task_opts else None,
            wait=args.wait,
            cfg=cfg,
        )
        task_obj = dispatched["task"]
        result = dispatched["result"]

    if args.json:
        _print_json({"ok": True, "project": project_path, "task": task_obj, "result": result})
    else:
        tid = str(result.get("threadId") or "")
        task_tag = f"[{task_obj['id']}] " if task_obj else ""
        print(f"Started {task_tag}{'plain ' if args.plain else 'orchestrator '}thread {tid[:8] or result}")
    return 0


def _parse_cli_option(raw: str, idx: int) -> dict[str, str]:
    default_key = chr(ord("A") + idx) if idx < 26 else str(idx + 1)
    text = raw.strip()
    if ":" in text:
        parts = text.split(":", 2)
        head = parts[0].strip()
        if head and len(head) <= 8 and " " not in head:
            return {
                "key": head,
                "label": parts[1].strip() or head,
                "detail": parts[2].strip() if len(parts) == 3 else "",
            }
    return {"key": default_key, "label": text, "detail": ""}


def cmd_gate(args: argparse.Namespace) -> int:
    import json as _json

    cfg, _, store, beads = _make_runtime()
    svc = GateMCPService(store=store, beads=beads)
    action = args.gate_action

    if action == "policy":
        out = svc.tool_orch_get_policy({"project": args.project, "recent_decisions": args.recent})
        if args.json:
            print(out)
        else:
            parsed = _json.loads(out)
            print(f"Policy source: {parsed['policy_source']}")
            print(parsed["policy_markdown"])
            if parsed["recent_decisions"]:
                print("Recent decisions:")
                for d in parsed["recent_decisions"]:
                    print(f"  - [{d['id']}] {d['topic']} -> {d['choice']}")
        return 0

    if action == "decision":
        project_path = resolve_project(cfg, args.project)
        dec = store.record_decision(
            project_path=project_path,
            topic=args.topic,
            choice=args.choice,
            rationale=args.rationale or "",
            thread_id=args.thread or "",
            impact=args.impact or "",
            beads_id=args.beads or "",
            tier="tier1_auto",
        )
        if args.json:
            _print_json({"ok": True, "decision": dec})
        else:
            print(f"Recorded {dec['id']} ({dec['topic']} -> {dec['choice']})")
        return 0

    if action == "escalate":
        project_path = resolve_project(cfg, args.project)
        options = [_parse_cli_option(raw, idx) for idx, raw in enumerate(args.option or [])]
        res = store.create_escalation(
            project_path=project_path,
            title=args.title,
            summary=args.summary,
            options=options,
            recommended=args.recommended,
            risk_level=args.risk,
            thread_id=args.thread or "",
            task_id=args.task or "",
            context=args.context or "",
            blocking=not args.non_blocking,
            beads_id=args.beads or "",
        )
        esc = res["escalation"]
        if args.json:
            _print_json({"ok": True, "created": res["created"], "escalation": esc})
        else:
            verb = "Created" if res["created"] else "Updated"
            print(f"{verb} escalation {esc['id']} (thread={esc['thread_id'][:8] or '-'})")
        return 0

    if action == "check":
        esc = store.get_escalation(args.esc_id)
        if esc is None:
            raise StoreError(f"Escalation '{args.esc_id}' not found")
        if args.json:
            _print_json({"ok": True, "escalation": esc})
        else:
            print(f"[{esc['id']}] status={esc['status']} choice={esc['human_choice'] or '-'} note={esc['human_note'] or '-'}")
        return 0

    if action == "log":
        project_path = resolve_project(cfg, args.project)
        item = store.log_interaction(
            project_path=project_path,
            kind=args.kind,
            summary=args.summary,
            task_id=args.task or "",
            parent_thread_id=args.parent_thread or "",
            child_thread_id=args.child_thread or "",
            worker_name=args.worker or "",
            worker_role=args.role or "",
            worker_model=args.model or "",
            status=args.status,
            clause_ids=args.clause or [],
            detail=args.detail or "",
            files=args.file or [],
            verification=args.verification or "",
        )
        if args.json:
            _print_json({"ok": True, "interaction": item})
        else:
            clauses = ",".join(item.get("clause_ids") or []) or "-"
            worker = item.get("worker_name") or "-"
            print(f"[{item['id']}] {item['kind'].upper()} ({item['status']}) worker={worker} clauses={clauses}: {item['summary']}")
        return 0

    return 1


def cmd_task(args: argparse.Namespace) -> int:
    cfg, adapter, store, _ = _make_runtime()
    action = args.task_action

    if action == "add":
        project_path = resolve_project(cfg, args.project)
        task = store.create_task(
            project_path,
            args.goal,
            title=args.title or "",
            priority=args.priority,
            provider=args.provider or "",
            model=args.model or "",
            options=parse_option_strings(args.option),
            trust_mode=args.trust or "",
            requirements=args.req or [],
            redlines=args.redline or [],
            acceptance_cases=args.case or [],
            worktree=args.worktree or "",
            branch=args.branch or "",
        )
        if args.json:
            _print_json({"ok": True, "task": task})
        else:
            print(f"Added {task['id']} [{task['priority']}] ({extract_project_name(project_path)}): {task['title']}")
        return 0

    if action == "ls":
        proj_filter = resolve_project(cfg, args.project) if args.project else None
        tasks = store.list_tasks(status=args.status, project_path=proj_filter)
        if args.json:
            _print_json({"tasks": tasks})
            return 0
        if not tasks:
            print("No tasks in queue.")
            return 0
        width = _term_width()
        for t in tasks:
            pname = extract_project_name(t["project_path"]) if t.get("project_path") else "-"
            th_tag = f" ({t['thread_id'][:6]})" if t.get("thread_id") else ""
            line = f"[{t['id']} {t['priority']}] {t['status']} {pname}{th_tag}: {t['title']}"
            print(_truncate(line, width))
        return 0

    if action == "dispatch":
        res = dispatch_task_to_t3(
            store,
            adapter,
            args.task_id,
            orchestrator=not args.plain,
            wait=args.wait,
            cfg=cfg,
        )
        task = res["task"]
        if args.json:
            _print_json({"ok": True, **res})
        else:
            print(f"Dispatched {task['id']} -> thread {task['thread_id'][:8] or '-'}")
        return 0

    if action == "done":
        task = store.update_task(args.task_id, status="done")
        if args.json:
            _print_json({"ok": True, "task": task})
        else:
            print(f"Marked {task['id']} as done.")
        return 0

    if action == "cancel":
        task = store.update_task(args.task_id, status="cancelled")
        if args.json:
            _print_json({"ok": True, "task": task})
        else:
            print(f"Cancelled {task['id']}.")
        return 0

    if action == "rm":
        task = store.delete_task(args.task_id)
        if args.json:
            _print_json({"ok": True, "task": task})
        else:
            print(f"Deleted {task['id']}.")
        return 0

    return 1


def _format_model_summary(spec: dict[str, Any]) -> str:
    prov = spec.get("provider") or ""
    mod = spec.get("model") or ""
    opts = spec.get("options") or []
    base = f"{prov}/{mod}" if (prov and mod) else (mod or "(T3 project default)")
    if opts:
        return f"{base} [{', '.join(opts)}]"
    return base


def cmd_model(args: argparse.Namespace) -> int:
    cfg = load_config()
    action = args.model_action
    project_path = resolve_project(cfg, args.project) if args.project else ""

    if action == "show":
        proj_overrides = load_project_model_overrides(project_path) if project_path else {}
        effective = resolve_effective_models(cfg, project_path)
        payload = {
            "global": {
                "orchestrator_model": cfg.orchestrator_model,
                "worker_model": cfg.worker_model,
            },
            "project": project_path,
            "project_overrides": proj_overrides,
            "effective": effective,
        }
        if args.json:
            _print_json(payload)
            return 0
        orch_eff = effective["orchestrator_model"]
        wrk_eff = effective["worker_model"]
        src = effective["sources"]
        print(f"Orchestrator [{src['orchestrator']}]: {_format_model_summary(orch_eff)}")
        print(f"Worker       [{src['worker']}]: mode={wrk_eff['mode']} | {_format_model_summary(wrk_eff)}")
        if effective.get("delegate_target_preview"):
            import json as _json

            print(f"Delegate Target JSON: {_json.dumps(effective['delegate_target_preview'], ensure_ascii=False)}")
        return 0

    if action == "set-orchestrator":
        if args.clear:
            spec = default_orchestrator_model()
        else:
            spec = normalize_orchestrator_model(
                {
                    "provider": args.provider or "",
                    "model": args.model or "",
                    "options": args.option or [],
                }
            )
            if not spec["provider"] and not spec["model"]:
                raise ValueError("Pass --provider and --model (or --clear to reset)")

        if project_path:
            out_path = save_project_model_overrides(
                project_path,
                {"orchestrator_model": None if args.clear else spec},
            )
            scope = f"project:{project_path} ({out_path})"
        else:
            cfg.orchestrator_model = spec
            out_path = save_config(cfg)
            scope = f"global ({out_path})"

        if args.json:
            _print_json({"ok": True, "scope": scope, "orchestrator_model": spec})
        else:
            verb = "Cleared" if args.clear else "Set"
            print(f"{verb} orchestrator model [{scope}]: {_format_model_summary(spec)}")
        return 0

    if action == "set-worker":
        if args.clear:
            spec = default_worker_model()
        else:
            spec = normalize_worker_model(
                {
                    "mode": args.mode,
                    "provider": args.provider or "",
                    "model": args.model or "",
                    "options": args.option or [],
                }
            )

        if project_path:
            out_path = save_project_model_overrides(
                project_path,
                {"worker_model": None if args.clear else spec},
            )
            scope = f"project:{project_path} ({out_path})"
        else:
            cfg.worker_model = spec
            out_path = save_config(cfg)
            scope = f"global ({out_path})"

        if args.json:
            _print_json({"ok": True, "scope": scope, "worker_model": spec})
        else:
            verb = "Cleared" if args.clear else "Set"
            print(f"{verb} worker model [{scope}]: mode={spec['mode']} | {_format_model_summary(spec)}")
        return 0

    return 1


def cmd_trust(args: argparse.Namespace) -> int:
    cfg = load_config()
    action = args.trust_action

    if action == "show":
        if args.json:
            _print_json({"trust_mode": cfg.trust_mode})
        else:
            print(f"Trust mode: {cfg.trust_mode}")
        return 0

    if action == "set":
        cfg.trust_mode = normalize_trust_mode(args.mode)
        out_path = save_config(cfg)
        if args.json:
            _print_json({"ok": True, "trust_mode": cfg.trust_mode, "config_path": str(out_path)})
        else:
            print(f"Set trust mode: {cfg.trust_mode} ({out_path})")
        return 0

    return 1


def cmd_audit(args: argparse.Namespace) -> int:
    cfg, adapter, store, _ = _make_runtime()
    target = args.target.strip()
    task: dict[str, Any] | None = None
    root_tid = ""

    if re.fullmatch(r"task-\d+", target, re.IGNORECASE):
        task = store.get_task(target)
        if task is None:
            raise StoreError(f"Task '{target}' not found")
        root_tid = str(task.get("thread_id") or "").strip()
    else:
        if re.fullmatch(r"\d+", target):
            candidate_task = store.get_task(target)
            if candidate_task is not None:
                task = candidate_task
                root_tid = str(task.get("thread_id") or "").strip()

        if task is None:
            threads, _ = _collect_threads_for_lookup(cfg, adapter)
            matched = adapter.resolve_thread_ref(target, threads)
            root_tid = str(matched.get("threadId") or "").strip()
            for candidate in store.list_tasks(limit=200):
                if str(candidate.get("thread_id") or "").strip() == root_tid:
                    task = candidate
                    break

    task_id = str(task.get("id") or "") if task else ""
    interactions = store.list_interactions(
        task_id=task_id or None,
        parent_thread_id=root_tid or None,
        limit=200,
        ascending=True,
        match_either=bool(task_id and root_tid),
    )
    clauses = build_clause_tracker(task, interactions)

    all_escs = store.list_escalations(status="all", limit=200)
    escalations = [
        e
        for e in all_escs
        if (task_id and e.get("task_id") == task_id) or (root_tid and e.get("thread_id") == root_tid)
    ]

    effective_trust = normalize_trust_mode(
        (task.get("trust_mode") if task else "") or cfg.trust_mode
    )

    thread_conversations: list[dict[str, Any]] = []
    if root_tid:
        child_ids: list[str] = []
        seen_cids: set[str] = {root_tid}
        try:
            all_threads, _ = _collect_threads_for_lookup(cfg, adapter)
            for th in all_threads:
                cid = str(th.get("threadId") or "").strip()
                if str(th.get("parentThreadId") or "").strip() == root_tid and cid and cid not in seen_cids:
                    seen_cids.add(cid)
                    child_ids.append(cid)
        except T3AdapterError:
            pass
        for ev in interactions:
            cid = str(ev.get("child_thread_id") or "").strip()
            if cid and cid not in seen_cids:
                seen_cids.add(cid)
                child_ids.append(cid)

        for role, tid in [("orchestrator", root_tid), *[("worker", c) for c in child_ids[:6]]]:
            try:
                detail = adapter.show_thread(tid, messages=args.messages)
                thread_conversations.append(
                    {
                        "role": role,
                        "thread": detail["thread"],
                        "messages": detail["messages"],
                    }
                )
            except T3AdapterError as exc:
                thread_conversations.append({"role": role, "threadId": tid, "error": str(exc)})

    payload = {
        "ok": True,
        "task": task,
        "rootThreadId": root_tid,
        "effectiveTrustMode": effective_trust,
        "clauses": clauses,
        "interactions": interactions,
        "escalations": escalations,
        "threadConversations": thread_conversations,
    }
    if args.json:
        _print_json(payload)
        return 0

    width = _term_width()
    head = task["id"] if task else (root_tid[:8] or target)
    title = task["title"] if task else (
        thread_conversations[0]["thread"].get("title")
        if thread_conversations and "thread" in thread_conversations[0]
        else "(untitled)"
    )
    print(_truncate(f"== Audit: {head} | trust={effective_trust} | {title} ==", width))

    if clauses:
        print("\n-- Goal Clauses --")
        for cl in clauses:
            workers = ",".join(cl["workers"]) if cl["workers"] else "-"
            print(_truncate(f"  [{cl['id']}] ({cl['status']}) [{workers}] {cl['text']}", width))
            if cl.get("lastVerification"):
                print(_truncate(f"      verify: {cl['lastVerification']}", width))

    print(f"\n-- Interaction Timeline ({len(interactions)}) --")
    if not interactions:
        print("  (no interaction milestones logged yet)")
    else:
        for ev in interactions:
            c_tag = ",".join(ev.get("clause_ids") or []) or "-"
            w_tag = ev.get("worker_name") or "-"
            m_tag = f" ({ev['worker_model']})" if ev.get("worker_model") else ""
            print(
                _truncate(
                    f"  [{ev['id']}] {ev['kind'].upper()} ({ev['status']}) {w_tag}{m_tag} [{c_tag}]: {ev['summary']}",
                    width,
                )
            )
            if ev.get("verification"):
                print(_truncate(f"      verify: {ev['verification']}", width))

    if escalations:
        print(f"\n-- Escalations ({len(escalations)}) --")
        for esc in escalations:
            ans = f" -> {esc['human_choice']}" if esc.get("human_choice") else ""
            print(_truncate(f"  [{esc['id']}] ({esc['status']}) {esc['title']}{ans}", width))

    if thread_conversations:
        print(f"\n-- Thread Conversations ({len(thread_conversations)}) --")
        for tc in thread_conversations:
            if "error" in tc:
                print(f"  [{tc['role']}] {tc.get('threadId', '')[:8]} error: {tc['error']}")
                continue
            th = tc["thread"]
            print(
                _truncate(
                    f"  [{tc['role']}] {str(th.get('threadId') or '')[:8]} ({th.get('status')}) {th.get('title')}",
                    width,
                )
            )
            for m in tc.get("messages") or []:
                txt = _compact_fenced_blocks(" ".join(str(m.get("text") or "").split()), max_lines=3)
                print(_truncate(f"    {str(m.get('role') or '').upper()}: {txt}", width))

    return 0


def cmd_project(args: argparse.Namespace) -> int:
    cfg = load_config()
    action = args.project_action

    if action == "ls":
        if args.json:
            _print_json({"projects": cfg.projects})
            return 0
        if not cfg.projects:
            print("No projects registered. Run `t3ctl project add <path>` or `t3ctl init-project`.")
            return 0
        for p in cfg.projects:
            exists = "ok" if Path(p["path"]).is_dir() else "missing"
            print(f"- {p['name']} ({exists}): {p['path']}")
        return 0

    if action == "add":
        entry, changed = add_project(cfg, args.path, name=args.name)
        if changed:
            save_config(cfg)
        if args.json:
            _print_json({"ok": True, "project": entry, "changed": changed})
        else:
            verb = "Registered" if changed else "Already registered"
            print(f"{verb}: {entry['name']} -> {entry['path']}")
        return 0

    if action == "rm":
        removed = remove_project(cfg, args.target)
        if removed:
            save_config(cfg)
        if args.json:
            _print_json({"ok": removed is not None, "removed": removed})
        else:
            if removed:
                print(f"Removed: {removed['name']} ({removed['path']})")
            else:
                print(f"Project '{args.target}' not found.")
        return 0 if removed else 1

    return 1


def cmd_ledger(args: argparse.Namespace) -> int:
    cfg, _, _, beads = _make_runtime()
    project_path = resolve_project(cfg, args.project)
    action = args.ledger_action or "ready"

    if action == "ready":
        res = beads.ready(project_path)
    elif action == "list":
        res = beads.list_issues(project_path)
    elif action == "init":
        res = beads.init_project(project_path)
    else:
        res = beads.ready(project_path)

    if args.json:
        _print_json({"project": project_path, **res})
        return 0 if not res.get("error") else 1

    if not res.get("available"):
        print(f"Beads (`bd`) is not installed. {res.get('hint')}")
        return 0
    if res.get("error"):
        print(f"Beads: {res['error']} ({res.get('hint')})")
        return 0
    if action == "init":
        print(res.get("output") or "Beads initialized.")
        return 0

    items = res.get("items") or []
    if not items:
        print(f"No {action} items in Beads ledger for {Path(project_path).name}.")
        return 0
    for item in items:
        iid = item.get("id") or "-"
        st = item.get("status") or "-"
        title = item.get("title") or item.get("name") or str(item)
        print(f"- [{iid}] ({st}) {title}")
    return 0


def cmd_init_project(args: argparse.Namespace) -> int:
    cfg = load_config()
    info = init_project_workspace(
        cfg,
        args.path or os.getcwd(),
        name=args.name,
        force=args.force,
        save=True,
    )
    entry = info["project"]
    if args.json:
        _print_json({"ok": True, **info})
    else:
        print(f"Initialized {info['orchestratorDir']} (copied={info['copied'] or 'none'}, skipped={info['skipped'] or 'none'})")
        print(f"Project registered: {entry['name']} -> {entry['path']}")
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    from .inbox_server import serve_inbox

    cfg = load_config()
    host = args.host or cfg.inbox_host
    port = args.port or cfg.inbox_port
    token = args.token if args.token is not None else os.environ.get("T3_ORCH_TOKEN", "")
    t3_url = args.t3_url if args.t3_url is not None else cfg.effective_t3_web_base_url()
    serve_inbox(host=host, port=port, token=token, t3_web_base_url=t3_url)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg, adapter, store, beads = _make_runtime()
    sample_project: str | None = None
    if args.project:
        sample_project = resolve_project(cfg, args.project)
    elif cfg.projects:
        sample_project = cfg.projects[0]["path"]
    else:
        cwd = normalize_project_path(os.getcwd())
        if Path(cwd).is_dir():
            sample_project = cwd

    t3_report = adapter.doctor(sample_project=sample_project)
    store_report = store.health_check()
    beads_avail = beads.is_available()
    beads_init = beads.is_initialized(sample_project) if sample_project else False

    project_checks = [
        {"name": p["name"], "path": p["path"], "exists": Path(p["path"]).is_dir()}
        for p in cfg.projects
    ]

    overall_ok = bool(t3_report["ok"] and store_report["ok"])
    report = {
        "ok": overall_ok,
        "version": __version__,
        "t3": t3_report,
        "store": store_report,
        "beads": {
            "available": beads_avail,
            "initialized_for_sample": beads_init,
            "optional": True,
        },
        "projects": project_checks,
    }

    if args.json:
        _print_json(report)
        return 0 if overall_ok else 1

    print(f"t3-orchestrator-kit doctor (v{__version__})")
    for chk in t3_report["checks"]:
        mark = "PASS" if chk["ok"] else "FAIL"
        print(f"  [{mark}] {chk['name']}: {chk['detail']}")
    print(
        f"  [PASS] store: {store_report['db_path']} "
        f"(escalations={store_report['escalations']}, decisions={store_report['decisions']})"
    )
    beads_state = (
        f"available (initialized={beads_init})"
        if beads_avail
        else "not installed (optional fallback active)"
    )
    print(f"  [INFO] beads: {beads_state}")
    if project_checks:
        for p in project_checks:
            mark = "PASS" if p["exists"] else "WARN"
            print(f"  [{mark}] project {p['name']}: {p['path']}")
    else:
        print("  [INFO] projects: none registered yet (use `t3ctl init-project <path>`)")
    return 0 if overall_ok else 1


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI parser for `t3ctl`."""
    parser = argparse.ArgumentParser(
        prog="t3ctl",
        description="Mobile SSH CLI & Zero-Fork Orchestrator control plane for T3 Code.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ls = sub.add_parser("ls", help="List threads in compact mobile layout")
    p_ls.add_argument("--project", "-p", help="Project name or path")
    p_ls.add_argument("--all", "-a", action="store_true", help="List across all registered projects")
    p_ls.add_argument("--waiting", "-w", action="store_true", help="Only threads waiting or needing attention")
    p_ls.add_argument("--json", action="store_true", help="Output JSON")
    p_ls.set_defaults(func=cmd_ls)

    p_tree = sub.add_parser("tree", help="Show Orchestrator -> Subagent hierarchy")
    p_tree.add_argument("--project", "-p", help="Project name or path")
    p_tree.add_argument("--all", "-a", action="store_true", help="Show all registered projects")
    p_tree.add_argument("--json", action="store_true", help="Output JSON")
    p_tree.set_defaults(func=cmd_tree)

    p_show = sub.add_parser("show", help="Inspect thread details & latest messages")
    p_show.add_argument("id", help="Full thread UUID or unique prefix")
    p_show.add_argument("-n", "--messages", type=int, default=6, help="Number of latest messages")
    p_show.add_argument("--raw", action="store_true", help="Do not compact long code blocks")
    p_show.add_argument("--json", action="store_true", help="Output JSON")
    p_show.set_defaults(func=cmd_show)

    p_watch = sub.add_parser("watch", help="Stream thread status/message/escalation deltas")
    p_watch.add_argument("id", help="Full thread UUID or unique prefix")
    p_watch.add_argument("--interval", type=float, default=3.0, help="Polling interval in seconds")
    p_watch.add_argument("--max-ticks", type=int, default=0, help="Stop after N polls (0 = run until Ctrl+C)")
    p_watch.set_defaults(func=cmd_watch)

    p_pending = sub.add_parser("pending", help="Show Tier-2 escalations and native T3 pending requests")
    p_pending.add_argument("--project", "-p", help="Project name or path")
    p_pending.add_argument("--json", action="store_true", help="Output JSON")
    p_pending.set_defaults(func=cmd_pending)

    p_reply = sub.add_parser("reply", help="Resolve an escalation (and resume thread) or reply to a thread")
    p_reply.add_argument("target", help="Escalation ID (e.g. esc-0001) or thread UUID/prefix")
    p_reply.add_argument("message", help="Chosen option key or reply text")
    p_reply.add_argument("--note", default="", help="Optional explanation note")
    p_reply.add_argument("--no-send", action="store_true", help="Resolve escalation without calling t3 thread send")
    p_reply.add_argument("--wait", action="store_true", help="Wait for thread turn to finish")
    p_reply.add_argument("--json", action="store_true", help="Output JSON")
    p_reply.set_defaults(func=cmd_reply)

    p_dismiss = sub.add_parser("dismiss", help="Dismiss a pending escalation")
    p_dismiss.add_argument("esc_id", help="Escalation ID (e.g. esc-0001)")
    p_dismiss.add_argument("--reason", default="", help="Dismiss reason")
    p_dismiss.add_argument("--json", action="store_true", help="Output JSON")
    p_dismiss.set_defaults(func=cmd_dismiss)

    p_dec = sub.add_parser("decisions", help="Inspect Tier-1 & Tier-2 decision audit log")
    p_dec.add_argument("--project", "-p", help="Project name or path")
    p_dec.add_argument("-n", "--limit", type=int, default=20, help="Max decisions to show")
    p_dec.add_argument("--json", action="store_true", help="Output JSON")
    p_dec.set_defaults(func=cmd_decisions)

    p_run = sub.add_parser("run", help="Launch a new Orchestrator thread (or plain thread with --plain)")
    p_run.add_argument("goal", help="High-level task goal")
    p_run.add_argument("--project", "-p", help="Project name or path")
    p_run.add_argument("--title", help="Custom thread title")
    p_run.add_argument("--worktree", help="Base ref for new git worktree")
    p_run.add_argument("--branch", help="Branch name for new git worktree")
    p_run.add_argument("--provider", help="Provider instance id")
    p_run.add_argument("--model", help="Model slug")
    p_run.add_argument("--option", action="append", help="Model option id=value (repeatable)")
    p_run.add_argument("--priority", choices=list(VALID_TASK_PRIORITIES), default="P1", help="Task priority")
    p_run.add_argument("--trust", choices=list(VALID_TRUST_MODES), help="Override trust mode (strict/balanced/autonomous)")
    p_run.add_argument("--req", action="append", help="Numbered requirement clause (repeatable -> R1, R2...)")
    p_run.add_argument("--redline", action="append", help="Immutable redline clause (repeatable -> X1, X2...)")
    p_run.add_argument("--case", action="append", help="Key acceptance test case (repeatable -> C1, C2...)")
    p_run.add_argument("--no-task", action="store_true", help="Do not create a backlog task record")
    p_run.add_argument("--plain", action="store_true", help="Send raw goal without Orchestrator bootstrap")
    p_run.add_argument("--wait", action="store_true", help="Wait for thread completion")
    p_run.add_argument("--json", action="store_true", help="Output JSON")
    p_run.set_defaults(func=cmd_run)

    p_task = sub.add_parser("task", help="Manage persistent Orchestrator task queue")
    task_sub = p_task.add_subparsers(dest="task_action", required=True)

    p_task_add = task_sub.add_parser("add", help="Add a task to the backlog queue")
    p_task_add.add_argument("goal", help="Task goal")
    p_task_add.add_argument("--project", "-p", help="Project name or path")
    p_task_add.add_argument("--title", help="Short title")
    p_task_add.add_argument("--priority", choices=list(VALID_TASK_PRIORITIES), default="P1")
    p_task_add.add_argument("--provider", help="Provider instance id")
    p_task_add.add_argument("--model", help="Model slug")
    p_task_add.add_argument("--option", action="append", help="Model option id=value (repeatable)")
    p_task_add.add_argument("--trust", choices=list(VALID_TRUST_MODES), help="Override trust mode (strict/balanced/autonomous)")
    p_task_add.add_argument("--req", action="append", help="Numbered requirement clause (repeatable)")
    p_task_add.add_argument("--redline", action="append", help="Immutable redline clause (repeatable)")
    p_task_add.add_argument("--case", action="append", help="Key acceptance case (repeatable)")
    p_task_add.add_argument("--worktree", help="Base ref for git worktree")
    p_task_add.add_argument("--branch", help="Branch name for new worktree")
    p_task_add.add_argument("--json", action="store_true")
    p_task_add.set_defaults(func=cmd_task)

    p_task_ls = task_sub.add_parser("ls", help="List queued/active/completed tasks")
    p_task_ls.add_argument("--project", "-p", help="Project name or path")
    p_task_ls.add_argument("--status", choices=["all", *VALID_TASK_STATUSES], default="all")
    p_task_ls.add_argument("--json", action="store_true")
    p_task_ls.set_defaults(func=cmd_task)

    p_task_disp = task_sub.add_parser("dispatch", help="Start a T3 thread for a queued task")
    p_task_disp.add_argument("task_id", help="Task ID (e.g. task-0001)")
    p_task_disp.add_argument("--plain", action="store_true")
    p_task_disp.add_argument("--wait", action="store_true")
    p_task_disp.add_argument("--json", action="store_true")
    p_task_disp.set_defaults(func=cmd_task)

    for act, help_txt in (("done", "Mark task completed"), ("cancel", "Cancel task"), ("rm", "Delete task")):
        p_t_act = task_sub.add_parser(act, help=help_txt)
        p_t_act.add_argument("task_id", help="Task ID (e.g. task-0001)")
        p_t_act.add_argument("--json", action="store_true")
        p_t_act.set_defaults(func=cmd_task)

    p_gate = sub.add_parser("gate", help="CLI dual-channel for Orchestrator policy, decisions, and escalations")
    gate_sub = p_gate.add_subparsers(dest="gate_action", required=True)

    p_gate_pol = gate_sub.add_parser("policy", help="Read project POLICY.md & recent decisions")
    p_gate_pol.add_argument("--project", "-p", help="Project name or path")
    p_gate_pol.add_argument("--recent", type=int, default=10)
    p_gate_pol.add_argument("--json", action="store_true")
    p_gate_pol.set_defaults(func=cmd_gate)

    p_gate_dec = gate_sub.add_parser("decision", help="Record a Tier-1 autonomous decision")
    p_gate_dec.add_argument("--project", "-p", help="Project name or path")
    p_gate_dec.add_argument("--topic", required=True, help="Decision topic")
    p_gate_dec.add_argument("--choice", required=True, help="Chosen ruling")
    p_gate_dec.add_argument("--rationale", default="", help="Why this matches specs/policy")
    p_gate_dec.add_argument("--thread", default="", help="T3 thread UUID (auto-resolved if omitted)")
    p_gate_dec.add_argument("--impact", default="", help="Affected files/components")
    p_gate_dec.add_argument("--beads", default="", help="Related Beads issue ID")
    p_gate_dec.add_argument("--json", action="store_true")
    p_gate_dec.set_defaults(func=cmd_gate)

    p_gate_esc = gate_sub.add_parser("escalate", help="Escalate a Tier-2 decision to the human")
    p_gate_esc.add_argument("--project", "-p", help="Project name or path")
    p_gate_esc.add_argument("--title", required=True, help="Short 1-line title")
    p_gate_esc.add_argument("--summary", required=True, help="1-3 sentence trade-off summary")
    p_gate_esc.add_argument("--option", action="append", required=True, help="Option formatted as 'A:Label[:Detail]'")
    p_gate_esc.add_argument("--recommended", required=True, help="Recommended option key")
    p_gate_esc.add_argument("--risk", choices=["high", "critical", "ambiguity", "circuit_breaker"], default="ambiguity")
    p_gate_esc.add_argument("--thread", default="", help="T3 thread UUID (auto-resolved if omitted)")
    p_gate_esc.add_argument("--task", default="", help="Task ID (e.g. task-0001)")
    p_gate_esc.add_argument("--context", default="", help="Extra context")
    p_gate_esc.add_argument("--beads", default="", help="Related Beads issue ID")
    p_gate_esc.add_argument("--non-blocking", action="store_true")
    p_gate_esc.add_argument("--json", action="store_true")
    p_gate_esc.set_defaults(func=cmd_gate)

    p_gate_chk = gate_sub.add_parser("check", help="Check escalation resolution state")
    p_gate_chk.add_argument("esc_id", help="Escalation ID (e.g. esc-0001)")
    p_gate_chk.add_argument("--json", action="store_true")
    p_gate_chk.set_defaults(func=cmd_gate)

    p_gate_log = gate_sub.add_parser("log", help="Record an Orchestrator <-> Worker interaction milestone")
    p_gate_log.add_argument("--project", "-p", help="Project name or path")
    p_gate_log.add_argument("--task", default="", help="Task ID (e.g. task-0001)")
    p_gate_log.add_argument("--parent-thread", default="", help="Orchestrator thread UUID")
    p_gate_log.add_argument("--child-thread", default="", help="Worker thread UUID")
    p_gate_log.add_argument("--worker", default="", help="Worker name (e.g. worker-api, reviewer)")
    p_gate_log.add_argument("--role", default="", help="Worker role (e.g. implementation, review)")
    p_gate_log.add_argument("--model", default="", help="Provider/model used for the worker")
    p_gate_log.add_argument("--kind", required=True, choices=list(VALID_INTERACTION_KINDS))
    p_gate_log.add_argument("--status", default="info", choices=list(VALID_INTERACTION_STATUSES))
    p_gate_log.add_argument("--clause", action="append", help="Goal clause ID e.g. R1 (repeatable)")
    p_gate_log.add_argument("--summary", required=True, help="Short human-readable interaction summary")
    p_gate_log.add_argument("--detail", default="", help="Detailed findings or feedback")
    p_gate_log.add_argument("--file", action="append", help="Affected or inspected file path (repeatable)")
    p_gate_log.add_argument("--verification", default="", help="Executed verification command & outcome")
    p_gate_log.add_argument("--json", action="store_true")
    p_gate_log.set_defaults(func=cmd_gate)

    p_trust = sub.add_parser("trust", help="Inspect or set default Trust Mode (strict / balanced / autonomous)")
    trust_sub = p_trust.add_subparsers(dest="trust_action", required=True)
    p_tr_show = trust_sub.add_parser("show", help="Show active default Trust Mode")
    p_tr_show.add_argument("--json", action="store_true")
    p_tr_show.set_defaults(func=cmd_trust)

    p_tr_set = trust_sub.add_parser("set", help="Set global default Trust Mode")
    p_tr_set.add_argument("mode", choices=list(VALID_TRUST_MODES), help="Trust mode")
    p_tr_set.add_argument("--json", action="store_true")
    p_tr_set.set_defaults(func=cmd_trust)

    p_audit = sub.add_parser("audit", help="Inspect human-readable interaction audit, clauses, and threads for a task or thread")
    p_audit.add_argument("target", help="Task ID (task-0001) or thread UUID/prefix")
    p_audit.add_argument("-n", "--messages", type=int, default=6, help="Latest messages per thread")
    p_audit.add_argument("--json", action="store_true")
    p_audit.set_defaults(func=cmd_audit)

    p_proj = sub.add_parser("project", help="Manage registered projects")
    proj_sub = p_proj.add_subparsers(dest="project_action", required=True)
    p_proj_ls = proj_sub.add_parser("ls", help="List registered projects")
    p_proj_ls.add_argument("--json", action="store_true")
    p_proj_ls.set_defaults(func=cmd_project)

    p_proj_add = proj_sub.add_parser("add", help="Register a project path")
    p_proj_add.add_argument("path", help="Path to project directory")
    p_proj_add.add_argument("--name", help="Short alias name")
    p_proj_add.add_argument("--json", action="store_true")
    p_proj_add.set_defaults(func=cmd_project)

    p_proj_rm = proj_sub.add_parser("rm", help="Unregister a project")
    p_proj_rm.add_argument("target", help="Project name or path")
    p_proj_rm.add_argument("--json", action="store_true")
    p_proj_rm.set_defaults(func=cmd_project)

    p_ledger = sub.add_parser("ledger", help="Interact with optional Beads (`bd`) task ledger")
    p_ledger.add_argument("ledger_action", nargs="?", choices=["ready", "list", "init"], default="ready")
    p_ledger.add_argument("--project", "-p", help="Project name or path")
    p_ledger.add_argument("--json", action="store_true")
    p_ledger.set_defaults(func=cmd_ledger)

    p_init = sub.add_parser("init-project", help="Install .orchestrator templates & register project")
    p_init.add_argument("path", nargs="?", help="Project directory (defaults to cwd)")
    p_init.add_argument("--name", help="Short alias name")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing template files")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=cmd_init_project)

    p_inbox = sub.add_parser("inbox", help="Run the lightweight /inbox approval web UI server")
    p_inbox.add_argument("--host", help="Bind address (default 127.0.0.1)")
    p_inbox.add_argument("--port", type=int, help="Listen port (default 3774)")
    p_inbox.add_argument("--token", default=None, help="Optional auth token (or set T3_ORCH_TOKEN)")
    p_inbox.add_argument("--t3-url", default=None, help="Override T3 Code Web base URL (or set T3_WEB_URL)")
    p_inbox.set_defaults(func=cmd_inbox)

    p_doc = sub.add_parser("doctor", help="Run upgrade compatibility and health checks")
    p_doc.add_argument("--project", "-p", help="Sample project for t3 thread schema checks")
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=cmd_doctor)

    p_model = sub.add_parser("model", help="Configure dedicated Orchestrator & Worker model tiering")
    model_sub = p_model.add_subparsers(dest="model_action", required=True)

    p_m_show = model_sub.add_parser("show", help="Show global, project, and effective model tiering")
    p_m_show.add_argument("--project", "-p", help="Project name or path")
    p_m_show.add_argument("--json", action="store_true")
    p_m_show.set_defaults(func=cmd_model)

    p_m_orch = model_sub.add_parser("set-orchestrator", help="Set dedicated Orchestrator model")
    p_m_orch.add_argument("--provider", help="Provider instance id")
    p_m_orch.add_argument("--model", help="Model slug")
    p_m_orch.add_argument("--option", action="append", help="Model option id=value (repeatable)")
    p_m_orch.add_argument("--clear", action="store_true", help="Clear orchestrator model override")
    p_m_orch.add_argument("--project", "-p", help="Save per-project override instead of global config")
    p_m_orch.add_argument("--json", action="store_true")
    p_m_orch.set_defaults(func=cmd_model)

    p_m_wrk = model_sub.add_parser("set-worker", help="Set Worker model mode and optional explicit target")
    p_m_wrk.add_argument("--mode", choices=list(VALID_WORKER_MODES), default="project_default")
    p_m_wrk.add_argument("--provider", help="Worker provider instance id")
    p_m_wrk.add_argument("--model", help="Worker model slug")
    p_m_wrk.add_argument("--option", action="append", help="Worker option id=value (repeatable)")
    p_m_wrk.add_argument("--clear", action="store_true", help="Reset worker model override")
    p_m_wrk.add_argument("--project", "-p", help="Save per-project override instead of global config")
    p_m_wrk.add_argument("--json", action="store_true")
    p_m_wrk.set_defaults(func=cmd_model)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (T3AdapterError, StoreError, FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
