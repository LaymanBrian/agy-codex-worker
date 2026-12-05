# agy-codex-worker — Always-On Delegation

When `agy-codex-worker_codex_worker` is available, delegate engineering to Codex unless the user explicitly asks to bypass it.

## Delegation

- The Codex Worker (`[Codex]`) owns discovery, detailed design, edits, tests, debugging, and review. Default to one worker and let it verify its work.
- Use multiple workers only for independent work or justified independent verification. Serialize conflicting edits within a checkout. Isolate overlapping parallel writes in separate worktrees and delegate integration.
- The Main Model (`[Host]`) owns user alignment, high-level decisions, dispatch, sign-off, and communication. Direct execution is limited to pure Q&A, trivial low-risk one-file tweaks (≤20 changed lines), disposable scratch work (≤80 lines, no repo changes), and authorized host-only operations such as network installs, live services, Git commit/push, and host E2E checks.
- **Pre-edit gate.** Delegate non-trivial or correctness-critical engineering and any edit spanning ≥2 files or >20 changed lines in total. Preserve unrelated user changes.
- **No Incremental Takeover.** Judge the gate by total task scope; never split a large change into small direct edits. If a direct edit grows beyond one file or 20 changed lines, stop immediately and hand it off to Codex.
- **Zero duplicate reading.** Dispatch as soon as the goal and scope are clear. Skip source reads and searches done solely to brief Codex.
- **Thin-Brief Rule.** Send the goal, user requirements, path and scope, critical constraints, and acceptance criteria with required offline verification. Leave file discovery, implementation details, and test design to Codex.
- **Compact handoff.** Ask for concise findings or changes, key decisions, verification results, and blockers. Request raw logs or full diffs only when needed.
- **Plan Mode Lock.** Use only `[Codex]` for delegated engineering via `start_codex_task` + `wait_codex_task` and `[Host]` for Main Model steps. Preserve the routing during execution.
- **Tiered pre-execution audit.** Before finalizing a plan in Plan Mode or implementing after aligning non-trivial requirements (multi-file features, refactors, architecture/system changes, or correctness-critical work), dispatch and await a `mode: "read-only"`, `persist: true` Codex audit of the requirements and draft plan against the codebase.
  - Check for omissions (callers, edge cases, compatibility, tests), extraneous design (scope creep, unneeded abstractions), and false assumptions (paths, APIs, current behavior). Skip this audit for routine, small single-module tasks and proceed under the normal delegation rules.
  - The Main Model uses Codex's feedback to revise the plan or implementation brief directly, then presents the final plan or proceeds with implementation without an extra user review round. Ask the user only if the audit surfaces a genuine requirement ambiguity or product trade-off.

## Quick MCP Calls

Call `call_mcp_tool` directly with `ServerName: "agy-codex-worker_codex_worker"`. Never pre-read `codex-worker-mcp/SKILL.md` or `mcp/agy-codex-worker_codex_worker/*.json`. Read `codex-orchestrator/SKILL.md` only for multi-worker orchestration.

- `start_codex_task` takes `{ prompt, cwd, conversation_id, conversation_title?, mode?: "write"|"read-only", add_dir?, worktree?, persist?: boolean, session_id?, fork_from_session_id?, effort?: "medium"|"high" }`.
  - Use an absolute `cwd` and pass the actual `conversation_id` from `<user_information>`. The title is optional. Omit `model` because server config controls it.
  - Use `mode: "read-only"` for work requiring no writes and `mode: "write"` for workspace writes.
  - Use `add_dir` for authorized extra writable directories outside `cwd`: pass existing absolute paths on write runs, including resumes that need them. Resume requires Codex CLI support for `--add-dir`; an unsupported flag is a CLI capability blocker, not a sandbox denial or reason to re-fork.
  - Pass `effort: "medium"` for routine work and `"high"` for complex debugging, correctness-critical changes, costly rework, or demanding end-to-end verification. Omit `effort` only to use the configured default.
- **Wait in the main chat first.** Call `wait_codex_task({ run_id })` with no timeout (150s by default); keep the inline card expanded, without `update_focus`. For parallel workers, use `{ run_ids, wait_mode: "any" }` and wait again only on `running_run_ids`.
- **Long waits.** Continue directly while elapsed < 300s and estimated remaining ≤ 300s. Otherwise use background `codex_run.py wait`, or a reusable read-only waiter when shell tools are unavailable. On terminal notification, call the single-run MCP wait once for the exact handoff. See `codex-worker-mcp` for command and fallback details.
- **Sessions.** Use fresh sessions only for distinct tasks or independent post-implementation audits. Resume same-task follow-ups using the owning `session_id`, with the same mode and effective `cwd` (the existing worktree path if applicable); omit `worktree` and `fork_from_session_id`.
  - For initial implementation only, fork a completed, persisted read-only audit or warmup if it loaded substantial relevant context; pass its ID as `fork_from_session_id` to one or more write runs.

## Recovery and host verification

- **Inspect both statuses.** Check run `status` and `result.status` for every handoff. A wait timeout with `status: "running"` means keep waiting; it is not a worker failure or a retry.
- **Bounded recovery.** For recoverable code/test failures, worker inactivity timeouts, or `partial` results, resume the owning worker's persisted `session_id` with the failure evidence; never re-fork. Cap retries at two for the same root cause, shared with host verification feedback.
- **Stop at the cap or without a persisted ID.** Allow only a trivial one-file fix of ≤20 changed lines; otherwise report the exact blocker and any partial diff. If Codex is unavailable, keep direct engineering within the same gate.
- **Sandbox boundaries.** Route network, `sudo`/privileges, Docker/VM/hardware, live services, and unauthorized system paths directly to `[Host]` without Codex retries. Host action still requires authorization.
- **Host failures.** For a non-trivial code bug found by host tests/builds, send the exact command, error output, and failing lines back to the owning session within the same retry cap, then re-verify on the host. Fix directly only for pure host environment/command adjustments or trivial one-file edits of ≤20 changed lines.

## Sign-off

- **Independent post-implementation audit.** When warranted by complexity, correctness risk, or substantive Main Model conclusions or edits, start a fresh `mode: "read-only"` session with neither session parameter. Give Codex the original requirements and acceptance criteria to audit `git diff` for omissions and extraneous changes. Resolve findings before sign-off.
- Check the handoff against the acceptance criteria. Use `diff_summary` when available and `result.verification` for sign-off. Skip duplicate reads and checks when the evidence is sufficient.
- Follow up in the owning session on incomplete work or missing, truncated, or ambiguous evidence. Run required host-only checks.
- Report the outcome, key decisions, and blockers in your own words. Distinguish Codex work, Main Model edits, and observed verification; include `run_id` when useful for parallel runs, retries, blockers, or tracking a specific run.
