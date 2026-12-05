---
name: codex-worker-mcp
description: >-
  Delegate codebase exploration, editing, testing, and code review to OpenAI Codex CLI (GPT)
  using the agy-codex-worker MCP App so the user sees a live, collapsible Codex-native
  process stream inline in Antigravity. Reference for `start_codex_task`,
  `wait_codex_task`, and the agy-codex-worker panel.
---

# agy-codex-worker MCP Orchestration

Use the `codex_worker` MCP App tools when delegating bounded execution tasks to OpenAI Codex CLI (GPT) so the user gets a **live, collapsible Codex-style process viewer** directly in Antigravity.

The Main Model (`[Host]`) calls `call_mcp_tool` directly using the inline Quick Schemas in `AGENTS.md`.

## Core Architecture & Responsibilities

1. **Delegate codebase work to one Codex Worker (`[Codex]`) by default**.
   - Use `mode: "read-only"` for exploration, code review, or checks that need no writes, and `mode: "write"` when edits or workspace writes are needed.
   - **Zero duplicate reading.** Dispatch directly when the goal and target scope are clear. Skip source reads and searches done solely to brief Codex, and let Codex do any further discovery.
   - **Thin-Brief Rule.** Give Codex only the goal, path and scope constraints, and acceptance criteria, including required offline verification. Leave internal design and individual test cases to Codex.
   - The Main Model handles user alignment, dispatch, sign-off, trivial low-risk one-file tweaks (≤20 changed lines), standalone throwaway scripts (≤80 lines) that leave repository files untouched, and authorized host-only operations such as `install.py`, `git commit`/`push`, and live servers or browsers.
   - Delegate non-trivial or correctness-critical engineering and edits spanning ≥2 files or >20 changed lines across the total task. Preserve unrelated user changes and follow the anti-drift rules in `AGENTS.md`.
2. **Always pair `start_codex_task` + `wait_codex_task`**:
   - First call `start_codex_task` with `prompt`, `cwd`, **`conversation_id`** from `<user_information>`, and optional `conversation_title`, `mode` (`write` | `read-only`), `add_dir`, `worktree`, `persist` (defaults to `true`), `session_id`, or `fork_from_session_id`. A resumed session cannot create a new worktree or fork. The worker inactivity timeout defaults to 1200s.
   - For authorized writes outside `cwd`, pass an array of existing absolute directory paths in `add_dir` with `mode: "write"`. Include it on resumes that need those paths only if the installed CLI supports `--add-dir` with resume. An unsupported flag is a CLI capability blocker, not a sandbox denial or reason to re-fork. On Windows, use native absolute paths for `cwd` and `add_dir`.
   - Omit `model` because server config controls it. Choose `effort` explicitly and pass only `"medium"` or `"high"`. Omit it only to intentionally use the configured default.
     - Use `"medium"` for everyday development, routine scripts, single-module edits, documentation, and summaries.
     - Use `"high"` for complex debugging, correctness-critical changes, costly rework, or demanding end-to-end verification.
   - `start_codex_task` returns immediately (~50ms) with a `run_id` and mounts the live inline process viewer in the conversation.
   - **First wait.** The Main Model calls `wait_codex_task({ run_id })` in the main chat with `timeout` omitted (default floor and ceiling: 150s; returns early on completion). Keep the inline card expanded and do not pair either tool with `update_focus`.
   - **Still running.** On `wait_timed_out: true` with `status: "running"`, estimate remaining time from `elapsed_sec`, `idle_sec`, `delta_events`, `command_elapsed_sec`, `active_command_hint`, `last_event_summary`, and `changed_files`. Continue in the main chat in 150s chunks while elapsed < 300s and estimated remaining ≤ 300s. Reasoning silence alone is not a stall.
   - **Long wait.** At elapsed ≥ 300s or estimated remaining > 300s, use Antigravity's background `run_command` with `WaitMsBeforeAsync=500` and `NotificationTimeoutSeconds` longer than the CLI budget, where supported. The process polls without model turns. Replace the sample ID and quote the actual installed path. The CLI budget defaults to 900s and the poll interval to 1s. A plugin-only install has the server copy; a standalone install has the same script under `skills/codex-worker/scripts`. Adjust for custom install roots; use `--data-dir "<plugin data directory>"` if the MCP data directory differs from the CLI default.
     - Linux/macOS: `python3 "$HOME/.gemini/config/plugins/agy-codex-worker/server/codex_run.py" wait --run-id 20261205-103000-a1b2c3 --timeout 900`
     - Windows PowerShell: `py -3 "$HOME/.gemini/config/plugins/agy-codex-worker/server/codex_run.py" wait --run-id 20261205-103000-a1b2c3 --timeout 900`
   - **No shell tools (e.g. Plan Mode).** Define a reusable `codex-waiter` with `EnableMCPTools: true`, `EnableWriteTools: false`, and `EnableSubagentTools: false`. Use a host-supported model. Give it a run ID and budget for sequential MCP waits until terminal or budget expiry; cap a single assignment at 600–900s. Have it return terminal status or raw progress, without editing or spawning agents. Reuse its `conversationId` via `send_message` between assignments; rotate it after about 10–15 wait calls.
   - **On notification.** CLI exit `0` means a terminal state, including failure or cancellation. After either waiting method reports terminal status, call `wait_codex_task({ run_id })` once in the main chat for the verbatim handoff, including any diff. Exit `124` or a waiter budget expiry means reassess and continue if the task is still running; exit `2` means check the arguments, run ID, and data directory.
   - **Parallel workers.** Start independent workers first, then call `wait_codex_task({ run_ids: [...], wait_mode: "any" })` (up to 20 IDs). Consume each completed handoff and wait only on `running_run_ids` next. Use `"all"` for a barrier; fetch a single-run handoff if you need its diff. Serialize conflicting edits or use separate worktrees and delegate integration.
