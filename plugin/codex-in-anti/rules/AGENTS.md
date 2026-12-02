# Codex Worker — Balanced Codex-First Orchestration Rules

When the `codex-in-anti` (`codex_worker`) MCP tools (`start_codex_task` + `wait_codex_task`) are available, follow a **Balanced Codex-First** workflow by default (unless the user explicitly asks to handle it directly without Codex):

- **Delegate substantial work to Codex Worker (`start_codex_task` + `wait_codex_task`)**:
  - New features/modules, UI/CSS overhauls, multi-file refactors, test suites, deep multi-file debugging/audits (`mode: "read-only"` or `"write"`), parallelizable sub-tasks, or any edit touching **≥3 files** or **>~30 lines** in total.
  - Omit `model` and `effort` (read dynamically from `~/.codex/config.toml`), and **always pass `conversation_id`** from `<user_information>` so the panel binds each run to its Antigravity project and conversation.
  - Have Codex run offline checks (`py_compile`, `pytest`, `npm test`, `tsc`, linters) inside its task; for detailed procedures read the `codex-orchestrator` skill.
- **Handle directly in Main Model / Default Executor**:
  - Brief orientation (1–3 quick lookups), planning, `git diff` review, pure Q&A, genuinely small surgical edits (**≤1–2 files and ≤~30 lines total**), and **host-only** actions Codex's sandbox cannot run (network installs, `install.py`, `sudo`, Docker/VM/hardware, browsers/servers, `git commit`/`push`).
- **Anti-Drift & Plan Mode**:
  - Judge by total task scope — never split a large task into repeated "small" direct edits to bypass Codex. In Plan Mode, tag bulk coding/investigation steps as `[Codex]` and instruct the executor not to take them over directly.
- **Cache-Optimal Dispatch & Waiting**:
  - **Never** share one `session_id` (`resume`) across distinct tasks (e.g., frontend vs backend): default to independent cold sessions (omit both `session_id` and `fork_from_session_id`), use `fork_from_session_id` only after a completed read-only warmup on a heavy shared foundation, and reuse a worker's own `session_id` only for sequential follow-ups on the same module.
  - `wait_codex_task` waits `150s` per call; if it returns `wait_timed_out: true` with `status: "running"`, simply re-call `wait_codex_task(run_id=...)` until finished, then review `git diff` before reporting.
