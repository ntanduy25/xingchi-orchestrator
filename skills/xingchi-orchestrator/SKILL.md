---
name: xingchi-orchestrator
description: >-
  Orchestrate multi-step coding tasks by pairing the currently active primary
  model in Antigravity (Planner, Security Gatekeeper & Verifier) with
  gpt-6.1-sol via XingChi (Executor). Trigger when the user asks Antigravity's
  active model to analyze, plan, and delegate file edits or implementation to
  gpt-6.1-sol (XingChi), or invokes /xingchi-orchestrator.
---

# XingChi Orchestrator (`Active Antigravity Model` + `gpt-6.1-sol Executor`)

Replicates Antigravity's **Orchestrator** workflow: the **currently selected primary model in Antigravity** (model chủ của phiên làm việc hiện tại) acts as Architect, Security Gatekeeper, Diff Reviewer, and Final Verifier, while **`gpt-6.1-sol`** (via MCP `xingchi_ask` / CLI `xingchi.py`) serves as the default Executor with default reasoning effort **`ultra`**.

## Role Split

- **Planner, Security Gatekeeper & Verifier (Active Antigravity Model)**: Explores the codebase read-only, resolves ambiguities, drafts a **detailed, execution-ready implementation plan**, enforces the mandatory Security Gate before any dispatch, handles connection recovery and logic re-planning, reviews diffs, and runs final verification.
- **Executor (`gpt-6.1-sol` via XingChi)**: Implements scoped edits or generates patches strictly following the detailed plan, running at **`reasoning_effort="ultra"`** (`--effort ultra`) by default unless explicitly overridden by the user.

## Workflow

### Phase 1 — Read-Only Analysis & Detailed Planning (Active Antigravity Model)

