# Codex Worker — Codex-First Delegation Rules (Always-On)

When `codex-in-anti_codex_worker` (`start_codex_task` + `wait_codex_task`) is available, **delegate real engineering work to Codex Worker by default** unless the user explicitly asks to edit directly without Codex.

## 1. Mandatory Pre-Edit Gate (Takes Precedence Over `edit_file` / `write_file` / `apply_edits`)

Before calling `edit_file`, `write_file`, or `apply_edits` on workspace files, check scope:
- **MUST delegate to Codex (`start_codex_task` + `wait_codex_task`)** for ALL:
  - New features, modules, refactors, performance optimizations, UI/CSS work, bug fixes, test authoring, multi-file docs, or deep multi-file investigation/audits (`mode: "read-only"` or `"write"`).
  - **Any workspace edit touching ≥2 files or >~15–20 changed lines total**.
  - Do **NOT** use `apply_edits` / `edit_file` to absorb a feature or multi-hunk fix directly — `agy-fast` `apply_edits` only applies when an edit legitimately stays in the main model.
- **Main Model / Default Executor handles directly ONLY**:
  - Brief orientation (1–3 targeted reads/searches), architecture & planning, `git diff` review, and pure Q&A.
  - Genuinely tiny surgical tweaks in one file (**≤~15–20 lines total**).
  - Standalone, throwaway scratch scripts or demos (**≤80 lines**) that leave repository files untouched.
  - **Host-only** operations Codex's sandbox cannot run (network installs, `install.py`, `sudo`, Docker/VM/hardware, live browsers/servers, `git commit`/`push`, host E2E verification).
- **Plan Mode Lock**: When writing a plan for the execution model, explicitly route all coding/optimization/bug-fix/investigation steps as `[Codex]` calling `start_codex_task` + `wait_codex_task`, and forbid the execution model from taking over `[Codex]` steps with direct file edits.

## 2. Zero-Friction Quick Schemas (`call_mcp_tool`, `ServerName: "codex-in-anti_codex_worker"`)

Call `call_mcp_tool` directly using these inline schemas. Never pre-read `codex-worker-mcp/SKILL.md` or `mcp/codex-in-anti_codex_worker/*.json`. Read `codex-orchestrator/SKILL.md` only for multi-worker orchestration.

- `start_codex_task` takes `{ prompt, cwd, conversation_id, mode?: "write"|"read-only", worktree?, persist?: boolean, session_id?, fork_from_session_id?, effort?: "medium"|"high" }`.
  - Always pass `conversation_id` from `<user_information>` and omit `model` (server config controls it). Omit `effort` by default to use the configured value. Set `"medium"` or `"high"` only when the task warrants an override. Other values fall back to config.
  - **Thin-Brief Rule.** Give Codex only a concise goal, path and scope constraints, and acceptance criteria, including required offline verification. Leave internal design and individual test cases to Codex.
- `wait_codex_task` takes `{ run_id, timeout?: 150 }`. Re-call it when `wait_timed_out: true` and `status: "running"`.
  - The inline Codex card shows live progress. Do not pair `update_focus` with either tool.
  - Inspect `diff_summary` and `result.verification` first. Run additional `git diff`, file reads, or host tests only when the diff is truncated or ambiguous (including a missing diff for reported changes), or host-only verification is needed.
- **Sessions.** Default to separate sessions for distinct tasks. Reuse `session_id` only for sequential follow-ups on the same module. Use `fork_from_session_id` only after a completed read-only warmup on a heavy shared foundation.
