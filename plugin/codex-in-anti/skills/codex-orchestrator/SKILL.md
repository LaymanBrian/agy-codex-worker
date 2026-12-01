---
name: codex-orchestrator
description: >-
  Hybrid orchestration workflow where the main model handles planning, task
  dispatch, and final code review; sandbox-safe coding and static tasks are
  delegated to OpenAI Codex via `/codex-worker-mcp` (`start_codex_task` +
  `wait_codex_task`); and non-sandbox host execution (running code requiring
  network, privileges, VMs, external devices, package installs, or out-of-workspace
  access) is handled by the default Antigravity executor. Use when the user wants
  hybrid Orchestrator + Codex execution, or invokes `/codex-orchestrator`.
---

# Hybrid Orchestration: Main Planner + Codex Worker + Default Executor

Use this workflow to split responsibilities across three roles so Codex handles bulk sandbox-safe coding while the default executor runs host-dependent operations and the main model owns architecture, dispatch, and final review.

## 1. Role Split & Routing Matrix

| Role | Responsible For | Examples |
| :--- | :--- | :--- |
| **Main Model (Planner / Reviewer)** | Codebase exploration, architecture & plan design, task decomposition, explicit step routing, and final code review | Reading context, writing the execution plan, deciding `[Codex]` vs `[Default Executor]` per step, reviewing `git diff`, verifying acceptance criteria |
| **Codex Worker (`/codex-worker-mcp`)** | All **sandbox-safe** code writing, refactoring, and read-only analysis within `workspace-write` / `read-only` boundaries | Implementing modules/features, multi-file refactoring, writing/updating unit tests, bug-fix patches, generating scripts/configs/docs, isolated `--worktree` coding, read-only code investigation |
| **Default Executor (Antigravity Native)** | All **non-sandbox / host-level execution**, plus dispatching Codex, inspecting diffs, and trivial quick fixes | Running code/experiments requiring host env, network access (`pip`/`npm`/`apt`/`curl`), `sudo`/Docker/QEMU/FEMU/KVM/GPU/hardware access, accessing paths outside the workspace, long-running benchmarks, calling `start_codex_task`/`wait_codex_task`, inspecting `git diff`, and trivial 1-2 line edits |

## 2. Standard 4-Phase Workflow

### Phase 1: Plan & Partition (Main Model)
1. Explore the codebase read-only to gather exact file paths, symbols, interfaces, and constraints.
2. Break the task into ordered, bounded steps and explicitly tag every step as either **`[Codex]`** or **`[Default Executor]`**.
3. **Autonomous Dispatch Topology Decision**: Choose the best execution shape automatically based on module boundaries and shared context (do not require the user to specify `resume`/`fork` manually):
   - **Single bounded task or tightly coupled sequential steps**: run sequentially and reuse `session_id` (`resume`) across related turns (up to ~200K context).
   - **2+ independent `[Codex]` modules sharing a common codebase foundation** (shared architecture, types, core interfaces, or conventions): plan a **Warmup → Parallel Fan-Out (`fork_from_session_id`)** topology — 1 short warmup turn (`mode: "write"`, `persist: true`, read-only inspection instructions) to cache the shared prefix and capture `base_session_id`, followed by a parallel batch of `start_codex_task(..., fork_from_session_id=base_session_id)`.
   - **2+ unrelated independent `[Codex]` tasks** (minimal shared context, or each module is large): launch parallel cold `start_codex_task` calls directly (omit both `session_id` and `fork_from_session_id`).
4. For every `[Codex]` step, specify:
   - **Goal**: Exact deliverable and behavior.
   - **Scope**: Files/directories Codex may modify (and what NOT to touch).
   - **Sandbox Boundary Note**: Explicitly tell Codex *not* to attempt network downloads, privileged/VM commands, or out-of-workspace writes — state that host execution and integration verification will be run by the default executor afterward.
   - **Sandbox-Safe Checks**: Only ask Codex to run local offline checks that succeed inside `workspace-write` (e.g., syntax checks, local unit tests), if applicable.

### Phase 2: Dispatch Coding via `/codex-worker-mcp`
1. Follow the `codex-worker-mcp` skill (`~/.gemini/config/plugins/codex-in-anti/skills/codex-worker-mcp/SKILL.md`).
2. Invoke the `codex-in-anti_codex_worker` MCP tools according to the chosen topology (via `call_mcp_tool` if lazy-loaded):
   - Call `start_codex_task` with:
     - `prompt`: Clear bounded task with Goal, Scope, Constraints, and Sandbox Boundary Note.
     - `cwd`: Absolute workspace path.
     - `mode`: `"write"` for coding tasks (`workspace-write`), `"read-only"` for analysis tasks.
     - Optional: `worktree` (for parallel/clean-tree isolation), `persist` (defaults to `true`), `session_id` (sequential resume on the same thread), or `fork_from_session_id` (parallel fan-out branching from a warmed-up base session; mutually exclusive with `session_id`). Note: `start_codex_task` reads `model` and `effort` dynamically from `~/.codex/config.toml` (with optional override in `worker.config.toml`) and sets `timeout=1200s`, so omit `model` and `effort`.
   - **Waiting strategy**:
     - For a **single or sequential step**: call `start_codex_task(...)` then immediately `wait_codex_task(run_id=...)`.
     - For a **parallel batch (fan-out `fork_from_session_id` or independent parallel runs)**: call `start_codex_task(...)` for **all** independent workers in the batch first so they run concurrently, then call `wait_codex_task(run_id=...)` for each `run_id` to collect all results (`ok`, `session_id`, `fork_from_session_id`, `changed_files`, `result`, `usage`, `worktree`, `log_file`).