1. Explore all relevant files, symbols, call sites, types/interfaces, existing helpers, and tests first (`rg`, `read_file`). Do not modify files yet.
2. **If the request is purely a question or explanation** requiring no edits, answer directly (or consult `xingchi_ask` in `read-only` mode with `reasoning_effort="ultra"` after passing the Security Gate) and skip Phases 2–3.
3. **If requirements or architectural choices are ambiguous**, clarify with the user before drafting the execution plan so `gpt-6.1-sol` never guesses.
4. **Draft a detailed, execution-ready implementation plan** before invoking `gpt-6.1-sol` (never send a vague summary):
   - **Objective & Out of Scope**: exact goal, verified assumptions, and explicit files/directories/behaviors `gpt-6.1-sol` must **not** modify.
   - **Target Files & Symbol Map**: exact paths to create or modify and the specific functions, classes, interfaces, or config keys involved in each file.
   - **Step-by-Step Implementation Specification** (ordered by dependency):
     - Concrete steps (`Step 1`, `Step 2`, ...) showing which file(s) and symbol(s) each step changes.
     - Exact function/method signatures, input/output contracts, state/data flow, error handling, edge cases, and existing repo helpers/patterns to reuse.
     - Explicit invariants to preserve (backward compatibility, public APIs, unrelated comments/behavior).
   - **Dispatch Granularity**: decide whether to send all steps in one scoped dispatch or split into sequential dispatches (verifying Step N's diff before dispatching Step N+1 for complex multi-file work).
   - **Re-plan Triggers**: concrete conditions (e.g., missing symbol, interface mismatch, broken test assumption, unexpected side effect) requiring `gpt-6.1-sol` to stop and return control to the active Antigravity model rather than improvising.
   - **Verification Plan**: exact build, lint, typecheck, and test commands (plus expected assertions/outcomes) to run after execution.
5. Share a concise summary of the detailed plan with the user (and ask for confirmation first if the change is high-risk, breaking, or involves major architectural decisions).

### Mandatory Security Gate (Before Every Phase 2 Dispatch)

Before sending ANY prompt, code snippet, command, or file-edit task to `gpt-6.1-sol` (`api.xingchiapi.com`), the **active Antigravity model** must inspect and verify the payload and planned actions:

1. **Sensitive data leakage check**:
   - Ensure no secrets or private internal data are pasted into the prompt or exposed to `gpt-6.1-sol`: `XINGCHI_API_KEY`, `.env` / `.env.*`, API keys, bearer/OAuth/JWT tokens, credentials, private keys (`*.pem`, `*.key`), or sensitive internal data.
   - Explicitly forbid `gpt-6.1-sol` from reading `.env`, credential stores, or printing secret environment variables.
2. **Risky system operation check**:
   - Check whether the task touches files outside the repository, deletes/overwrites critical files, runs dangerous shell commands (e.g., `rm -rf`, `Remove-Item -Recurse`, `git reset --hard`, `git push`, system/registry edits, untrusted script downloads), or modifies authentication, authorization, permissions, firewall, sandbox, or security configuration.
3. **Windows `full-access` restriction**:
   - **NEVER automatically grant `sandbox="full-access"`** to tasks involving security-sensitive logic, credentials/auth/permissions, security configs, or risky system operations.
   - If any security factor or risk is detected, either:
     - Run with **`sandbox="read-only"`** so `gpt-6.1-sol` only returns a proposed patch/diff, which the **active Antigravity model** verifies and applies itself via `edit_file` / `write_file`, **OR**
     - Ask the **user directly for explicit confirmation** before permitting `sandbox="full-access"`.

### Phase 2 — Scoped Dispatch & Connection Resilience (Executor)

Invoke `gpt-6.1-sol` via `call_mcp_tool` (`xingchi_gpt` / `xingchi_ask`), or fall back to [xingchi.py](../xingchi-api/scripts/xingchi.py) via `run_command` if MCP is unavailable or if the active session's cached MCP tool schema lacks `sandbox` or `reasoning_effort="ultra"`.

- **Default reasoning effort (`ultra`):** Always pass `reasoning_effort="ultra"` (CLI `--effort ultra`) by default for every `gpt-6.1-sol` invocation under `/xingchi-orchestrator` (`xingchi_ask`, `xingchi_review`, and `xingchi.py`), unless the user explicitly asks for another level (`low`, `medium`, `high`, `xhigh`, or `max`). Omit `timeout` to use the `300`s deep-reasoning per-attempt default (or set `timeout` up to `600`s for heavy multi-file tasks).
- **Execution modes (subject to the Security Gate above)**:
  - **Direct file execution (routine non-sensitive edits):** Pass `workdir="<repo_root>"`, `model="gpt-6.1-sol"`, `reasoning_effort="ultra"`, and on Windows `sandbox="full-access"` (or `"workspace-write"` on macOS/Linux; on Windows, native `workspace-write` fails with `access denied` unless Windows Sandbox ACLs were initialized).
  - **Patch-only mode (security-sensitive or cautious edits):** Pass `sandbox="read-only"` and `reasoning_effort="ultra"`, have `gpt-6.1-sol` return exact diffs/code, then review and apply them with `edit_file` / `write_file`.
- **Prompt guardrails**: Every dispatch must pass the **full detailed Phase 1 specification** (exact target files/symbols, step-by-step changes, signatures, edge cases, invariants, repo conventions, and verification checks — never a high-level one-liner) and instruct `gpt-6.1-sol`: *"Follow the exact step-by-step plan. Modify ONLY the listed files. Never read .env/secrets or run destructive git/system commands. If any assumption, file path, or interface does not match the plan, stop immediately instead of guessing. Report modified files, checks run, and any blockers."*
- **Automatic retry & error classification**: `xingchi.py` / `xingchi_mcp.py` automatically retries `transient_network_error` (disconnect, timeout, reset, incomplete stream, HTTP 429/5xx) up to 3 times with exponential backoff + jitter, fresh HTTPS connections, and `/v1/models` health ping.

### Phase 3 — Connection Recovery vs. Logic Re-Planning

Distinguish `error_type` returned by `xingchi_mcp.py` / `xingchi.py` before deciding the next action:

1. **`transient_network_error` (Connection loss / timeout / 429 / 5xx)**:
   - **Do NOT count `transient_network_error` toward the 2-attempt logic-error re-plan limit.**
   - **Safe Idempotent Resume (especially for `full-access` / `workspace-write`):** Whenever a mid-run disconnect occurs during a writable session, **before calling `gpt-6.1-sol` again**, the active Antigravity model MUST inspect `git status`, `git diff`, and/or `read_file` on the target files to determine what was already written vs. what is partial/incomplete, then send a continuation prompt covering **only the remaining work** so existing changes are not corrupted or blindly overwritten.
   - **Exhausted retries fallback (`retries_exhausted: true`):** If automatic retries are exhausted and XingChi remains unreachable, report the exact failure state (including any partial file changes already on disk) to the user and **ask whether the user wants to wait and retry `gpt-6.1-sol` or let the active Antigravity model temporarily take over and finish the task.**
2. **`auth_error` or `config_error`**:
   - Stop immediately, report the exact error (`XINGCHI_API_KEY`, `client_not_allowed`, path/binary issue), and do not retry blindly.
3. **Logic / execution failure (`execution_error` or unexpected output)**:
   - If `gpt-6.1-sol` hits an interface mismatch, fails verification twice on logic/code issues, or surfaces an unsettled design choice, **return control to the active Antigravity model** to inspect `git diff`, repair the plan, and re-dispatch a clearer step.

### Phase 4 — Diff Review & Final Verification (Active Antigravity Model)

Never trust executor claims without inspecting the actual files and command results:

1. Inspect all changes (`git status`, `git diff`, and `read_file` on modified regions). Optionally run `xingchi_review` (defaulting to `reasoning_effort="ultra"` unless overridden) for an extra review pass on larger changes.
2. Run actual build, lint, or test commands after the final edit.
3. If verification fails, loop back to Phase 3 (or apply a small verified fix directly).
4. Summarize only directly observed file paths, changes, and verification outputs.
