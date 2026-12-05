---
name: codex-worker-mcp
description: >-
  Delegate codebase exploration, editing, testing, and code review to OpenAI Codex CLI (GPT)
  using the Codex Worker MCP App so the user sees a live, collapsible Codex-native
  process stream inline in Antigravity. Reference for `start_codex_task`,
  `wait_codex_task`, and the Codex Worker panel.
---

# Codex Worker MCP Orchestration

Use the `codex_worker` MCP App tools when delegating bounded execution tasks to OpenAI Codex CLI (GPT) so the user gets a **live, collapsible Codex-style process viewer** directly in Antigravity.

Main agents call `call_mcp_tool` directly using the inline Quick Schemas in `AGENTS.md`.

## Core Architecture & Responsibilities

1. **Delegate codebase work to one Codex worker by default**.
   - Use `mode: "read-only"` for exploration, code review, or checks that need no writes, and `mode: "write"` when edits or workspace writes are needed.
   - **Zero duplicate reading.** Dispatch directly when the goal and target scope are clear. Skip source reads and searches done solely to brief Codex, and let Codex do any further discovery.
   - **Thin-Brief Rule.** Give Codex only the goal, path and scope constraints, and acceptance criteria, including required offline verification. Leave internal design and individual test cases to Codex.
   - The main agent handles user alignment, high-level routing and orchestration, trivial low-risk one-file tweaks (≤20 changed lines), standalone throwaway scripts (≤80 lines) that leave repository files untouched, and authorized host-only operations such as `install.py`, `git commit`/`push`, and live servers or browsers.
   - Delegate non-trivial or correctness-critical engineering and edits spanning ≥2 files or >20 changed lines. Preserve unrelated user changes. If Codex remains unavailable or blocked after reasonable recovery, report the blocker.
2. **Always pair `start_codex_task` + `wait_codex_task`**:
   - First call `start_codex_task` with `prompt`, `cwd`, **`conversation_id`** from `<user_information>`, and optional `conversation_title`, `mode` (`write` | `read-only`), `add_dir`, `worktree`, `persist` (defaults to `true`), `session_id`, or `fork_from_session_id`. A resumed session cannot create a new worktree or fork. The worker inactivity timeout defaults to 1200s.
   - For writes outside `cwd`, pass an array of absolute directory paths in `add_dir`. On Windows, use native absolute paths for `cwd` and `add_dir`.
   - Omit `model` because server config controls it. Choose `effort` explicitly and pass only `"medium"` or `"high"`. Omit it only to intentionally use the configured default.
     - Use `"medium"` for everyday development, routine scripts, single-module edits, documentation, and summaries.
     - Use `"high"` for complex debugging, correctness-critical changes, costly rework, or demanding end-to-end verification.
   - `start_codex_task` returns immediately (~50ms) with a `run_id` and mounts the live inline process viewer in the conversation.
   - The Main Model calls `wait_codex_task({ run_id })` directly in the main chat for each new run. Omit `timeout` on the first wait to use `default_timeout_sec` (normally 150s). Keep the inline `start_codex_task` card expanded and read the full MCP responses. Omit `update_focus`.
   - On `wait_timed_out: true` with `status: "running"`, estimate remaining time from `elapsed_sec`, `latest_seq`, `idle_sec`, `last_event_summary`, and `changed_files`. Wait on the same run for `max(default_timeout_sec, estimated_remaining)` in sequential `wait_codex_task` calls of at most `max_timeout_sec` (150s at most). Reassess after each budget and stop early on terminal status. Silence during reasoning alone does not indicate a stall.
   - For justified parallel batches, start independent workers first, then wait on each `run_id`. Avoid duplicating active work and serialize conflicting edits within a checkout. Use separate worktrees for overlapping parallel writes and delegate integration.
3. **Cache-Optimal Session Dispatch (`cold` vs `resume` vs `fork`)**:
   - Every run persists its session by default (`persist: true`) and returns a `session_id`.
   - **NEVER reuse the same `session_id` across two different tasks** (e.g., frontend vs backend): concurrent `resume` is blocked server-side, and sequential `resume` drags irrelevant history from one task into every turn of the other.
   - **Distinct / loosely coupled parallel tasks (e.g., separate frontend & backend)**: omit both `session_id` and `fork_from_session_id` so each worker starts a clean independent session and maintains 95%+ internal prompt cache hit across its own turns.
   - **Implementation fork**: when a completed, persisted audit or warmup (`mode: "read-only"`, `persist: true`) loaded substantial relevant context, pass its returned ID as `fork_from_session_id` to one or more `mode: "write"` runs and omit `session_id`. Scope a shared warmup to common contracts, types, or conventions. Share `cwd` for disjoint parallel edits, or pass distinct `worktree` names when Git branch isolation is needed.
   - **Sequential turns on the SAME module**: pass that worker's own `session_id` from the previous run (e.g., implement → fix failures → polish) while keeping `mode` and `cwd` consistent (if resuming a worktree run, pass the worktree path as `cwd` and omit `worktree`).
   - **Independent post-implementation audit**: use `mode: "read-only"` and omit both session parameters. Give the auditor the original requirements and acceptance criteria to review the diff.
   - Start a fresh session (omit both `session_id` and `fork_from_session_id`) whenever switching to an unrelated task or after context exceeds ~200K tokens.
4. **Side-pane dashboard (`open_codex_panel`), Usage Stats (`get_codex_usage`), & Update Check (`check_codex_update`)**:
   - Call `open_codex_panel` (optionally passing your `conversation_id` from `<user_information>` to focus/filter the current conversation's runs) when the user asks to view the Codex Worker monitor or review past/parallel runs (the panel also includes project/conversation origin badges & filtering, plus collapsible `用量` and `更新` drawers, with one-click update via local Git pull or automatic GitHub archive download).
   - Call `get_codex_usage` (`period`: `all` | `today` | `7d` | `30d`, optional `model`) when the user asks for total/today/per-model Codex token consumption (`input`, `cached`, `output`, `reasoning`) or cache hit rate.
   - Call `check_codex_update` (`force`: `true` | `false`) when the user asks whether a newer version of `codex-worker` is available on GitHub.
   - It also auto-discovers and live-tracks runs started externally via `codex_run.py` (showing a `CLI` badge), including stopping them if needed.
5. **Review the handoff**.
   - Ask for concise findings or changes, key decisions, verification results, and blockers. Request raw logs or full diffs only when needed.
   - Use `diff_summary` when available and `result.verification` for sign-off. Follow up on incomplete work or missing, truncated, or ambiguous evidence. Run required host-only checks and summarize observed results in your own words.
