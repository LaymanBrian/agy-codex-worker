---
name: codex-worker
description: >-
  Delegate bounded coding, debugging, or refactoring tasks to OpenAI Codex CLI (GPT)
  using whitelist config isolation, strict sandbox controls, live stderr progress streaming,
  optional Git worktree isolation, and structured JSON handoffs. Trigger when the user asks
  to delegate implementation or debugging work to Codex / GPT.
---

# Codex Worker Delegation Skill

Use this skill when Antigravity acts as the **orchestrator, code reviewer, and final verifier**, and delegates bounded execution tasks to OpenAI Codex CLI (`codex`).

## Core Architecture & Responsibilities

1. **Prefer MCP App tools whenever available**:
   - If the `codex-in-anti_codex_worker` MCP tools (`start_codex_task` + `wait_codex_task`) are present in your tool list, **always use them first** instead of running `codex_run.py` via shell so the user sees the live inline Codex process viewer.
   - Fall back to `codex_run.py` via shell only when the MCP server is unavailable, in terminal-only workflows, or when running `doctor`.
   - CLI runs via `codex_run.py` automatically stream live state to the shared Codex Worker MCP panel directory (pass `--no-panel-sync` to opt out).
2. **Main agent owns orchestration, Code Review, and final verification**:
   - Antigravity designs the task, reviews diffs, performs Code Review, and verifies tests/checks before reporting completion.
   - Codex CLI acts strictly as an isolated, bounded execution worker (`exec` / `resume`), not as an autonomous reviewer replacing the main agent.
3. **Always invoke the wrapper script when using CLI**: Use `~/.gemini/config/skills/codex-worker/scripts/codex_run.py` instead of raw `codex exec`. It automatically:
   - locates `codex` across macOS, Linux, and Windows (including non-login shells);
   - runs in **`isolated` whitelist mode** by default (`--ignore-user-config`), preserving `$CODEX_HOME/auth.json` and forwarding allowlisted model, provider, shell environment, and Windows sandbox settings. Workspace-write settings apply to write tasks;
   - streams live execution milestones (`session=...`, `run: ...`, `done (exit=...)`, `turn done (...)`) to `stderr` via `--json` while keeping `stdout` pure JSON;
   - enforces explicit sandbox boundaries (`workspace-write` or `read-only`) and adds `--skip-git-repo-check` outside Git repos;
   - enforces structured JSON delivery via `~/.gemini/config/skills/codex-worker/resources/handoff_schema.json`.
3. **Give each file one writer**: Never edit the same files concurrently while Codex is running on them. For parallel tasks in a Git repo, pass `--worktree`.

## When to Delegate vs. Handle Directly

- **Delegate to Codex (`exec`)**: Self-contained module implementation, boilerplate/script generation, targeted bug fixes with clear repro steps, or parallelizable tasks using `--worktree`.
- **Handle directly (Antigravity)**: Code Review, architectural decisions, trivial 1-2 line edits, quick file reads, or tasks requiring Antigravity-only tools (browser, MCP sidecars, user Q&A).

## Standard Commands

### 0. Health Check (`doctor`)
Verify `codex` CLI, login auth, config parsing, schema validity, and `git` availability:
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py doctor
```

### 1. Single-Shot Implementation Task (Default: `isolated` + `workspace-write` + `--ephemeral`)
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py exec \
  -C "<workdir>" \
  --prompt "Goal: ... Scope: ... Constraints: ... Verification: ..."
```

### 2. Parallel / Clean-Tree Execution with Git Worktree (`--worktree`)
Runs Codex in a fresh isolated Git worktree (`$TMPDIR/codex-worktrees/<name>`) on a new branch `codex/<name>` from `HEAD`, leaving your main working tree untouched:
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py exec \
  -C "<git-repo>" \
  --worktree feat-module \
  --prompt "Implement module X and run unit tests."
```
The output JSON includes `worktree.path`, `worktree.branch`, and `worktree.cleanup_command`. Review the diff on that branch before merging or cherry-picking.

### 3. Multi-Turn Task on the Same Module (Persist Session & Resume)
Start with `--persist` so `session_id` is saved (use `resume` ONLY for sequential follow-ups on the SAME task/module — never reuse one `session_id` across distinct tasks like frontend and backend):
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py exec \
  -C "<workdir>" \
  --persist \
  --prompt "<initial task>"
```
Follow up on the same session using the returned `session_id`:
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py resume \
  -C "<workdir>" \
  "<session_id>" \
  --prompt "<follow-up fix or refinement>"
```

### 4. Parallel Tasks (`exec` Cold vs. `fork` Fan-Out)
- **Loosely coupled tasks (e.g., separate frontend & backend)**: launch independent `exec` runs directly (no shared `session_id` or `fork`), optionally with `--worktree` when touching overlapping files.
- **Heavy shared foundation (shared schemas/APIs/monorepo conventions)**: first complete 1 read-only warmup `exec --persist` reading ONLY shared files to get `<base_session_id>`, then branch independent parallel workers via `fork` (optionally with `--worktree <name>`):
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py fork \
  -C "<workdir>" \
  "<base_session_id>" \
  --prompt "<bounded task for module A>"
```

### 5. Read-Only Investigation
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py exec \
  -C "<workdir>" \
  --mode read-only \
  --prompt "Investigate ... and list root causes without modifying files."
```

### 6. Tuning Model, Config Mode, and Scope
- Switch config isolation mode: `--config-mode isolated|profile|inherit` (default: `isolated`)
- Switch model: `-m <model_name>`
- Adjust reasoning effort: `--effort low|medium|high|xhigh` (default inherited from `~/.codex/config.toml` / `worker.config.toml`)
- Grant an extra writable directory for a write task: `--add-dir <dir>`. Resume requires a Codex CLI that accepts the option. On Windows, use native absolute paths for `-C` and `--add-dir`.
- Suppress live stderr milestones: `--quiet`
- Disable syncing CLI progress to the MCP panel: `--no-panel-sync`
- Long prompt from file: `--prompt-file <path>`

### 7. Usage Statistics (`stats`)
View aggregated Codex token usage (`input`, `cached`, `output`, `reasoning`, and cache hit rate) across all recorded MCP and CLI runs:
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py stats --period all --table
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py stats --period today --table
```

### 8. Check & Apply Updates (`check-update` / `update`)
Check GitHub for newer commits (6-hour cache by default, or pass `--force`) and optionally pull + reinstall when the local clone is clean:
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py check-update --force --table
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py update
```

## Prompting Checklist (Before Delegating)

Every delegation prompt should state:
1. **Goal**: Exact deliverable.
2. **Scope**: Files/directories allowed to modify (and what NOT to touch).
3. **Context**: Key conventions, constraints, or error logs (avoid pasting entire files Codex can read itself).
4. **Verification**: Exact test/build/lint commands Codex must run before finishing.

## Post-Run Verification & Review Checklist (Main Agent)

1. Inspect the JSON summary printed by `codex_run.py`: `ok`, `result.status`, `result.changed_files`, `result.verification`, `result.risks`, `tokens_used`, `usage`, and `log_file`.
2. If `ok` is `false` or `result.status != "done"`, inspect `log_file` before deciding whether to `resume` or take over directly.
3. **Always review changes yourself**: Run `git diff` (or `read_file` on changed files / worktree diff) and re-run key verification checks before reporting completion to the user.
