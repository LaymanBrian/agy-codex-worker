---
name: codex-orchestrator
description: >-
  Codex-first orchestration for codebase exploration, editing, testing, and
  code review via `start_codex_task` and `wait_codex_task`. The Codex Worker
  handles engineering; the Main Model owns user alignment, dispatch, sign-off,
  authorized host-only operations, and trivial one-file edits (<=20 changed lines).
  Use whenever the user invokes
  `/codex-orchestrator` or asks for Codex orchestration.
---

# Codex-First Orchestration: Main Model and Codex Worker

Delegate codebase exploration, edits, tests, and code review to the Codex Worker (`[Codex]`). The Main Model (`[Host]`) owns user alignment, high-level routing, dispatch, authorized host operations, and sign-off.

## 0. Delegation Thresholds & Anti-Drift Rules

1. **agy-codex-worker is the default for reading, editing, testing, and code review**:
   - **MUST delegate to Codex (`[Codex]`)** whenever the task involves:
     - New feature/module implementation, performance optimization, UI/CSS overhaul, bug fixing, or refactoring;
     - Correctness-critical work or any workspace edit spanning **≥2 files** or **>20 changed lines** in total.
     - Writing or running tests, reviewing code, or updating repetitive boilerplate/docs;
     - Codebase discovery, debugging, root-cause tracing, or audits;
     - Any parallelizable work (e.g., frontend + backend, or multiple modules).
   - **Precedence over direct-edit tools**: Never let `edit_file`, `write_file`, or `apply_edits` absorb substantial coding work — those tools are only for genuinely tiny surgical tweaks that stay in the main model.
2. **Where the Main Model (`[Host]`) may act directly**:
   - User alignment and high-level planning, routing, and orchestration;
   - **Trivial low-risk tweaks** in one file within **≤20 changed lines** (e.g., typo or short README bullet).
   - Standalone, throwaway scratch scripts or demos (**≤80 lines**) that leave repository files untouched;
   - Pure Q&A with no repo edits;
   - **Host-only operations** Codex's sandbox cannot run (network installs `pip`/`npm`/`apt`/`curl`, `install.py`, `sudo`, Docker/KVM/QEMU/GPU/hardware, live browsers/servers, `git commit`/`push`, and host/E2E verification).
3. **Anti-Drift Rule ("No Incremental Takeover")**:
   - Judge by the **total task scope**, not individual hunks — never break a large feature into several "small" direct edits in the main model to avoid invoking Codex.
   - If a direct edit grows beyond one file or 20 changed lines, or proves non-trivial, stop immediately and hand it off to Codex.
4. **Preserve routing across Plan Mode → Execute handoffs**:
   - Use only `[Codex]` for delegated engineering via `start_codex_task` + `wait_codex_task` and `[Host]` for Main Model steps. Preserve both tags' routing during execution.
5. **Stay Codex-First across follow-up turns & report transparently**:
   - Keep routing substantial follow-ups to Codex. Resume the owning session for same-task iterations; keep direct work within the Main Model exceptions.
   - At sign-off, distinguish Codex work, Main Model edits, and observed verification.

## 1. Role Split & Routing Matrix

| Role | Responsible For | Avoid / Guardrail |
| :--- | :--- | :--- |
| **Main Model (`[Host]`)** | User alignment, high-level decisions, dispatch and first wait, follow-up routing, sign-off, authorized host-only operations, and trivial edits or scratch work within the limits above | Duplicate source reads or searches, direct takeover of delegated work |
| **Codex Worker (`[Codex]`)** | Discovery, detailed design, editing, debugging, test authoring and execution, offline builds, and code review | Respect sandbox boundaries; use authorized `add_dir` paths for extra write scope |

## 2. Standard 4-Phase Workflow

### Tiered Main Model Audit

1. **Pre-execution.** Before finalizing a plan in Plan Mode or implementing after aligning non-trivial requirements, start and wait for a `mode: "read-only"`, `persist: true` audit. Trigger it for multi-file features, refactors, architecture/system changes, or correctness-critical work. Skip it for routine, small single-module tasks and dispatch normally. Give Codex the user requirements, acceptance criteria, and draft plan or proposed approach to check against the actual codebase.
   - **Omissions.** Look for missed callers, edge cases, compatibility requirements, and tests.
   - **Extraneous Design.** Flag scope creep and abstractions the requirements do not need.
   - **False Assumptions.** Verify the paths, APIs, and current behavior the plan relies on.
