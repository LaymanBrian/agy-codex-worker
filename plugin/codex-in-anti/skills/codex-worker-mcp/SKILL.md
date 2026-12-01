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
   - First call `start_codex_task` with `prompt`, `cwd`, and optional `mode` (`write` | `read-only`), `worktree`, `persist` (defaults to `true`), `session_id` (to resume sequentially in place), or `fork_from_session_id` (to branch a new independent session from a warmed-up base session; mutually exclusive with `session_id`). Note: `start_codex_task` reads `model` and `effort` dynamically from `~/.codex/config.toml` (with optional override in `worker.config.toml`) and sets `timeout=1200s`, so omit `model` and `effort`.
   - `start_codex_task` returns immediately (~50ms) with a `run_id` and mounts the live inline process viewer in the conversation.
   - For single tasks, call `wait_codex_task(run_id=...)` immediately after `start_codex_task` to wait for completion and receive the structured handoff JSON (`ok`, `status`, `session_id`, `fork_from_session_id`, `changed_files`, `result`, `usage`, `worktree`, `log_file`).
   - For parallel batches (e.g., fan-out with `fork_from_session_id` or independent parallel tasks), launch all `start_codex_task` calls first so they execute concurrently, then call `wait_codex_task(run_id=...)` for each `run_id`.
3. **Reuse `session_id` or `fork_from_session_id` for Prompt Cache Efficiency**:
   - Every run persists its session by default (`persist: true`) and returns a `session_id`.
   - **Sequential turns on the same module**: pass `session_id` from the previous run (e.g., audit → implement → fix failures → polish, or timeout recovery) instead of starting a cold session.
   - **Parallel fan-out across independent modules sharing a common foundation**: run 1 warmup turn (`mode: "write"`, `persist: true`, read-only instructions to inspect shared architecture/types/conventions) to obtain `base_session_id`, then launch parallel `start_codex_task(..., fork_from_session_id=base_session_id)` runs. Share `cwd` when modules touch disjoint directories to maximize prefix cache hit, or pass distinct `worktree` names when Git branch isolation is needed.
   - Keep `mode` and `cwd` consistent across resumed/forked turns so the system prompt prefix stays cache-valid (if an audit will immediately lead to edits, prefer starting in `mode: "write"` with read-only instructions for step 1).
   - Start a fresh session (omit both `session_id` and `fork_from_session_id`) only when switching to an unrelated codebase area or when the existing session's context has grown very large (>200K tokens).
4. **Side-pane dashboard (`open_codex_panel`), Usage Stats (`get_codex_usage`), & Update Check (`check_codex_update`)**:
   - Call `open_codex_panel` when the user asks to view the Codex Worker monitor or review past/parallel runs (the panel also includes collapsible `用量` and `更新` drawers, including a one-click update button when installed from a clean local Git repo).
   - Call `get_codex_usage` (`period`: `all` | `today` | `7d` | `30d`, optional `model`) when the user asks for total/today/per-model Codex token consumption (`input`, `cached`, `output`, `reasoning`) or cache hit rate.
   - Call `check_codex_update` (`force`: `true` | `false`) when the user asks whether a newer version of `codex-worker` is available on GitHub.
   - It also auto-discovers and live-tracks runs started externally via `codex_run.py` (showing a `CLI` badge), including stopping them if needed.
5. **Never trust self-reported results blindly**:
   - After `wait_codex_task` finishes, inspect `git diff` or read the changed files and verify critical tests yourself before reporting completion.