3. **Prompt cache & session reuse**:
   - **Sequential iteration**: pass the previous `session_id` when continuing work on the same files/iteration (or recovering from a timeout) while keeping `mode` and `cwd` consistent; avoid spawning multiple cold sessions that each re-read the same codebase files.
   - **Parallel fan-out (`fork_from_session_id`)**: when multiple independent modules share a common architecture/types foundation, run a single warmup turn (`mode: "write"`, `persist: true`, read-only inspection instructions) to obtain `base_session_id`, then launch parallel `start_codex_task(..., fork_from_session_id=base_session_id)` runs so each worker inherits the cached prefix without polluting the others' history.
   - Only open a fresh session (omit both `session_id` and `fork_from_session_id`) for unrelated modules or after a session's context exceeds ~200K tokens.
4. **Single-writer & Isolation rule**:
   - Never let the default executor or two Codex workers edit the same files concurrently.
   - For parallel Codex coding tasks touching **strictly disjoint directories/files** (and no conflicting shared build artifacts), sharing the same `cwd` preserves the highest prompt cache hit rate.
   - Whenever parallel tasks may touch overlapping files, shared config/lockfiles, or shared build outputs, assign each worker a distinct `worktree` name for Git branch isolation and merge/cherry-pick in Phase 3/4.
5. **Worker failure inspection & bounded retry**:
   - After `wait_codex_task` completes for a single run or parallel batch, inspect every worker's `ok`, `status`, `error`, and `result.status` (`done` | `partial` | `blocked`) — never silently ignore a failed or partial worker in a parallel batch.
   - For any worker where `ok` is `false` or `result.status != "done"`:
     1. Read `error`, inspect the tail of `log_file`, and check `git status` / `git diff` (or the worker's `worktree`) to see what was already changed.
     2. **Recoverable code/test failure, timeout, or `partial` completion**: resume **that worker's own returned `session_id`** (never re-fork) with concrete failure context, capped at **at most 2 retries** per worker.
     3. **Sandbox boundary block** (network, privileges, Docker/VM, out-of-workspace path): do not retry in Codex — re-route that step to `[Default Executor]`.
     4. **Trivial fix or retries exhausted**: either complete the small fix directly in `[Default Executor]` or surface the exact blocker to the user rather than looping indefinitely.
6. **CLI fallback**: Only fall back to `python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py` if the MCP server is unavailable or if raw non-JSON text output (`--raw`, not supported by `start_codex_task`) is strictly required.

### Phase 3: Host Execution & Verification (Default Executor)
1. Inspect what Codex actually changed (`git diff` or `read_file` on `changed_files`). Never trust self-reported status blindly.
2. Execute all non-sandbox / host-environment steps using native executor tools (`run_command`, etc.):
   - Installing dependencies, accessing network resources, starting services/VMs/containers, running real builds, end-to-end tests, or benchmarks.
3. **Failure feedback loop**:
   - If host execution or tests fail due to a code bug: collect the exact command, error output, and failing lines, then dispatch a bounded fix back to Codex (reusing that worker's own returned `session_id` — even when it originated from a `fork_from_session_id` branch, never re-fork — or starting a new `start_codex_task`), and re-verify on the host.
   - Only fix directly in the default executor if it is a trivial 1-2 line edit or pure environment/command fix.

### Phase 4: Review & Sign-Off (Main Model)
1. Review the final diff against the original requirements and architecture plan (correctness, edge cases, no unintended edits outside scope).
2. Confirm all required host verifications passed with concrete observed output.
3. Report concisely to the user: what Codex implemented, what the default executor ran/verified on the host, and any remaining risks.

## 3. Practical Guardrails
- **Avoid wasted sandbox retries**: Never ask Codex to run commands that require internet access, `sudo`, Docker/KVM/QEMU, or out-of-workspace writes — route those steps to `[Default Executor]`.
- **Skip Codex overhead for trivial work**: Pure Q&A, single-file reads, or 1-2 line typo fixes should be handled directly without spinning up a Codex worker.
- **Keep Codex prompts tight**: Pass concrete file paths, interfaces, and constraints rather than pasting entire files Codex can read in its workspace.
