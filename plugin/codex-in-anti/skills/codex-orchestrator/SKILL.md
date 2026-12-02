---
name: codex-orchestrator
description: >-
  Balanced Codex-First hybrid orchestration workflow where OpenAI Codex handles
  the bulk of implementation, refactoring, test suites, and deep investigation
  via `/codex-worker-mcp` (`start_codex_task` + `wait_codex_task`); the main
  model handles orientation, architecture/planning, diff review, and small
  surgical edits (<=1-2 files, <=~30 lines); and the default executor handles
  non-sandbox host operations (network, privileges, VMs, hardware, installs,
  git push). Use whenever the user invokes `/codex-orchestrator` or asks for
  Codex orchestration.
---

# Balanced Codex-First Orchestration: Planner + Codex Worker + Host Executor

When this skill is active, **Codex Worker should do the bulk of the coding and deep codebase work**, while the main model stays focused on architecture, task decomposition, review, small surgical touch-ups, and host-only operations — **never letting the main model absorb most of the task itself**.

## 0. Delegation Thresholds & Anti-Drift Rules

1. **Codex Worker is the default for all substantial coding & investigation**:
   - **MUST delegate to Codex (`[Codex]`)** whenever the task involves:
     - New feature/module implementation, UI/CSS overhaul, or multi-file refactoring;
     - Any change spanning **3+ files** OR **>~30 changed lines** in total;
     - Writing/updating non-trivial test suites or repetitive boilerplate/docs;
     - Deep multi-file debugging, root-cause tracing, or broad codebase audits (`mode: "read-only"`, or `mode: "write"` when coding follows);
     - Any parallelizable work (e.g., frontend + backend, or multiple modules).
2. **Where the Main Model / Default Executor MAY act directly**:
   - Quick orientation (2–3 targeted lookups/reads to grasp structure and boundaries before planning);
   - **Small surgical edits** clearly within **≤1–2 files and ≤~30 lines total** (e.g., quick typo/config tweak, tiny 1–5 line glue fix during review, updating a short README bullet);
   - Pure Q&A with no repo edits;
   - **Host-only operations** Codex's sandbox cannot run (network installs `pip`/`npm`/`apt`/`curl`, `install.py`, `sudo`, Docker/KVM/QEMU/GPU/hardware, live browsers/servers, `git commit`/`push`, and host/E2E verification).
3. **Anti-Drift Rule ("No Incremental Takeover")**:
   - Judge by the **total task scope**, not individual hunks — never break a large feature into several "small" direct edits in the main model to avoid invoking Codex.
   - If a "small" direct edit turns out to touch more files or require deeper investigation than expected, stop and hand it off to Codex Worker immediately.
4. **Preserve `[Codex]` steps across Plan Mode → Execute handoffs**:
   - When writing a plan in Plan Mode, tag bulk coding/investigation/test steps as **`[Codex]`** (explicitly calling `start_codex_task` + `wait_codex_task`) and note that the execution model MUST NOT take over `[Codex]` steps with direct `edit_file`/`write_file`/`apply_edits` calls.
5. **Stay Codex-First across follow-up turns & report transparently**:
   - Once `/codex-orchestrator` is active in a conversation, keep routing substantial follow-up features/fixes to Codex (reusing `session_id` for same-module iterations), while still handling tiny surgical touch-ups or host commands directly when faster.
   - In the final summary, briefly distinguish **Codex Worker (`run_id=...`)** changes from **Main/Host** edits & verification.

## 1. Role Split & Routing Matrix

| Role | Responsible For | Avoid / Guardrail |
| :--- | :--- | :--- |
| **Main Model (Planner / Reviewer / Surgical Polish)** | Lightweight orientation (2–3 reads), architecture & task split, topology choice, final `git diff` review, and genuinely small surgical edits (≤1–2 files, ≤~30 lines) | Absorbing bulk coding, deep multi-file investigation, or chaining multiple "small" direct edits into a takeover |
| **Codex Worker (`/codex-worker-mcp`)** | Bulk workspace coding, features, refactors, ≥3 files or >~30-line changes, test authoring, offline builds/unit tests, parallel tasks, and deep read-only audits | Network downloads, `sudo`, Docker/VM/hardware access, writing outside workspace |
| **Default Executor (Dispatch & Host Ops)** | Calling `start_codex_task` / `wait_codex_task`, inspecting `git diff`, running **host-only** commands (network, installs, services, `git commit`/`push`, E2E/hardware), and tiny review glue fixes | Re-implementing `[Codex]` steps directly or bypassing Codex for non-trivial bug fixes |

## 2. Standard 4-Phase Workflow

