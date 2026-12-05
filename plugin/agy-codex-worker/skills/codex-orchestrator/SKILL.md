---
name: codex-orchestrator
description: >-
  Codex-first orchestration for codebase exploration, editing, testing, and
  code review via `start_codex_task` and `wait_codex_task`. The main model
  handles user alignment, high-level routing and orchestration, trivial low-risk
  one-file edits (<=20 changed lines), and standalone throwaway scripts (<=80 lines).
  The default executor handles host-only operations such as installs, live
  services, and git commit/push. Use whenever the user invokes
  `/codex-orchestrator` or asks for Codex orchestration.
---

# Balanced Codex-First Orchestration: Planner + agy-codex-worker + Host Executor

Delegate codebase exploration, edits, tests, and code review to agy-codex-worker. The main model owns user alignment, high-level routing and orchestration, and sign-off from the worker's handoff.

## 0. Delegation Thresholds & Anti-Drift Rules

1. **agy-codex-worker is the default for reading, editing, testing, and code review**:
   - **MUST delegate to Codex (`[Codex]`)** whenever the task involves:
     - New feature/module implementation, performance optimization, UI/CSS overhaul, bug fixing, or refactoring;
     - Correctness-critical work or any workspace edit spanning **≥2 files** or **>20 changed lines** in total.
     - Writing or running tests, reviewing code, or updating repetitive boilerplate/docs;
     - Codebase discovery, debugging, root-cause tracing, or audits;
     - Any parallelizable work (e.g., frontend + backend, or multiple modules).
   - **Precedence over direct-edit tools**: Never let `edit_file`, `write_file`, or `apply_edits` absorb substantial coding work — those tools are only for genuinely tiny surgical tweaks that stay in the main model.
2. **Where the Main Model / Default Executor MAY act directly**:
   - User alignment and high-level planning, routing, and orchestration;
   - **Trivial low-risk tweaks** in one file within **≤20 changed lines** (e.g., typo or short README bullet).
   - Standalone, throwaway scratch scripts or demos (**≤80 lines**) that leave repository files untouched;
   - Pure Q&A with no repo edits;
   - **Host-only operations** Codex's sandbox cannot run (network installs `pip`/`npm`/`apt`/`curl`, `install.py`, `sudo`, Docker/KVM/QEMU/GPU/hardware, live browsers/servers, `git commit`/`push`, and host/E2E verification).
3. **Anti-Drift Rule ("No Incremental Takeover")**:
   - Judge by the **total task scope**, not individual hunks — never break a large feature into several "small" direct edits in the main model to avoid invoking Codex.
   - If a "small" direct edit turns out to touch more files or require deeper investigation than expected, stop and hand it off to agy-codex-worker immediately.
4. **Preserve `[Codex]` steps across Plan Mode → Execute handoffs**:
   - In Plan Mode, tag delegated exploration, editing, testing, and review as **`[Codex]`** steps that call `start_codex_task` + `wait_codex_task`. Preserve that routing during execution.
5. **Stay Codex-First across follow-up turns & report transparently**:
   - Once `/codex-orchestrator` is active in a conversation, keep routing substantial follow-up features/fixes to Codex (reusing `session_id` for same-module iterations), while still handling tiny surgical touch-ups or host commands directly when faster.
   - In the final summary, briefly distinguish **agy-codex-worker (`run_id=...`)** changes from **Main/Host** edits & verification.

## 1. Role Split & Routing Matrix

| Role | Responsible For | Avoid / Guardrail |
| :--- | :--- | :--- |
| **Main Model** | User alignment, high-level orchestration, first waits, follow-up routing, handoff sign-off, trivial low-risk one-file edits (≤20 changed lines), and standalone throwaway scripts (≤80 lines) | Duplicate source reads or searches, direct takeover of delegated work |
| **agy-codex-worker** | Codebase exploration, editing, test authoring and execution, offline builds, and code review | Network downloads, `sudo`, Docker/VM/hardware access, writing outside workspace |
| **Default Executor (Dispatch & Host Ops)** | Calling `start_codex_task` and running **host-only** commands (network, installs, services, `git commit`/`push`, E2E/hardware) | Re-implementing `[Codex]` steps directly or bypassing Codex for non-trivial bug fixes |

## 2. Standard 4-Phase Workflow

### Tiered Main Model Audit

1. **Pre-execution.** Before finalizing a plan in Plan Mode or implementing after aligning non-trivial requirements, start and wait for a `mode: "read-only"`, `persist: true` audit. Trigger it for multi-file features, refactors, architecture/system changes, or correctness-critical work. Skip it for routine, small single-module tasks and dispatch normally. Give Codex the user requirements, acceptance criteria, and draft plan or proposed approach to check against the actual codebase.
   - **Omissions.** Look for missed callers, edge cases, compatibility requirements, and tests.
   - **Extraneous Design.** Flag scope creep and abstractions the requirements do not need.
   - **False Assumptions.** Verify the paths, APIs, and current behavior the plan relies on.