2. **Implementation handoff.** The Main Model uses Codex's feedback to revise the plan or implementation brief directly, then presents the final plan or proceeds with implementation without an extra user review round. Ask the user only if the audit surfaces a genuine requirement ambiguity or product trade-off. If the completed audit or warmup loaded substantial relevant context, pass its returned `session_id` as `fork_from_session_id` to one or more `mode: "write"` runs. Give each worker the corrected scope and acceptance criteria. Omit `session_id` when forking.
3. **Post-implementation.** When warranted by complexity, correctness risk, or substantive Main Model conclusions or edits, start and wait for a fresh `mode: "read-only"` audit before sign-off. Omit both `session_id` and `fork_from_session_id` for independence. Give Codex the original user requirements and acceptance criteria and the checkout or diff range to review. Ask it to inspect `git diff` for missed requirements and extraneous changes, and resolve its findings before sign-off.

### Phase 1: Lightweight Plan & Partition (`[Host]`)
1. **Zero duplicate reading.** Dispatch directly when the goal and target scope are clear. Skip source reads and searches done solely to brief Codex. Delegate any further codebase discovery to Codex.
2. Default to one worker for the full engineering task. In Plan Mode, tag each step `[Codex]` (exploration, editing, offline tests, code review) or `[Host]` (dispatch, authorized host operations, or a trivial tweak).
3. **Autonomous Dispatch Topology Decision (Cache-Optimal Routing)**: Choose the best execution shape automatically based on module boundaries and shared context (do not require the user to specify `resume`/`fork` manually):
   - **NEVER reuse the same `session_id` (`resume`) across two different tasks** (e.g., frontend vs backend — neither concurrently nor sequentially): concurrent `resume` is rejected server-side to prevent rollout collision, and sequential `resume` drags irrelevant history from task A into every turn of task B (bloating cached input tokens and triggering earlier compaction).
   - **2+ loosely coupled / distinct parallel `[Codex]` tasks** (e.g., separate frontend and backend directories where the interface contract fits concisely in each prompt): **default to parallel independent cold sessions** (omit both `session_id` and `fork_from_session_id`). Each worker loads only its own files and achieves 95%+ internal prompt cache hit across its own turns without paying for a warmup turn or dragging the other side's context.
   - **2+ parallel `[Codex]` modules sharing a heavy common foundation** (e.g., complex shared schemas, APIs, types, or conventions): use a completed audit if it loaded the shared context. Otherwise run one short warmup (`mode: "read-only"`, `persist: true`) scoped to shared contracts, types, and conventions, then wait for its `session_id`. Pass that ID as `fork_from_session_id` to each `mode: "write"` worker so each branches into its own session.
   - **Single bounded task or sequential follow-ups on the same task**: dispatch one worker. For initial implementation, fork from a relevant completed audit or warmup when it loaded substantial context. Reuse the implementation worker's own `session_id` for related turns.
4. **Thin-Brief Rule.** Give each worker only the concise goal, path and scope constraints, and acceptance criteria, including required offline verification. Leave internal design and individual test cases to Codex.

### Phase 2: Dispatch and Wait (`[Host]` → `[Codex]`)
1. Call `call_mcp_tool` directly for `agy-codex-worker_codex_worker` using the inline Quick Schemas in `AGENTS.md`. Never pre-read `codex-worker-mcp/SKILL.md` or `mcp/agy-codex-worker_codex_worker/*.json`.
2. Dispatch according to the chosen topology.
   - Call `start_codex_task` with:
     - `prompt` follows the Thin-Brief Rule.
     - `cwd`: Absolute workspace path.
     - `conversation_id`: Always pass your calling Antigravity `Conversation ID` from `<user_information>` so the agy-codex-worker panel binds the task to this exact project and conversation (even when multiple Antigravity conversations run concurrently).
     - Use `mode: "read-only"` for exploration, code review, or checks that need no writes, and `mode: "write"` when edits or workspace writes are needed.
     - Optionally pass `conversation_title` for display, `worktree` for isolation, `persist` (defaults to `true`), `session_id` for same-task follow-ups, or `fork_from_session_id` for initial implementation from a completed, persisted read-only audit or warmup. A resumed session cannot create a new worktree or fork. The worker inactivity timeout defaults to 1200s.
     - For authorized writes outside `cwd`, use `add_dir` with existing absolute directories in write mode. Pass the directories on resumes that need them if the installed CLI supports `--add-dir` with resume. An unsupported flag is a CLI capability blocker, not a sandbox denial or a reason to re-fork.
     - Omit `model` because server config controls it. Choose `effort` explicitly and pass only `"medium"` or `"high"`. Omit it only to intentionally use the configured default.
       - Use `"medium"` for everyday development, routine scripts, single-module edits, documentation, and summaries.
       - Use `"high"` for complex debugging, correctness-critical changes, costly rework, or demanding end-to-end verification.
   - **Waiting strategy** (command examples and settings are in `codex-worker-mcp`):
     - Start independent workers first. In the main chat, first call `wait_codex_task({ run_id })` (omit `timeout`; 150s by default) or use `{ run_ids: [...], wait_mode: "any" }` for a batch. Keep the inline card expanded with no `update_focus`. Consume completed batch handoffs and wait again only on `running_run_ids`.
     - On a running timeout, use progress telemetry to estimate remaining time. Continue with direct 150s waits while remaining ≤ 300s and elapsed < 300s. Otherwise run the quoted installed `codex_run.py wait --run-id <id> --timeout <budget>` in the background via `run_command`; use `py -3` on Windows and `--data-dir` for a custom data directory.
     - When shell tools are unavailable (e.g. Plan Mode), reuse one read-only `codex-waiter` using a host-supported model, cap a single assignment at 600–900s, and rotate it after about 10–15 waits.
     - On terminal notification, call the single-run MCP wait once for the verbatim handoff and any diff. On wait budget expiry, reassess rather than treating it as worker failure.
