---
name: xingchi-orchestrator
description: >-
  Token-efficient Thin-Orchestrator workflow pairing the currently active
  primary model in Antigravity (Thin Approver, Security Gatekeeper & Final
  Sign-Off) with gpt-6.1-sol via XingChi (Heavy Explorer, Plan Drafter,
  Executor, Self-Tester & Diff Reviewer at ultra effort). Trigger when the user
  asks Antigravity's active model to orchestrate/delegate coding tasks to
  gpt-6.1-sol (XingChi), or invokes /xingchi-orchestrator.
---

# XingChi Thin-Orchestrator (`Thin Antigravity Gatekeeper` + `Heavy gpt-6.1-sol Worker`)

Minimizes Antigravity token usage by keeping the **currently selected primary model in Antigravity** thin (plan approver, Security Gatekeeper, recovery coordinator, final sign-off) while offloading heavy codebase reading, detailed plan drafting, implementation, self-testing/fixing, and diff review to **`gpt-6.1-sol`** (via MCP `xingchi_ask` / `xingchi_review` or CLI `xingchi.py`) at default reasoning effort **`ultra`**.

## Role Split & Token Budget Principle

- **Thin Gatekeeper & Approver (Active Antigravity Model)**:
  - **Do NOT bulk-read the codebase or full diffs into Antigravity's context.** Keep Antigravity's context small and high-signal.
  - Clarifies ambiguous user intent, enforces the Mandatory Security Gate, reviews/approves XingChi's compact plan, manages connection recovery & re-planning, checks compact git/test status, and reports final results.
- **Heavy Worker (`gpt-6.1-sol` via XingChi, default `reasoning_effort="ultra"`)**:
  - Explores the repo directly inside `workdir` (`read-only`), drafts the detailed step-by-step plan, implements changes, runs build/lint/test commands and self-fixes failures in one cohesive loop, and runs `xingchi_review` on the final diff.
  - Always returns **compact structured output** (no raw file dumps or huge logs) so Antigravity's context stays lean across turns.

## Workflow

### Phase 0 — Intent Triage & Pre-Dispatch Safety (Active Antigravity Model — Thin)

1. Clarify ambiguous requirements with the user first so `gpt-6.1-sol` never guesses.
2. **Do NOT bulk-read repo files** in Antigravity (at most confirm `workdir` or inspect 1–2 tiny files if strictly needed to verify scope or secret boundaries).
3. Apply **Security Gate — Prompt Hygiene** before every XingChi call:
   - Never paste `XINGCHI_API_KEY`, `.env` / `.env.*`, API keys, bearer/OAuth/JWT tokens, credentials, private keys (`*.pem`, `*.key`), or private internal data into prompts.
   - Explicitly forbid `gpt-6.1-sol` from reading `.env*`, credential stores, or printing secret environment variables.
4. **If the request is purely a question or explanation** requiring no edits, dispatch a single `xingchi_ask` (`sandbox="read-only"`, `reasoning_effort="ultra"`) to inspect `workdir` and return a concise answer, then respond to the user and skip Phases 1–4.

### Phase 1 — Repo Exploration & Detailed Plan Drafting (`gpt-6.1-sol`, `read-only`, `ultra`)

Dispatch `xingchi_ask` with `workdir="<repo_root>"`, `model="gpt-6.1-sol"`, `sandbox="read-only"`, `reasoning_effort="ultra"`, `response_mode="plan"` (or fall back to [xingchi.py](../xingchi-api/scripts/xingchi.py) `--sandbox read-only --effort ultra --mode plan` if MCP is unavailable or cached MCP schema lacks `sandbox`/`ultra`/`response_mode`).

Codex enforces the strict JSON `plan` schema (`objective`, `out_of_scope`, `target_files`, `steps`, `security_flags`, `verification_commands`, `open_questions`) so output stays compact and machine-structured without raw file dumps. Instruct `gpt-6.1-sol` to explore all relevant files, symbols, call sites, types/interfaces, existing helpers, and tests directly in `workdir` and populate every field concretely (including exact signatures, data contracts, edge cases, and invariants inside `steps`).