2. **Implementation handoff.** The Main Model uses Codex's feedback to revise the plan or implementation brief directly, then presents the final plan or proceeds with implementation without an extra user review round. Ask the user only if the audit surfaces a genuine requirement ambiguity or product trade-off. If the completed audit or warmup loaded substantial relevant context, pass its returned `session_id` as `fork_from_session_id` to one or more `mode: "write"` runs. Give each worker the corrected scope and acceptance criteria. Omit `session_id` when forking.
3. **Post-implementation.** When warranted by complexity, correctness risk, or substantive Main Model conclusions or edits, start and wait for a fresh `mode: "read-only"` audit before sign-off. Omit both `session_id` and `fork_from_session_id` for independence. Give Codex the original user requirements and acceptance criteria and the checkout or diff range to review. Ask it to inspect `git diff` for missed requirements and extraneous changes, and resolve its findings before sign-off.

### Phase 1: Lightweight Plan & Partition (Main Model)
1. **Zero duplicate reading.** Dispatch directly when the goal and target scope are clear. Skip source reads and searches done solely to brief Codex. Delegate any further codebase discovery to Codex.
2. Default to one worker for the full engineering task. When partitioning adds value, tag each step as **`[Codex]`** (exploration, editing, offline tests, code review) or **`[Default Executor]`** (dispatch, host-only operations, or a genuinely tiny tweak).
3. **Autonomous Dispatch Topology Decision (Cache-Optimal Routing)**: Choose the best execution shape automatically based on module boundaries and shared context (do not require the user to specify `resume`/`fork` manually):
   - **NEVER reuse the same `session_id` (`resume`) across two different tasks** (e.g., frontend vs backend — neither concurrently nor sequentially): concurrent `resume` is rejected server-side to prevent rollout collision, and sequential `resume` drags irrelevant history from task A into every turn of task B (bloating cached input tokens and triggering earlier compaction).
   - **2+ loosely coupled / distinct parallel `[Codex]` tasks** (e.g., separate frontend and backend directories where the interface contract fits concisely in each prompt): **default to parallel independent cold sessions** (omit both `session_id` and `fork_from_session_id`). Each worker loads only its own files and achieves 95%+ internal prompt cache hit across its own turns without paying for a warmup turn or dragging the other side's context.
   - **2+ parallel `[Codex]` modules sharing a heavy common foundation** (e.g., complex shared schemas, APIs, types, or conventions): use a completed audit if it loaded the shared context. Otherwise run one short warmup (`mode: "read-only"`, `persist: true`) scoped to shared contracts, types, and conventions, then wait for its `session_id`. Pass that ID as `fork_from_session_id` to each `mode: "write"` worker so each branches into its own session.
   - **Single bounded task or tightly coupled sequential follow-ups on the SAME module**: start implementation in a fresh session or fork from the audit as described above. Reuse the implementation worker's own `session_id` for related implementation turns (up to ~200K context).
4. **Thin-Brief Rule.** Give each worker only the concise goal, path and scope constraints, and acceptance criteria, including required offline verification. Leave internal design and individual test cases to Codex.

### Phase 2: Dispatch agy-codex-workers
1. Call `call_mcp_tool` directly for `agy-codex-worker_codex_worker` using the inline Quick Schemas in `AGENTS.md`. Never pre-read `codex-worker-mcp/SKILL.md` or `mcp/agy-codex-worker_codex_worker/*.json`.
2. Dispatch according to the chosen topology.
   - Call `start_codex_task` with:
     - `prompt` follows the Thin-Brief Rule.
     - `cwd`: Absolute workspace path.
     - `conversation_id`: Always pass your calling Antigravity `Conversation ID` from `<user_information>` so the agy-codex-worker panel binds the task to this exact project and conversation (even when multiple Antigravity conversations run concurrently).
     - Use `mode: "read-only"` for exploration, code review, or checks that need no writes, and `mode: "write"` when edits or workspace writes are needed.
     - Optionally pass `conversation_title` for display, `worktree` for isolation, `persist` (defaults to `true`), `session_id` for same-module follow-ups, or `fork_from_session_id` for implementation from a completed, persisted read-only audit or warmup. A resumed session cannot create a new worktree or fork. The worker inactivity timeout defaults to 1200s.
     - Omit `model` because server config controls it. Choose `effort` explicitly and pass only `"medium"` or `"high"`. Omit it only to intentionally use the configured default.
       - Use `"medium"` for everyday development, routine scripts, single-module edits, documentation, and summaries.
       - Use `"high"` for complex debugging, correctness-critical changes, costly rework, or demanding end-to-end verification.
   - **Waiting strategy** (command examples and settings are in `codex-worker-mcp`):
     - Start independent workers first. In the main chat, first call `wait_codex_task({ run_id })` (omit `timeout`; 150s by default) or use `{ run_ids: [...], wait_mode: "any" }` for a batch. Keep the inline card expanded with no `update_focus`. Consume completed batch handoffs and wait again only on `running_run_ids`.
     - On a running timeout, use progress telemetry to estimate remaining time. Continue with direct 150s waits while remaining ≤ 300s and elapsed < 300s. Otherwise run the quoted installed `codex_run.py wait --run-id <id> --timeout <budget>` in the background via `run_command`; use `py -3` on Windows and `--data-dir` for a custom data directory.
     - When shell tools are unavailable (e.g. Plan Mode), reuse one read-only `flash_lite` `codex-waiter`, cap a single assignment at 600–900s, and rotate it after about 10–15 waits.
     - On terminal notification, call the single-run MCP wait once for the verbatim handoff and any diff. On wait budget expiry, reassess rather than treating it as worker failure.