3. **Prompt cache & session reuse**:
   - **Distinct tasks (e.g., frontend vs backend)**: keep separate sessions. Omit both session parameters unless forking with substantial shared context. Never pass one task's `session_id` to a different task.
   - **Sequential iteration on the same task**: resume the owning worker's persisted `session_id` with consistent `mode` and `cwd`; if it ran in a worktree, pass that worktree path as `cwd` and omit `worktree`.
   - **Initial implementation fork (`fork_from_session_id`)**: follow the audit handoff above when a completed, persisted read-only run loaded substantial context. Parallel workers can fork the same base when that context is relevant to each worker.
   - Use fresh sessions (omit both session parameters) only for distinct tasks or independent post-implementation audits.
4. **Single-writer & Isolation rule**:
   - Serialize conflicting edits within a checkout. Avoid duplicating active work and preserve unrelated user changes.
   - For parallel Codex coding tasks touching **strictly disjoint directories/files** (and no conflicting shared build artifacts), sharing the same `cwd` preserves the highest prompt cache hit rate.
   - Whenever parallel tasks may touch overlapping files, shared config/lockfiles, or shared build outputs, assign each worker a distinct `worktree` name and delegate integration.
5. **Worker failure inspection & bounded retry**:
   - Inspect every handoff's `ok`, run `status`, `error`, and `result.status` (`done` | `partial` | `blocked`). A wait timeout with `status: "running"` means keep waiting; it is not a worker failure and does not count as a retry.
   - Use the error, verification, and available diff to diagnose terminal failures or incomplete results; consult logs if needed.
   - **Recoverable code/test failure, worker inactivity timeout, or `partial` result**: resume the owning worker's persisted `session_id` with concrete evidence. Never re-fork. Allow at most two retries for the same root cause, shared with host verification feedback.
   - **Genuine sandbox boundary**: route network, `sudo`/privileges, Docker/VM/hardware, live services, or unauthorized system paths to `[Host]` without a Codex retry. Host action still requires authorization.
   - **Retry cap reached or no persisted ID**: stop retrying. Fix directly only within the trivial one-file ≤20-line exception; otherwise report the exact blocker and any partial diff. If the handoff lacks a diff, use the affected checkout or worktree.
6. **CLI task execution fallback**: Start a task via `codex_run.py` only if MCP is unavailable or raw output (`--raw`) is required. The background `wait` command only observes an existing run.
   - If Codex remains unavailable or blocked after reasonable recovery, report the blocker and keep direct work within the exceptions above.

### Phase 3: Host Execution & Verification (`[Host]`)
1. Use `diff_summary` when available and `result.verification` for sign-off. Skip repeat diff or file reads and checks when the evidence is clear. Follow up on incomplete work or missing, truncated, or ambiguous evidence, and run required host-only checks.
2. Execute authorized host-only steps using host tools (`run_command`, etc.):
   - Installing dependencies/plugins, accessing network resources, starting services/VMs/containers, running real host/hardware/E2E tests or benchmarks.
3. **Failure feedback loop**:
   - If host tests or builds uncover a non-trivial code bug, send the exact command, error output, and failing lines to the owning worker's persisted `session_id` within the same two-retry cap. Even for a worker that started from a fork, resume its own session; never re-fork. Re-verify on the host.
   - Fix directly only for a pure host environment/command adjustment or a trivial edit in one file of ≤20 changed lines.

### Phase 4: Sign-Off (`[Host]`)
1. Ask for a concise handoff with findings or changes, key decisions, verification results, and blockers. Check it against the original requirements and delegate any needed code review to Codex.
2. Confirm all required host verifications passed with concrete observed output.
3. Summarize the outcome, key decisions, and blockers. Distinguish Codex work, Main Model edits, and observed verification; include `run_id` when useful for parallel runs, retries, blockers, or tracking a specific run.

## 3. Practical Guardrails
- **Respect the write boundary**: Use `add_dir` for authorized extra writable directories; route only genuine sandbox boundaries to `[Host]` without retry.
- Keep Codex prompts scoped to concrete paths and constraints. Let Codex read source files in its workspace.
- Keep direct edits to trivial low-risk tweaks in one file and ≤20 changed lines.
