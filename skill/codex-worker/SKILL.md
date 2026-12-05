---
name: codex-worker
description: >-
  Delegate bounded coding, debugging, or refactoring tasks to OpenAI Codex CLI (GPT)
  using whitelist config isolation, strict sandbox controls, live stderr progress streaming,
  optional Git worktree isolation, and structured JSON handoffs. Trigger when the user asks
  to delegate implementation or debugging work to Codex / GPT.
---

# agy-codex-worker Delegation Skill

Use this skill to delegate bounded engineering and code review to the Codex Worker (`[Codex]`) through OpenAI Codex CLI (`codex`). The Main Model (`[Host]`) owns orchestration and sign-off.

## Core Architecture & Responsibilities

1. **Prefer MCP App tools whenever available**:
   - If the `agy-codex-worker_codex_worker` MCP tools (`start_codex_task` + `wait_codex_task`) are present in your tool list, **always use them first** instead of running `codex_run.py` via shell so the user sees the live inline Codex process viewer.
   - Start tasks via the CLI only when MCP is unavailable or in terminal-only workflows. Use the CLI for diagnostics or for background `wait` on an existing MCP run; `wait` does not start Codex.
   - CLI runs via `codex_run.py` automatically stream live state to the shared agy-codex-worker MCP panel directory (pass `--no-panel-sync` to opt out).
2. **The Main Model owns orchestration and final verification**:
   - The Main Model aligns scope, dispatches, checks the handoff against acceptance criteria, and runs required host-only checks.
   - The Codex Worker handles discovery, detailed design, implementation, debugging, offline tests, and code review.
3. **Always invoke the wrapper script when using CLI**: Use `~/.gemini/config/skills/codex-worker/scripts/codex_run.py` instead of raw `codex exec`. It automatically:
   - locates `codex` across macOS, Linux, and Windows (including non-login shells);
   - runs in **`isolated` whitelist mode** by default (`--ignore-user-config`), preserving `$CODEX_HOME/auth.json` and forwarding allowlisted model, provider, shell environment, and Windows sandbox settings. Workspace-write settings apply to write tasks;
   - streams live execution milestones (`session=...`, `run: ...`, `done (exit=...)`, `turn done (...)`) to `stderr` via `--json` while keeping `stdout` pure JSON;
   - enforces explicit sandbox boundaries (`workspace-write` or `read-only`) and adds `--skip-git-repo-check` outside Git repos;
   - enforces structured JSON delivery via `~/.gemini/config/skills/codex-worker/resources/handoff_schema.json`.
3. **Give each file one writer**: Never edit the same files concurrently while Codex is running on them. For parallel tasks in a Git repo, pass `--worktree`.

## When to Delegate vs. Handle Directly

- **Delegate to `[Codex]`**: Non-trivial or correctness-critical engineering and any edit spanning ≥2 files or >20 changed lines in total. Never split a large change to bypass delegation; if a direct edit crosses either limit, stop and hand it off.
- **Handle directly on `[Host]`**: User alignment, high-level decisions, sign-off, genuinely trivial low-risk one-file tweaks (≤20 changed lines), and authorized host-only operations such as network installs, live services, or host E2E checks.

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

### 3. Multi-Turn Task (Persist Session & Resume)
Start with `--persist` when follow-up or recovery may be needed. Use `resume` for sequential follow-ups on the same task only; never reuse one `session_id` across distinct tasks:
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
- **Heavy shared foundation (shared schemas/APIs/monorepo conventions)**: first complete one `exec --mode read-only --persist` warmup scoped to shared files to get `<base_session_id>`, then fork independent write workers for initial implementation (optionally with `--worktree <name>`):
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
- Grant an authorized extra writable directory for a write task: `--add-dir <dir>`. Pass it on resumes that need the directory only if the installed CLI supports it with resume. An unsupported flag is a CLI capability blocker, not a sandbox denial or reason to re-fork. On Windows, use native absolute paths for `-C` and `--add-dir`.
- Suppress live stderr milestones: `--quiet`
- Disable syncing CLI progress to the MCP panel: `--no-panel-sync`
- Long prompt from file: `--prompt-file <path>`

### 7. Usage Statistics (`stats`)
View token usage across recorded MCP and CLI runs, or filter by project and model for `all`, `today`, `7d`, or `30d`:
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py stats --period all --table
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py stats --period 7d --project "/path/to/repo" --table
```
Use the full project path key for same-name projects. A unique project name or basename also works. Pruned pre-upgrade runs without project metadata appear under Unknown project (`--project unknown`).
A real project named `unknown` must be queried by its full path key.

### 8. Check & Apply Updates (`check-update` / `update`)
Check GitHub for newer commits (6-hour cache by default, or pass `--force`) and optionally pull + reinstall when the local clone is clean:
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py check-update --force --table
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py update
```

Same-name updates defer MCP reload while runs are active or their state is unreadable.
An upgrade from `codex-in-anti` stops before cutover in that case; retry when the runs finish.
Use `install.py --skip-reload` to skip the post-install refresh. `--force-reload` bypasses the
active-run check and can interrupt work; `--skip-reload` still skips the refresh. The MCP
update tool exposes the same controls as `skip_reload` and `force_reload`.

### 9. Wait for an Existing Run (`wait`)
Replace the example ID with the active run ID. Use `py -3` instead of `python3` on Windows,
and pass `--data-dir` if your MCP server uses a different run data directory.
```bash
python3 "$HOME/.gemini/config/skills/codex-worker/scripts/codex_run.py" wait --run-id 20261205-103000-a1b2c3 --timeout 900
```
Exit `0` means the wait condition was met, even if the worker failed or was cancelled;
`124` means the wait timed out; `2` means invalid input or an unknown run ID.
Start with the 150s MCP wait when available, then use background CLI waiting for longer
runs (see `codex-worker-mcp` for the waiting ladder). Fetch the final handoff with the
single-run MCP wait. For parallel workers, use MCP `run_ids` with `wait_mode: "any"`,
then wait again only on the returned `running_run_ids`.

## Prompting Checklist (Before Delegating)

Every delegation prompt should state:
1. **Goal**: Exact deliverable.
2. **Scope**: Files/directories allowed to modify (and what NOT to touch).
3. **Context**: Key conventions, constraints, or error logs (avoid pasting entire files Codex can read itself).
4. **Verification**: Exact test/build/lint commands Codex must run before finishing.

## Post-Run Recovery and Sign-Off (`[Host]`)

1. Inspect the JSON summary printed by `codex_run.py`: `ok`, `result.status`, `result.changed_files`, `result.verification`, `result.risks`, `tokens_used`, `usage`, and `log_file`.
2. Distinguish running wait timeouts from worker inactivity; keep waiting if the run is still active. For recoverable code/test failures, inactivity timeouts, or `partial` results, inspect the evidence and resume the owning worker's persisted `session_id`; never re-fork. Allow at most two retries for the same root cause, including host verification feedback. At the cap or without a persisted ID, make only a trivial one-file fix of ≤20 changed lines or report the exact blocker and any partial diff.
3. Route genuine sandbox boundaries to `[Host]` without a Codex retry. Check the handoff against the scope and run required host-only verification. If host tests or builds reveal a non-trivial code bug, send the exact command, error output, and failing lines to the owning session within the same cap, then re-verify on the host. Fix directly only for host environment/command adjustments or truly trivial edits within the gate.
4. Distinguish worker changes, Main Model edits, and observed verification in the final summary; include `run_id` when useful.
