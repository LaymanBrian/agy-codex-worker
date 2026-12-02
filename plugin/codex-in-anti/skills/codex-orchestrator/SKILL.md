---
name: codex-orchestrator
description: >-
  Balanced Codex-First hybrid orchestration workflow where OpenAI Codex handles
  the bulk of implementation, refactoring, test suites, and deep investigation
  via `start_codex_task` and `wait_codex_task`. The main
  model handles orientation, architecture/planning, diff review, and small
  surgical edits in one file (<=~15-20 lines). The default executor handles
  non-sandbox host operations (network, privileges, VMs, hardware, installs,
  git push). Use whenever the user invokes `/codex-orchestrator` or asks for
  Codex orchestration.
---

# Balanced Codex-First Orchestration: Planner + Codex Worker + Host Executor

When this skill is active, **Codex Worker should do the bulk of the coding and deep codebase work**, while the main model stays focused on architecture, task decomposition, review, small surgical touch-ups, and host-only operations — **never letting the main model absorb most of the task itself**.

## 0. Delegation Thresholds & Anti-Drift Rules

1. **Codex Worker is the default for all real coding & deep investigation**:
   - **MUST delegate to Codex (`[Codex]`)** whenever the task involves:
     - New feature/module implementation, performance optimization, UI/CSS overhaul, bug fixing, or refactoring;
     - Any workspace edit spanning **≥2 files** or **>~15–20 changed lines** in total;
     - Writing/updating non-trivial test suites or repetitive boilerplate/docs;
     - Deep multi-file debugging, root-cause tracing, or broad codebase audits (`mode: "read-only"`, or `mode: "write"` when coding follows);
     - Any parallelizable work (e.g., frontend + backend, or multiple modules).
   - **Precedence over direct-edit tools**: Never let `edit_file`, `write_file`, or `apply_edits` absorb substantial coding work — those tools are only for genuinely tiny surgical tweaks that stay in the main model.
2. **Where the Main Model / Default Executor MAY act directly**:
   - Quick orientation (1–3 targeted lookups/reads to grasp structure and boundaries before planning);
   - **Tiny surgical tweaks** in one file within **≤~15–20 lines total** (e.g., typo, single config/flag tweak, 1-hunk review polish, short README bullet);
   - Standalone, throwaway scratch scripts or demos (**≤80 lines**) that leave repository files untouched;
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
| **Main Model (Planner / Reviewer / Surgical Polish)** | Lightweight orientation (1–3 reads), architecture & task split, topology choice, handoff review, and tiny surgical edits (one file, ≤~15–20 lines) | Absorbing bulk coding, deep multi-file investigation, or chaining multiple "small" direct edits into a takeover |
| **Codex Worker** | Bulk workspace coding, features, refactors, ≥2 files or >~15–20-line changes, test authoring, offline builds/unit tests, parallel tasks, and deep read-only audits | Network downloads, `sudo`, Docker/VM/hardware access, writing outside workspace |
| **Default Executor (Dispatch & Host Ops)** | Calling `start_codex_task` / `wait_codex_task`, running **host-only** commands (network, installs, services, `git commit`/`push`, E2E/hardware), and tiny review glue fixes | Re-implementing `[Codex]` steps directly or bypassing Codex for non-trivial bug fixes |

## 2. Standard 4-Phase Workflow

### Phase 1: Lightweight Plan & Partition (Main Model)
1. Do brief targeted read-only lookups (typically 1–3 calls) to locate entry files, interfaces, and boundaries. Push deep multi-file reading and line-level digging into Codex rather than spending many main-model turns exploring.
2. Break the task into ordered, bounded steps and tag every step as **`[Codex]`** (bulk coding, deep research, offline tests, multi-file docs) or **`[Default Executor]`** (dispatch, diff review, host-only ops, or genuinely small surgical glue).
3. **Autonomous Dispatch Topology Decision (Cache-Optimal Routing)**: Choose the best execution shape automatically based on module boundaries and shared context (do not require the user to specify `resume`/`fork` manually):
   - **NEVER reuse the same `session_id` (`resume`) across two different tasks** (e.g., frontend vs backend — neither concurrently nor sequentially): concurrent `resume` is rejected server-side to prevent rollout collision, and sequential `resume` drags irrelevant history from task A into every turn of task B (bloating cached input tokens and triggering earlier compaction).
   - **2+ loosely coupled / distinct parallel `[Codex]` tasks** (e.g., separate frontend and backend directories where the interface contract fits concisely in each prompt): **default to parallel independent cold sessions** (omit both `session_id` and `fork_from_session_id`). Each worker loads only its own files and achieves 95%+ internal prompt cache hit across its own turns without paying for a warmup turn or dragging the other side's context.
   - **2+ parallel `[Codex]` modules sharing a heavy common foundation** (e.g., large monorepo with complex shared schemas/OpenAPI/Protobuf/core types & conventions that ALL workers must read): run **1 short read-only warmup turn** (`mode: "write"`, `persist: true`, strictly instructing Codex to read ONLY shared contracts/types/conventions — NOT task-specific frontend/backend implementation files) → await `wait_codex_task` to capture `base_session_id` → launch parallel `start_codex_task(..., fork_from_session_id=base_session_id)` workers (each immediately branches into its own independent `session_id` on disk).
   - **Single bounded task or tightly coupled sequential follow-ups on the SAME module**: run sequentially and reuse **that module's own** `session_id` (`resume`) across related turns (up to ~200K context).
