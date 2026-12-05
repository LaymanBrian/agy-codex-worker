# agy-codex-worker — Always-On Delegation

When `agy-codex-worker_codex_worker` is available, delegate engineering to Codex unless the user explicitly asks to bypass it.

## Delegation

- Default to one Codex worker for discovery, detailed design, edits, tests, debugging, and review. Let it resolve routine failures and verify its work.
- Use multiple workers only for independent work or justified independent verification. Serialize conflicting edits within a checkout. Isolate overlapping parallel writes in separate worktrees and delegate integration.
- The Main Model owns user alignment, high-level decisions, sign-off, and communication. Direct execution is limited to pure Q&A, trivial low-risk one-file tweaks (≤20 changed lines), disposable scratch work (≤80 lines, no repo changes), and authorized host-only operations.
- **Pre-edit gate.** Delegate non-trivial or correctness-critical engineering and any edit spanning ≥2 files or >20 changed lines in total. Preserve unrelated user changes.
- **Zero duplicate reading.** Dispatch as soon as the goal and scope are clear. Skip source reads and searches done solely to brief Codex.
- **Thin-Brief Rule.** Send the goal, user requirements, path and scope, critical constraints, and acceptance criteria with required offline verification. Leave file discovery, implementation details, and test design to Codex.
- **Compact handoff.** Ask for concise findings or changes, key decisions, verification results, and blockers. Request raw logs or full diffs only when needed.
- **Plan Mode Lock.** Tag delegated engineering steps `[Codex]` with `start_codex_task` + `wait_codex_task` and preserve that routing during execution.
- **Tiered pre-execution audit.** Before finalizing a plan in Plan Mode or implementing after aligning non-trivial requirements (multi-file features, refactors, architecture/system changes, or correctness-critical work), dispatch and await a `mode: "read-only"`, `persist: true` Codex audit of the requirements and draft plan against the codebase.
  - Check for omissions (callers, edge cases, compatibility, tests), extraneous design (scope creep, unneeded abstractions), and false assumptions (paths, APIs, current behavior). Skip this audit for routine, small single-module tasks and proceed under the normal delegation rules.
  - The Main Model uses Codex's feedback to revise the plan or implementation brief directly, then presents the final plan or proceeds with implementation without an extra user review round. Ask the user only if the audit surfaces a genuine requirement ambiguity or product trade-off.
- If Codex remains unavailable or blocked after reasonable recovery, report the blocker and keep direct work within the exceptions above.

## Quick MCP Calls

Call `call_mcp_tool` directly with `ServerName: "agy-codex-worker_codex_worker"`. Never pre-read `codex-worker-mcp/SKILL.md` or `mcp/agy-codex-worker_codex_worker/*.json`. Read `codex-orchestrator/SKILL.md` only for multi-worker orchestration.

- `start_codex_task` takes `{ prompt, cwd, conversation_id, conversation_title?, mode?: "write"|"read-only", add_dir?, worktree?, persist?: boolean, session_id?, fork_from_session_id?, effort?: "medium"|"high" }`.
  - Use an absolute `cwd` and pass the actual `conversation_id` from `<user_information>`. The title is optional. Omit `model` because server config controls it.
  - Use `mode: "read-only"` for work requiring no writes and `mode: "write"` for workspace writes.
  - Pass `effort: "medium"` for routine work and `"high"` for complex debugging, correctness-critical changes, costly rework, or demanding end-to-end verification. Omit `effort` only to use the configured default.
- **Wait in the main chat first.** Call `wait_codex_task({ run_id })` with no timeout (150s by default); keep the inline card expanded, without `update_focus`. For parallel workers, use `{ run_ids, wait_mode: "any" }` and retry only `running_run_ids`.
- **Long waits.** Continue directly while elapsed < 300s and estimated remaining ≤ 300s. Otherwise use background `codex_run.py wait`, or the reusable `flash_lite` waiter when shell tools are unavailable. On terminal notification, call the single-run MCP wait once for the exact handoff. See `codex-worker-mcp` for command and fallback details.
- **Sessions.** Use separate sessions for distinct tasks. Reuse `session_id` for sequential follow-ups on the same task, without `worktree` or `fork_from_session_id`. When a completed, persisted `mode: "read-only"` audit or warmup loaded substantial context relevant to implementation, pass its ID as `fork_from_session_id` to one or more `mode: "write"` runs.

## Sign-off

- **Independent post-implementation audit.** When warranted by complexity, correctness risk, or substantive Main Model conclusions or edits, start a fresh `mode: "read-only"` session with neither session parameter. Give Codex the original requirements and acceptance criteria to audit `git diff` for omissions and extraneous changes. Resolve findings before sign-off.
- Check the handoff against the acceptance criteria. Use `diff_summary` when available and `result.verification` for sign-off. Skip duplicate reads and checks when the evidence is sufficient.
- Follow up on incomplete work or missing, truncated, or ambiguous evidence, preferably in the same session. Run required host-only checks. Report the outcome, key decisions, observed verification results, and blockers in your own words.