3. **Cache-Optimal Session Dispatch (`cold` vs `resume` vs `fork`)**:
   - Sessions are persisted by default (`persist: true`). Recovery requires the owning worker's persisted `session_id`; a failure before session creation may not return one.
   - **NEVER reuse the same `session_id` across two different tasks** (e.g., frontend vs backend): concurrent `resume` is blocked server-side, and sequential `resume` drags irrelevant history from one task into every turn of the other.
   - **Distinct / loosely coupled parallel tasks (e.g., separate frontend & backend)**: omit both `session_id` and `fork_from_session_id` so each worker starts a clean independent session and maintains 95%+ internal prompt cache hit across its own turns.
   - **Initial implementation fork**: when a completed, persisted audit or warmup (`mode: "read-only"`, `persist: true`) loaded substantial relevant context, pass its returned ID as `fork_from_session_id` to one or more `mode: "write"` runs and omit `session_id`. Scope a shared warmup to common contracts, types, or conventions. Share `cwd` for disjoint parallel edits, or pass distinct `worktree` names when Git branch isolation is needed.
   - **Sequential turns on the same task**: pass the owning worker's persisted `session_id` (e.g., implement → fix failures → polish) while keeping `mode` and `cwd` consistent (if resuming a worktree run, pass the worktree path as `cwd` and omit `worktree`). Never re-fork for recovery.
   - **Independent post-implementation audit**: use `mode: "read-only"` and omit both session parameters. Give the auditor the original requirements and acceptance criteria to review the diff.
   - Use fresh sessions (omit both session parameters) only for distinct tasks or independent post-implementation audits.
4. **Side-pane dashboard (`open_codex_panel`), Usage Stats (`get_codex_usage`), & Update Check (`check_codex_update`)**:
   - Call `open_codex_panel` to show **Runs**, optionally passing `conversation_id` from `<user_information>` to focus the current conversation. Runs also holds the update controls; switch to **Usage** for the full-page dashboard.
   - Call `get_codex_usage` for token consumption and cache hit rate. Combine `period` (`all` | `today` | `7d` | `30d`) with optional `project` and `model` filters. Use a full project path key from `projects`, a unique project name or basename, or `unknown`. In Usage, the project selector and 「按项目汇总」 table share the same filter. Pruned pre-upgrade runs without project metadata appear under Unknown project.
   - A real project named `unknown` must be queried by its full path key.
   - Call `check_codex_update` (`force`: `true` | `false`) when the user asks whether a newer version of `agy-codex-worker` is available on GitHub.
   - It also auto-discovers and live-tracks runs started externally via `codex_run.py` (showing a `CLI` badge), including stopping them if needed.
5. **Review the handoff**.
   - Ask for concise findings or changes, key decisions, verification results, and blockers. Request raw logs or full diffs only when needed.
   - Inspect both run `status` and `result.status`. Use `diff_summary` when available and `result.verification` for sign-off. Follow `AGENTS.md` for bounded recovery, host verification feedback, and final attribution.