4. **Thin-Brief Rule.** Give each worker only the concise goal, path and scope constraints, and acceptance criteria, including required offline verification. Leave internal design and individual test cases to Codex.

### Phase 2: Dispatch Codex Workers
1. Call `call_mcp_tool` directly for `codex-in-anti_codex_worker` using the inline Quick Schemas in `AGENTS.md`. Never pre-read `codex-worker-mcp/SKILL.md` or `mcp/codex-in-anti_codex_worker/*.json`.
2. Dispatch according to the chosen topology.
   - Call `start_codex_task` with:
     - `prompt` follows the Thin-Brief Rule.
     - `cwd`: Absolute workspace path.
     - `conversation_id`: Always pass your calling Antigravity `Conversation ID` from `<user_information>` so the Codex Worker panel binds the task to this exact project and conversation (even when multiple Antigravity conversations run concurrently).
     - `mode`: `"write"` for coding tasks (`workspace-write`), `"read-only"` for analysis tasks.
     - Optionally pass `worktree` for isolation, `persist` (defaults to `true`), `session_id` for same-module follow-ups, or `fork_from_session_id` for fan-out from a completed warmup. A resumed session cannot create a new worktree or fork. The worker inactivity timeout defaults to 1200s.
     - Omit `model` because server config controls it. Omit `effort` by default to use `~/.codex/config.toml` or `worker.config.toml`. Set `"medium"` or `"high"` only when the task warrants an override. Other values fall back to config.
   - **Waiting strategy**:
     - `wait_codex_task` defaults to `timeout=150s` per call (safely below Antigravity's 180s MCP tool-call limit). If it returns `wait_timed_out: true` with `status: "running"`, the worker is healthy — simply re-call `wait_codex_task(run_id=...)` until it reaches a terminal state (`done` / `error` / `cancelled`).
     - For a **single or sequential step**: call `start_codex_task(...)` then `wait_codex_task(run_id=...)` (repeating if `wait_timed_out: true`).
     - For a **parallel batch**, start all independent workers first, then wait for each `run_id`.
     - The inline card shows live progress. Do not pair `update_focus` with either call.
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
     1. Read `error`, `diff_summary`, and `result.verification` for the failure and any partial changes. Use the run's logs if needed to diagnose an ambiguous failure.
     2. **Recoverable code/test failure, timeout, or `partial` completion**: resume **that worker's own returned `session_id`** (never re-fork) with concrete failure context, capped at **at most 2 retries** per worker.
     3. **Sandbox boundary block** (network, privileges, Docker/VM, out-of-workspace path): do not retry in Codex — re-route that host-only step to `[Default Executor]`.
     4. **Retries exhausted**: either apply a tiny surgical fix directly if only a few lines remain, or surface the exact blocker and partial diff to the user rather than looping indefinitely.
6. **CLI fallback**: Only fall back to `python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py` if the MCP server is unavailable or if raw non-JSON text output (`--raw`, not supported by `start_codex_task`) is strictly required.

### Phase 3: Host Execution & Verification (Default Executor)
1. Inspect `diff_summary` and `result.verification` first. Run additional `git diff`, file reads, or host tests only when the diff is truncated or ambiguous (including a missing diff for reported changes), or host-only verification is needed.
2. Execute non-sandbox / host-environment steps using native executor tools (`run_command`, etc.):
   - Installing dependencies/plugins, accessing network resources, starting services/VMs/containers, running real host/hardware/E2E tests or benchmarks.
3. **Failure feedback loop**:
   - If host execution or tests fail due to a non-trivial code bug: collect the exact command, error output, and failing lines, then **dispatch the fix back to Codex** by reusing that worker's own returned `session_id` (even when it originated from a `fork_from_session_id` branch — never re-fork), and re-verify on the host.
   - Fix directly in `[Default Executor]` only for a tiny surgical fix in one file or a pure host environment/command adjustment.

### Phase 4: Review & Sign-Off (Main Model)
1. Review the handoff and diff evidence from Phase 3 against the original requirements, including scope and edge cases.
2. Confirm all required host verifications passed with concrete observed output.
3. Report concisely to the user with clear attribution: **Codex Worker (`run_id=...`)** changes vs. **Main/Host** edits & verification results, plus any remaining risks.

## 3. Practical Guardrails
- **Avoid wasted sandbox retries**: Never ask Codex to run commands that require internet access, `sudo`, Docker/KVM/QEMU, or out-of-workspace writes — route those steps to `[Default Executor]`.
- Keep Codex prompts scoped to concrete paths and constraints. Let Codex read source files in its workspace.
- Keep direct surgical touch-ups to one file and ≤~15–20 lines total.