### Phase 1: Lightweight Plan & Partition (Main Model)
1. Do brief targeted read-only lookups (typically 1–3 calls) to locate entry files, interfaces, and boundaries. Push deep multi-file reading and line-level digging into Codex rather than spending many main-model turns exploring.
2. Break the task into ordered, bounded steps and tag every step as **`[Codex]`** (bulk coding, deep research, offline tests, multi-file docs) or **`[Default Executor]`** (dispatch, diff review, host-only ops, or genuinely small surgical glue).
3. **Autonomous Dispatch Topology Decision (Cache-Optimal Routing)**: Choose the best execution shape automatically based on module boundaries and shared context (do not require the user to specify `resume`/`fork` manually):
   - **NEVER reuse the same `session_id` (`resume`) across two different tasks** (e.g., frontend vs backend — neither concurrently nor sequentially): concurrent `resume` is rejected server-side to prevent rollout collision, and sequential `resume` drags irrelevant history from task A into every turn of task B (bloating cached input tokens and triggering earlier compaction).
   - **2+ loosely coupled / distinct parallel `[Codex]` tasks** (e.g., separate frontend and backend directories where the interface contract fits concisely in each prompt): **default to parallel independent cold sessions** (omit both `session_id` and `fork_from_session_id`). Each worker loads only its own files and achieves 95%+ internal prompt cache hit across its own turns without paying for a warmup turn or dragging the other side's context.
   - **2+ parallel `[Codex]` modules sharing a heavy common foundation** (e.g., large monorepo with complex shared schemas/OpenAPI/Protobuf/core types & conventions that ALL workers must read): run **1 short read-only warmup turn** (`mode: "write"`, `persist: true`, strictly instructing Codex to read ONLY shared contracts/types/conventions — NOT task-specific frontend/backend implementation files) → await `wait_codex_task` to capture `base_session_id` → launch parallel `start_codex_task(..., fork_from_session_id=base_session_id)` workers (each immediately branches into its own independent `session_id` on disk).
   - **Single bounded task or tightly coupled sequential follow-ups on the SAME module**: run sequentially and reuse **that module's own** `session_id` (`resume`) across related turns (up to ~200K context).
4. For every `[Codex]` step, specify:
   - **Goal**: Exact deliverable and behavior.
   - **Scope**: Files/directories Codex may modify (and what NOT to touch).
   - **Sandbox Boundary Note**: Explicitly tell Codex *not* to attempt network downloads, privileged/VM commands, or out-of-workspace writes — state that host execution and integration verification will be run by the default executor afterward.
   - **Sandbox-Safe Checks**: Ask Codex to run all relevant offline checks inside `workspace-write` (syntax checks, unit tests, typechecks, linters).

