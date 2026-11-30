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
   - First call `start_codex_task` with `prompt`, `cwd`, and optional `mode` (`write` | `read-only`), `worktree`, `persist` (defaults to `true`), or `session_id` (to resume a persisted session). Note: `start_codex_task` reads `model` and `effort` dynamically from `~/.codex/config.toml` (with optional override in `worker.config.toml`) and sets `timeout=1200s`, so omit `model` and `effort`.
   - `start_codex_task` returns immediately (~50ms) with a `run_id` and mounts the live inline process viewer in the conversation.
   - Immediately call `wait_codex_task(run_id=...)` to wait for completion and receive the structured handoff JSON (`ok`, `status`, `session_id`, `changed_files`, `result`, `usage`, `worktree`, `log_file`).
3. **Reuse `session_id` for Prompt Cache Efficiency**:
   - Every run persists its session by default (`persist: true`) and returns a `session_id`.
   - For follow-up tasks touching the same module/files (e.g., audit → implement → fix failures → polish) or when resuming after a timeout/partial run, **pass `session_id` from the previous run** instead of starting a cold session.
   - Keep `mode` and `cwd` consistent across resumed turns so the system prompt prefix stays cache-valid (if an audit will immediately lead to edits, prefer starting in `mode: "write"` with read-only instructions for step 1).
   - Start a fresh session (omit `session_id`) only when switching to an unrelated topic/worktree, launching parallel independent tasks, or when the existing session's context has grown very large (>200K tokens).
4. **Side-pane dashboard (`open_codex_panel`)**:
   - Call `open_codex_panel` when the user asks to view the Codex Worker monitor or review past/parallel runs.
   - It also auto-discovers and live-tracks runs started externally via `codex_run.py` (showing a `CLI` badge), including stopping them if needed.
5. **Never trust self-reported results blindly**:
   - After `wait_codex_task` finishes, inspect `git diff` or read the changed files and verify critical tests yourself before reporting completion.
