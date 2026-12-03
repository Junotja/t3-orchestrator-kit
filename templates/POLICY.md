# Orchestrator Decision Policy (Tier 0 / Tier 1 / Tier 2)

This policy defines what workers resolve automatically, what the Orchestrator absorbs without interrupting the human, and what **must** escalate via `orch_escalate_to_human` (or fallback CLI `t3ctl gate escalate`).

---

## Tier 0 — Worker Autonomous (Zero Escalation)
Worker agents in isolated Git worktrees MUST resolve these on their own:
- Code formatting, lint fixes, type errors, and missing imports
- Adding or fixing unit tests within their assigned file scope
- Retrying failing local builds/tests up to **2 attempts**
- Reading repo files and existing docs to match established conventions

> **Worker Rule:** Never run interactive Y/N terminal prompts. If blocked by an architectural ambiguity or out-of-scope requirement, finish the turn with a concise structured blocker report back to the Orchestrator.

---

## Tier 1 — Orchestrator Absorbs (Log via `orch_record_decision`)
The Orchestrator MUST make the call and keep moving — **do not bother the human** for:
- Routine technical choices that align with existing architecture and `decisions.md`
- Module splitting, helper extraction, naming, and internal data structures
- Re-assigning or re-scoping a failed worker subtask (within the circuit-breaker budget)
- Merging clean worktree branches after deterministic verification (build + tests + lint) passes
- Resolving minor merge conflicts inside feature/integration branches

Whenever making a non-trivial Tier-1 choice, call `orch_record_decision` (or `t3ctl gate decision`) so future sessions inherit the precedent automatically.

---

## Tier 2 — Mandatory Human Escalation (Call `orch_escalate_to_human`)
STOP the affected branch and escalate to the human **only** when one of these hard gates triggers:

1. **Irreversible / External Side Effects (`critical`)**
   - Deploying to production, triggering paid/external APIs, rotating secrets, or force-pushing shared branches (`main` / `master`)
   - Deleting non-recoverable user data or production resources
2. **Destructive Schema or Public Contract Break (`high`)**
   - Dropping/renaming persisted DB columns/tables without backward-compatible migration
   - Breaking public REST/RPC/CLI contracts consumed by external clients
3. **True Business / Product Ambiguity (`ambiguity`)**
   - Two valid product behaviors conflict and neither `POLICY.md` nor `decisions.md` gives clear guidance
4. **Circuit Breaker Tripped (`circuit_breaker`)**
   - A subtask has failed **2 consecutive worker retries** on the same root cause
   - An integration branch fails verification after **2 fix rounds**
   - Token/time budget for a sub-goal looks likely to spin without progress
5. **Trust Mode Pre-Execution Plan Gate (`strict` mode)**
   - In `strict` trust mode, BEFORE spawning code-editing workers, submit a `[Plan Approval]` escalation mapping `R/X/C` goal clauses to workers, file scopes, and worker models (`A: Approve plan & proceed`, `B: Adjust plan (see note)`).

---

## Trust Modes & Human-Readable Interaction Audit
- **`strict` (default):** Pre-execution `[Plan Approval]` gate + `orch_log_interaction` audit milestones + mandatory independent read-only Reviewer worker audit (`role: "review"`) + Clause Traceability Table in final delivery.
- **`balanced`:** No pre-execution pause; keeps `orch_log_interaction` audit milestones + mandatory independent read-only Reviewer worker audit.
- **`autonomous`:** Full autonomy inside Tier-0/Tier-1 boundaries + lightweight `delegate` / `accept` / `assumption` audit logging.

Every `orch_log_interaction` / `t3ctl gate log` entry (`plan`, `delegate`, `rework`, `review`, `accept`, `assumption`) should stay concise (1–2 plain sentences) and reference explicit clause IDs (`R1`, `X1`, `C1`), files, and real verification results.

---

### Escalation Packaging Rule
Every `orch_escalate_to_human` call MUST be formatted for a **10-second mobile SSH / `/inbox` decision**:
- **Title:** 1 short line (`<= 60` chars)
- **Summary:** 1–3 sentences stating context and trade-offs (no raw log dumps)
- **Options:** 2–4 concrete options (`A`, `B`, `C`) with concise labels and impact
- **Recommended:** Explicit `recommended` key with clear reasoning in the summary
