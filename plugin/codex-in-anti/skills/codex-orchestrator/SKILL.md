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
3. For every `[Codex]` step, specify:
   - **Goal**: Exact deliverable and behavior.
   - **Scope**: Files/directories Codex may modify (and what NOT to touch).
   - **Sandbox Boundary Note**: Explicitly tell Codex *not* to attempt network downloads, privileged/VM commands, or out-of-workspace writes — state that host execution and integration verification will be run by the default executor afterward.
   - **Sandbox-Safe Checks**: Only ask Codex to run local offline checks that succeed inside `workspace-write` (e.g., syntax checks, local unit tests), if applicable.

### Phase 2: Dispatch Coding via `/codex-worker-mcp`
1. Follow the `codex-worker-mcp` skill (`~/.gemini/config/plugins/codex-in-anti/skills/codex-worker-mcp/SKILL.md`).
2. Invoke the `codex-in-anti_codex_worker` MCP tools in pairs (via `call_mcp_tool` if lazy-loaded):
   - Call `start_codex_task` with:
     - `prompt`: Clear bounded task with Goal, Scope, Constraints, and Sandbox Boundary Note.
     - `cwd`: Absolute workspace path.
     - `mode`: `"write"` for coding tasks (`workspace-write`), `"read-only"` for analysis tasks.
     - Optional: `worktree` (for parallel/clean-tree isolation), `persist` (defaults to `true`), `session_id` (reuse across related turns/follow-ups/timeout recovery to preserve prompt cache). Note: `start_codex_task` reads `model` and `effort` dynamically from `~/.codex/config.toml` (with optional override in `worker.config.toml`) and sets `timeout=1200s`, so omit `model` and `effort`.
   - Immediately call `wait_codex_task(run_id=...)` to wait for completion and collect `ok`, `session_id`, `changed_files`, `result`, `usage`, and `log_file`.
3. **Prompt cache & session reuse**:
   - Prefer passing the previous `session_id` when continuing work on the same files/iteration (or recovering from a timeout) while keeping `mode` and `cwd` consistent; avoid spawning multiple cold sessions that each re-read the same codebase files.
   - Only open a fresh session (omit `session_id`) for unrelated modules, parallel worktrees, or after a session's context exceeds ~200K tokens.
4. **Single-writer rule**: Never let the default executor edit files concurrently while Codex is modifying the same files. Use `worktree` when running parallel Codex coding tasks.
5. **CLI fallback**: Only fall back to `python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py` if the MCP server is unavailable or if raw non-JSON text output (`--raw`, not supported by `start_codex_task`) is strictly required.

### Phase 3: Host Execution & Verification (Default Executor)
1. Inspect what Codex actually changed (`git diff` or `read_file` on `changed_files`). Never trust self-reported status blindly.
2. Execute all non-sandbox / host-environment steps using native executor tools (`run_command`, etc.):
   - Installing dependencies, accessing network resources, starting services/VMs/containers, running real builds, end-to-end tests, or benchmarks.
3. **Failure feedback loop**:
   - If host execution or tests fail due to a code bug: collect the exact command, error output, and failing lines, then dispatch a bounded fix back to Codex (reusing `session_id` if persisted, or a new `start_codex_task`), and re-verify on the host.
   - Only fix directly in the default executor if it is a trivial 1-2 line edit or pure environment/command fix.

### Phase 4: Review & Sign-Off (Main Model)
1. Review the final diff against the original requirements and architecture plan (correctness, edge cases, no unintended edits outside scope).
2. Confirm all required host verifications passed with concrete observed output.
3. Report concisely to the user: what Codex implemented, what the default executor ran/verified on the host, and any remaining risks.

## 3. Practical Guardrails
- **Avoid wasted sandbox retries**: Never ask Codex to run commands that require internet access, `sudo`, Docker/KVM/QEMU, or out-of-workspace writes — route those steps to `[Default Executor]`.
- **Skip Codex overhead for trivial work**: Pure Q&A, single-file reads, or 1-2 line typo fixes should be handled directly without spinning up a Codex worker.
- **Keep Codex prompts tight**: Pass concrete file paths, interfaces, and constraints rather than pasting entire files Codex can read in its workspace.