*(Fast-path: for trivial 1-file, non-sensitive edits where the user already named the exact file and exact change, Antigravity may skip Phase 1 and proceed directly to Phase 2 Security Gate → Phase 3.)*

### Phase 2 — Plan Approval & Mandatory Security Gate (Active Antigravity Model — Thin)

Review XingChi's compact Phase 1 plan **without re-reading the entire repo** (only spot-check a specific file/lines with `read_file` if something in the plan looks questionable or security-sensitive):

1. **Plan Review**: Verify architectural soundness, edge cases, scope discipline, and minimal complexity. Tighten or amend any weak points directly in the approved plan text.
2. **User Confirmation (when needed)**: If the plan raises open questions, breaking changes, or major architectural tradeoffs, show the compact plan to the user and confirm before Phase 3.
3. **Mandatory Security Gate (Before Any Writable Dispatch)**:
   - **Hard runtime checks**: `xingchi.py` automatically scans prompts for secret patterns (`error_type="security_error"`) and blocks writable sandboxes on root/home/system/credential directories before invoking Codex.
   - **Sensitive data leakage check**: Confirm zero secrets/tokens/private keys are in the prompt and forbid reading `.env*`/credentials or printing secret env vars.
   - **Risky system operation check**: Check whether the plan touches files outside the repo, deletes/overwrites critical files, runs dangerous shell/git commands (`rm -rf`, `Remove-Item -Recurse`, `git reset --hard`, `git push`, system/registry edits, untrusted script downloads), or modifies authentication, authorization, permissions, firewall, sandbox, or security configuration.
   - **Windows `full-access` restriction**:
     - **NEVER automatically grant `sandbox="full-access"`** to tasks involving security-sensitive logic, credentials/auth/permissions, security configs, or risky system operations.
     - If any security factor or risk is detected, either:
       - Run Phase 3 with **`sandbox="read-only"`** so `gpt-6.1-sol` returns only minimal unified diffs for the sensitive hunks, which the **active Antigravity model** verifies and applies via `edit_file` / `write_file`, **OR**
       - Ask the **user directly for explicit confirmation** before permitting `sandbox="full-access"`.

### Phase 3 — Scoped Execution + Self-Test/Fix Loop (`gpt-6.1-sol` Executor, `ultra`)

Invoke `gpt-6.1-sol` via `call_mcp_tool` (`xingchi_gpt` / `xingchi_ask`), or fall back to [xingchi.py](../xingchi-api/scripts/xingchi.py) via `run_command` if MCP is unavailable or if the active session's cached MCP tool schema lacks `sandbox`, `reasoning_effort="ultra"`, or `response_mode`.

