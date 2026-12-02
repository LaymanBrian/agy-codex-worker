---
name: codex-worker-mcp
description: >-
  Delegate bounded coding, debugging, or refactoring tasks to OpenAI Codex CLI (GPT)
  using the Codex Worker MCP App so the user sees a live, collapsible Codex-native
  process stream inline in Antigravity. Trigger when delegating work to Codex / GPT
  and the `codex_worker` MCP tools (`start_codex_task`, `wait_codex_task`) are available.
---

# Codex Worker MCP Orchestration

Use the `codex_worker` MCP App tools when delegating bounded execution tasks to OpenAI Codex CLI (GPT) so the user gets a **live, collapsible Codex-style process viewer** directly in Antigravity.

## Core Architecture & Responsibilities

1. **Main agent owns orchestration, Code Review, and final verification**:
   - Antigravity designs the task, inspects diffs, performs Code Review, and verifies tests/checks before reporting completion.
   - Codex CLI acts strictly as a whitelist-isolated, bounded execution worker.
2. **Always pair `start_codex_task` + `wait_codex_task`**:
   - First call `start_codex_task` with `prompt`, `cwd`, **`conversation_id`** (always pass your `Conversation ID` from `<user_information>` so the panel binds this run to the calling Antigravity project and conversation), and optional `mode` (`write` | `read-only`), `worktree` (mutually exclusive with `session_id`), `persist` (defaults to `true`), `session_id` (sequential `resume` ONLY for follow-up turns on the SAME task/module), or `fork_from_session_id` (branch a new independent session from a completed read-only warmup session; mutually exclusive with `session_id`). Note: `start_codex_task` reads `model` and `effort` dynamically from `~/.codex/config.toml` (with optional override in `worker.config.toml`) and uses an inactivity `timeout=1200s` (reset on every command/event), so omit `model` and `effort`.
   - `start_codex_task` returns immediately (~50ms) with a `run_id` and mounts the live inline process viewer in the conversation.
   - `wait_codex_task` defaults to `timeout=150s` per call (safely under Antigravity's 180s MCP tool-call limit). If it returns `wait_timed_out: true` while `status: "running"`, simply re-call `wait_codex_task(run_id=...)` until completion to receive the structured handoff JSON (`ok`, `status`, `session_id`, `fork_from_session_id`, `changed_files`, `result`, `usage`, `worktree`, `log_file`).
   - For parallel batches (independent cold runs or `fork_from_session_id` fan-out), launch all `start_codex_task` calls first so they execute concurrently, then call `wait_codex_task(run_id=...)` for each `run_id`.
3. **Cache-Optimal Session Dispatch (`cold` vs `resume` vs `fork`)**:
   - Every run persists its session by default (`persist: true`) and returns a `session_id`.
   - **NEVER reuse the same `session_id` across two different tasks** (e.g., frontend vs backend): concurrent `resume` is blocked server-side, and sequential `resume` drags irrelevant history from one task into every turn of the other.
   - **Distinct / loosely coupled parallel tasks (e.g., separate frontend & backend)**: omit both `session_id` and `fork_from_session_id` so each worker starts a clean independent session and maintains 95%+ internal prompt cache hit across its own turns.
   - **Parallel fan-out sharing a heavy common foundation** (complex shared schemas/APIs/monorepo conventions): run 1 completed read-only warmup turn (`mode: "write"`, `persist: true`, reading ONLY shared files) to obtain `base_session_id`, then launch parallel `start_codex_task(..., fork_from_session_id=base_session_id)` runs. Share `cwd` when modules touch disjoint directories, or pass distinct `worktree` names when Git branch isolation is needed.
   - **Sequential turns on the SAME module**: pass that worker's own `session_id` from the previous run (e.g., audit → implement → fix failures → polish, or failure recovery) while keeping `mode` and `cwd` consistent (if resuming a worktree run, pass the worktree path as `cwd` and omit `worktree`).
   - Start a fresh session (omit both `session_id` and `fork_from_session_id`) whenever switching to a different task or after context exceeds ~200K tokens.
4. **Side-pane dashboard (`open_codex_panel`), Usage Stats (`get_codex_usage`), & Update Check (`check_codex_update`)**:
   - Call `open_codex_panel` (optionally passing your `conversation_id` from `<user_information>` to focus/filter the current conversation's runs) when the user asks to view the Codex Worker monitor or review past/parallel runs (the panel also includes project/conversation origin badges & filtering, plus collapsible `用量` and `更新` drawers, with one-click update via local Git pull or automatic GitHub archive download).
   - Call `get_codex_usage` (`period`: `all` | `today` | `7d` | `30d`, optional `model`) when the user asks for total/today/per-model Codex token consumption (`input`, `cached`, `output`, `reasoning`) or cache hit rate.
   - Call `check_codex_update` (`force`: `true` | `false`) when the user asks whether a newer version of `codex-worker` is available on GitHub.
   - It also auto-discovers and live-tracks runs started externally via `codex_run.py` (showing a `CLI` badge), including stopping them if needed.
5. **Never trust self-reported results blindly**:
   - After `wait_codex_task` finishes, inspect `git diff` or read the changed files and verify critical tests yourself before reporting completion.
