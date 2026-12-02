---
name: codex-worker-mcp
description: >-
  Delegate bounded coding, debugging, or refactoring tasks to OpenAI Codex CLI (GPT)
  using the Codex Worker MCP App so the user sees a live, collapsible Codex-native
  process stream inline in Antigravity. Reference for `start_codex_task`,
  `wait_codex_task`, and the Codex Worker panel.
---

# Codex Worker MCP Orchestration

Use the `codex_worker` MCP App tools when delegating bounded execution tasks to OpenAI Codex CLI (GPT) so the user gets a **live, collapsible Codex-style process viewer** directly in Antigravity.

Main agents call `call_mcp_tool` directly using the inline Quick Schemas in `AGENTS.md`.

## Core Architecture & Responsibilities

1. **Main agent owns orchestration, Code Review, and final verification**:
   - **Thin-Brief Rule.** Give Codex only the goal, path and scope constraints, and acceptance criteria, including required offline verification. Leave internal design and individual test cases to Codex.
   - Codex CLI acts strictly as a whitelist-isolated, bounded execution worker.
2. **Always pair `start_codex_task` + `wait_codex_task`**:
   - First call `start_codex_task` with `prompt`, `cwd`, **`conversation_id`** from `<user_information>`, and optional `mode` (`write` | `read-only`), `worktree`, `persist` (defaults to `true`), `session_id`, or `fork_from_session_id`. A resumed session cannot create a new worktree or fork. The worker inactivity timeout defaults to 1200s.
   - Omit `model` because server config controls it. Omit `effort` by default to use `~/.codex/config.toml` or `worker.config.toml`. Set `"medium"` or `"high"` only when the task warrants an override. Other values fall back to config.
   - `start_codex_task` returns immediately (~50ms) with a `run_id` and mounts the live inline process viewer in the conversation.
   - `wait_codex_task` defaults to `timeout=150s` per call (under Antigravity's 180s MCP tool-call limit). Re-call it on `wait_timed_out: true` with `status: "running"`. The inline card shows live progress, so do not pair either call with `update_focus`.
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
5. **Review the handoff**.
   - Inspect `diff_summary` and `result.verification` first. Run additional `git diff`, file reads, or host tests only when the diff is truncated or ambiguous (including a missing diff for reported changes), or host-only verification is needed.