### Phase 2: Dispatch Coding via `/codex-worker-mcp`
1. Follow the `codex-worker-mcp` skill (`~/.gemini/config/plugins/codex-in-anti/skills/codex-worker-mcp/SKILL.md`).
2. Invoke the `codex-in-anti_codex_worker` MCP tools according to the chosen topology (via `call_mcp_tool` if lazy-loaded):
   - Call `start_codex_task` with:
     - `prompt`: Clear bounded task with Goal, Scope, Constraints, and Sandbox Boundary Note.
     - `cwd`: Absolute workspace path.
     - `conversation_id`: Always pass your calling Antigravity `Conversation ID` from `<user_information>` so the Codex Worker panel binds the task to this exact project and conversation (even when multiple Antigravity conversations run concurrently).
     - `mode`: `"write"` for coding tasks (`workspace-write`), `"read-only"` for analysis tasks.
     - Optional: `worktree` (for parallel/clean-tree isolation; mutually exclusive with `session_id`), `persist` (defaults to `true`), `session_id` (sequential `resume` ONLY for follow-up turns on the SAME task/module), or `fork_from_session_id` (parallel fan-out branching from a completed read-only warmup session; mutually exclusive with `session_id`). Note: `start_codex_task` reads `model` and `effort` dynamically from `~/.codex/config.toml` (with optional override in `worker.config.toml`) and uses an inactivity `timeout=1200s` (reset on every command/event), so omit `model` and `effort`.
   - **Waiting strategy**:
     - `wait_codex_task` defaults to `timeout=150s` per call (safely below Antigravity's 180s MCP tool-call limit). If it returns `wait_timed_out: true` with `status: "running"`, the worker is healthy — simply re-call `wait_codex_task(run_id=...)` until it reaches a terminal state (`done` / `error` / `cancelled`).
     - For a **single or sequential step**: call `start_codex_task(...)` then `wait_codex_task(run_id=...)` (repeating if `wait_timed_out: true`).
     - For a **parallel batch (independent cold runs or `fork_from_session_id` fan-out)**: call `start_codex_task(...)` for **all** independent workers in the batch first so they run concurrently, then call `wait_codex_task(run_id=...)` for each `run_id` to collect all results (`ok`, `session_id`, `fork_from_session_id`, `changed_files`, `result`, `usage`, `worktree`, `log_file`).
3. **Prompt cache & session reuse**:
   - **Distinct tasks (e.g., frontend vs backend)**: keep separate sessions (omit both `session_id` and `fork_from_session_id` unless they share a genuinely heavy read-only foundation worth warming up). Never pass one task's `session_id` to a different task.
   - **Sequential iteration on the SAME module**: pass that worker's own previous `session_id` when continuing work on the same files/iteration (or recovering from a failure/timeout) while keeping `mode` and `cwd` consistent; if it ran in a `worktree`, pass that worktree path as `cwd` and omit `worktree`.
   - **Parallel fan-out (`fork_from_session_id`)**: ONLY when multiple parallel modules share a heavy common foundation (schemas/APIs/monorepo conventions), run 1 completed read-only warmup turn (`mode: "write"`, `persist: true`, loading ONLY shared files) to obtain `base_session_id`, then launch parallel `start_codex_task(..., fork_from_session_id=base_session_id)` runs so each worker inherits the clean shared prefix without cross-polluting.
   - Reset to a fresh session (omit both `session_id` and `fork_from_session_id`) when switching to an unrelated task or after a session's context exceeds ~200K tokens.
4. **Single-writer & Isolation rule**:
   - Never let the default executor or two Codex workers edit the same files concurrently.
   - For parallel Codex coding tasks touching **strictly disjoint directories/files** (and no conflicting shared build artifacts), sharing the same `cwd` preserves the highest prompt cache hit rate.
   - Whenever parallel tasks may touch overlapping files, shared config/lockfiles, or shared build outputs, assign each worker a distinct `worktree` name for Git branch isolation and merge/cherry-pick in Phase 3/4.
5. **Worker failure inspection & bounded retry**:
   - After `wait_codex_task` completes for a single run or parallel batch, inspect every worker's `ok`, `status`, `error`, and `result.status` (`done` | `partial` | `blocked`) — never silently ignore a failed or partial worker in a parallel batch.
   - For any worker where `ok` is `false` or `result.status != "done"`:
     1. Read `error`, inspect the tail of `log_file`, and check `git status` / `git diff` (or the worker's `worktree`) to see what was already changed.
     2. **Recoverable code/test failure, timeout, or `partial` completion**: resume **that worker's own returned `session_id`** (never re-fork) with concrete failure context, capped at **at most 2 retries** per worker.
     3. **Sandbox boundary block** (network, privileges, Docker/VM, out-of-workspace path): do not retry in Codex — re-route that host-only step to `[Default Executor]`.
     4. **Retries exhausted**: either apply a tiny surgical fix directly if only a few lines remain, or surface the exact blocker and partial diff to the user rather than looping indefinitely.
6. **CLI fallback**: Only fall back to `python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py` if the MCP server is unavailable or if raw non-JSON text output (`--raw`, not supported by `start_codex_task`) is strictly required.

### Phase 3: Host Execution & Verification (Default Executor)
1. Inspect what Codex actually changed (`git status --short` and `git diff` on `changed_files`). Never trust self-reported status blindly.
2. Execute non-sandbox / host-environment steps using native executor tools (`run_command`, etc.):
   - Installing dependencies/plugins, accessing network resources, starting services/VMs/containers, running real host/hardware/E2E tests or benchmarks.
3. **Failure feedback loop**:
   - If host execution or tests fail due to a non-trivial code bug: collect the exact command, error output, and failing lines, then **dispatch the fix back to Codex** by reusing that worker's own returned `session_id` (even when it originated from a `fork_from_session_id` branch — never re-fork), and re-verify on the host.
   - Only fix directly in `[Default Executor]` when it is genuinely a tiny surgical fix (≤1–2 files, a few lines) or a pure host environment/command adjustment.

### Phase 4: Review & Sign-Off (Main Model)
1. Review the final diff against the original requirements and architecture plan (correctness, edge cases, no unintended edits outside scope).
2. Confirm all required host verifications passed with concrete observed output.
3. Report concisely to the user with clear attribution: **Codex Worker (`run_id=...`)** changes vs. **Main/Host** edits & verification results, plus any remaining risks.

## 3. Practical Guardrails
- **Avoid wasted sandbox retries**: Never ask Codex to run commands that require internet access, `sudo`, Docker/KVM/QEMU, or out-of-workspace writes — route those steps to `[Default Executor]`.
- **Keep Codex prompts tight**: Pass concrete file paths, interfaces, and constraints rather than pasting entire files Codex can read in its workspace.
- **Guard against scope creep in the main model**: Tiny surgical touch-ups (≤1–2 files, ≤~30 lines) are fine directly, but never let the main model absorb the bulk of implementation or deep debugging.