- **Default reasoning effort (`ultra`) & role overrides:** Always pass `reasoning_effort="ultra"` (CLI `--effort ultra`) by default for every `gpt-6.1-sol` call (`xingchi_ask`, `xingchi_review`, and `xingchi.py`), unless the user explicitly asks for another level (`low`, `medium`, `high`, `xhigh`, or `max`). Optional env overrides `XINGCHI_PLAN_EFFORT`, `XINGCHI_EXEC_EFFORT`, and `XINGCHI_REVIEW_EFFORT` apply when `reasoning_effort` is omitted. Omit `timeout` to use the `300`s deep-reasoning per-attempt default; `overall_deadline` defaults to `540`s (strictly below MCP's `600`s cap).
- **Execution modes (subject to the Phase 2 Security Gate)**:
  - **Direct file execution (routine non-sensitive edits):** Pass `workdir="<repo_root>"`, `model="gpt-6.1-sol"`, `reasoning_effort="ultra"`, `response_mode="execute"`, `allowed_files=[...approved target paths...]`, `persist_session=True`, and on Windows `sandbox="full-access"` (or `"workspace-write"` on macOS/Linux; on Windows, native `workspace-write` fails with `access denied` unless Windows Sandbox ACLs were initialized).
  - **Patch-only mode (security-sensitive or cautious edits):** Pass `sandbox="read-only"`, `reasoning_effort="ultra"`, have `gpt-6.1-sol` return minimal unified diffs, then review and apply them with `edit_file` / `write_file`.
- **Single Cohesive Execute + Self-Test Loop & Session Reuse**: Instruct `gpt-6.1-sol` to implement all approved steps, run the Verification Commands itself inside `workdir`, and fix lint/type/test failures within the same run before returning. When `persist_session=True`, `_meta` returns `session_id` so any in-phase follow-up fix can pass `resume_session_id` without re-reading the entire repo; `_meta` also automatically includes `changed_files`, `out_of_scope_files`, `git_diff_stat`, and `full_output_path` (when output exceeded `max_output_chars` and was archived to `runs/`).
- **Prompt & Compact Output Guardrails**: Pass the approved detailed plan and instruct `gpt-6.1-sol`: *"Follow the approved plan strictly. Modify ONLY the listed files. Never read .env/secrets or run destructive git/system commands. Run the listed verification commands and fix failures before finishing. If any assumption or interface contradicts the plan, stop immediately instead of guessing. Do NOT paste full file contents or verbose logs."*
- **Connection Resilience & Error Classification**:
  - `xingchi.py` / `xingchi_mcp.py` automatically retries `transient_network_error` (disconnect, timeout, reset, incomplete stream, HTTP 429/5xx) up to 3 times with exponential backoff + jitter, fresh HTTPS connections, and `/v1/models` health ping — bounded by `overall_deadline` (`540`s).
  - **Dirty-workspace retry guard:** If a writable run (`full-access` / `workspace-write`) already modified any file before disconnecting, `xingchi.py` **stops automatic retry immediately** and returns `partial_writes_detected: true` with `partial_changed_files`. Do NOT count `transient_network_error` toward the 2-attempt logic-error limit. Inspect `partial_changed_files` / `git diff --stat` (and read only partially written files if needed) before dispatching a continuation prompt covering **only remaining work** (optionally passing `resume_session_id` if available). If `retries_exhausted: true` or `deadline_exceeded: true`, report the exact failure state and **ask the user whether to wait/retry `gpt-6.1-sol` or let the active Antigravity model finish the task.**
  - **`security_error`, `auth_error`, or `config_error`**: Stop immediately, report the exact error (`security_error`, `XINGCHI_API_KEY`, `client_not_allowed`, path/binary issue), and do not retry blindly.
  - **Logic / execution failure (`execution_error` or repeated failure)**: If `gpt-6.1-sol` hits an interface mismatch, fails verification twice on logic/code issues, or surfaces an unsettled design choice, **return control to the active Antigravity model** to inspect only the failing region, update the plan, and re-dispatch.

### Phase 4 — Independent XingChi Diff Review & Thin Antigravity Final Sign-Off

Keep diff review heavy on XingChi and final sign-off lightweight (yet directly verified) on Antigravity:

1. **Independent XingChi Diff Review (for non-trivial changes)**: Run `xingchi_review` (`workdir="<repo_root>"`, `reasoning_effort="ultra"`, `response_mode="review"`). **NEVER pass `resume_session_id` for review** — `xingchi_review` always runs in a fresh `--ephemeral` session for unbiased checking of bugs, regressions, edge cases, and security issues (`verdict`, `findings`, `summary`). If actionable bugs are found, send a compact fix dispatch to `gpt-6.1-sol` (or apply a 1–2 line fix directly).
2. **Thin Scope Check (Active Antigravity Model)**: Inspect `changed_files`, `out_of_scope_files`, and `git_diff_stat` from Phase 3 `_meta` (or run `git status --short` / `git diff --stat` if needed). Do **not** dump large full diffs into Antigravity's context; only `read_file` targeted hunks if security-sensitive, `out_of_scope_files` is non-empty, or flagged by `xingchi_review`.
3. **Final Verification Sign-Off**: Run a concise final verification command (using quiet/summary flags where available so stdout stays short) after the last edit so Antigravity directly observes the passing result.
4. **Concise Summary**: Report only directly observed file paths, changes, review results, and verification outputs.