3. **Prompt cache & session reuse**:
   - **Distinct tasks (e.g., frontend vs backend)**: keep separate sessions. Omit both session parameters unless forking with substantial shared context. Never pass one task's `session_id` to a different task.
   - **Sequential iteration on the SAME module**: pass that worker's own previous `session_id` when continuing work on the same files/iteration (or recovering from a failure/timeout) while keeping `mode` and `cwd` consistent; if it ran in a `worktree`, pass that worktree path as `cwd` and omit `worktree`.
   - **Implementation fork (`fork_from_session_id`)**: follow the audit handoff above when a completed, persisted read-only run loaded substantial context. Parallel workers can fork the same base when that context is relevant to each worker.
   - Reset to a fresh session (omit both `session_id` and `fork_from_session_id`) when switching to an unrelated task or after a session's context exceeds ~200K tokens.
4. **Single-writer & Isolation rule**:
   - Serialize conflicting edits within a checkout. Avoid duplicating active work and preserve unrelated user changes.
   - For parallel Codex coding tasks touching **strictly disjoint directories/files** (and no conflicting shared build artifacts), sharing the same `cwd` preserves the highest prompt cache hit rate.
   - Whenever parallel tasks may touch overlapping files, shared config/lockfiles, or shared build outputs, assign each worker a distinct `worktree` name and delegate integration.
5. **Worker failure inspection & bounded retry**:
   - After `wait_codex_task` completes for a single run or parallel batch, inspect every worker's `ok`, `status`, `error`, and `result.status` (`done` | `partial` | `blocked`) — never silently ignore a failed or partial worker in a parallel batch.
   - For any worker where `ok` is `false` or `result.status != "done"`:
     1. Read the available `error`, `diff_summary`, and `result.verification` for the failure and any partial changes. Use the run's logs if needed to diagnose an ambiguous failure.
     2. **Recoverable code/test failure, worker inactivity timeout, or `partial` completion**: resume **that worker's own returned `session_id`** (never re-fork) with concrete failure context, capped at **at most 2 retries** per worker.
     3. **Sandbox boundary block** (network, privileges, Docker/VM, out-of-workspace path): do not retry in Codex — re-route that host-only step to `[Default Executor]`.
     4. **Retries exhausted**: either apply a tiny surgical fix directly if only a few lines remain, or surface the exact blocker and partial diff to the user rather than looping indefinitely.
6. **CLI task execution fallback**: Start a task via `codex_run.py` only if MCP is unavailable or raw output (`--raw`) is required. The background `wait` command only observes an existing run.
   - If Codex remains unavailable or blocked after reasonable recovery, report the blocker and keep direct work within the exceptions above.

### Phase 3: Host Execution & Verification (Default Executor)
1. Use `diff_summary` when available and `result.verification` for sign-off. Skip repeat diff or file reads and checks when the evidence is clear. Follow up on incomplete work or missing, truncated, or ambiguous evidence, and run required host-only checks.
2. Execute non-sandbox / host-environment steps using native executor tools (`run_command`, etc.):
   - Installing dependencies/plugins, accessing network resources, starting services/VMs/containers, running real host/hardware/E2E tests or benchmarks.
3. **Failure feedback loop**:
   - If host execution or tests fail due to a non-trivial code bug: collect the exact command, error output, and failing lines, then **dispatch the fix back to Codex** by reusing that worker's own returned `session_id` (even when it originated from a `fork_from_session_id` branch — never re-fork), and re-verify on the host.
   - Fix directly in `[Default Executor]` only for a tiny surgical fix in one file or a pure host environment/command adjustment.

### Phase 4: Sign-Off (Main Model)
1. Ask for a concise handoff with findings or changes, key decisions, verification results, and blockers. Check it against the original requirements and delegate any needed code review to Codex.
2. Confirm all required host verifications passed with concrete observed output.
3. Summarize the outcome, key decisions, observed verification results, and blockers in your own words. Attribute agy-codex-worker work by `run_id` and identify any Main/Host work.

## 3. Practical Guardrails
- **Avoid wasted sandbox retries**: Never ask Codex to run commands that require internet access, `sudo`, Docker/KVM/QEMU, or out-of-workspace writes — route those steps to `[Default Executor]`.
- Keep Codex prompts scoped to concrete paths and constraints. Let Codex read source files in its workspace.
- Keep direct edits to trivial low-risk tweaks in one file and ≤20 changed lines.
