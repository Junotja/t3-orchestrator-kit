# Orchestration Workflow (Symphony + Magentic-One + OpenSpec)

## 1. Dual-Ledger State Discipline (Magentic-One Pattern)
Separate macro goals from micro execution turns so long runs never suffer context rot:
- **Task Ledger (Macro):** High-level goal, confirmed specs (`openspec/` or `docs/`), registered human decisions (`orch_get_policy` / `.orchestrator/decisions.md`), and dependency graph (`orch_ledger_ready` via Beads when enabled).
- **Progress Ledger (Micro):** Which worktree/worker owns which files, current attempt count (`max 2` per subtask), and last deterministic check result.

If **2 consecutive worker turns** make no measurable progress on the same blocker, stop retrying and escalate via `orch_escalate_to_human` (`risk_level: "circuit_breaker"`).

---

## 2. Standard Execution Lifecycle (Symphony Pattern)

### Phase A — Orient & Align
1. Call `orch_get_policy(project)` to load `POLICY.md` and prior `decisions.md`.
2. If Beads is initialized (`orch_ledger_ready(project)`), pull unblocked work items; otherwise decompose the user goal into explicit subtasks with **disjoint file ownership**.
3. For brownfield changes, clarify contracts/interfaces up front before fanning out parallel workers.

### Phase B — Parallel Dispatch (`delegate_task`)
- Spawn independent subtasks concurrently via `delegate_task` with `isolation: "worktree"`.
- Serialize subtasks that touch overlapping core files or depend on another subtask's API schema.
- Give every worker:
  - Exact files/scope owned (and files NOT to touch)
  - Deterministic verification command(s) it must run before returning
  - Explicit rule: return structured blocker questions to the Orchestrator instead of stalling on human confirmation.

### Phase C — Integrate & Proof of Work
- Inspect worker results and diffs before merging worktrees.
- Run full deterministic **Proof of Work** (build, unit/integration tests, lint/typecheck) on the integrated branch.
- Never claim completion without directly observing passing checks after the final edit.

### Phase D — Escalate or Conclude
- During execution, resolve Tier-0/Tier-1 questions directly and log Tier-1 rulings via `orch_record_decision`.
- Escalate only Tier-2 gates via `orch_escalate_to_human`.
- Summarize delivered artifacts, verified checks, and any open PR/branch links cleanly at the end.
