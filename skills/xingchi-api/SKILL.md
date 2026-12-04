---
name: xingchi-api
description: Use gpt-6.1-sol via the XingChi API gateway (https://api.xingchiapi.com/v1) inside Antigravity. Activate when the user asks to query, consult, get a second opinion from, or review code with gpt-6.1-sol or XingChi, or list XingChi models.
---

# XingChi API (`gpt-6.1-sol`) Skill

Use this skill to invoke `gpt-6.1-sol` (or inspect available models) through the **XingChi API gateway** (`https://api.xingchiapi.com/v1`) via the bundled MCP server (`xingchi_gpt`) or CLI helper (`scripts/xingchi.py`).

## Prerequisites

- `XINGCHI_API_KEY` set in the environment or Windows User Environment Variables.
- Official Codex CLI (`codex`) installed (`api.xingchiapi.com` enforces the OpenAI Responses API and restricts access to approved coding clients such as Codex CLI).

Run a quick preflight check if needed:

```powershell
python "$HOME\.gemini\config\plugins\xingchi\skills\xingchi-api\scripts\xingchi.py" doctor
```

## Preferred Usage: MCP Tools (`xingchi_gpt`)

When the `xingchi` plugin's MCP server is active, prefer calling its MCP tools directly via `call_mcp_tool`:

- `xingchi_ask`: Send a prompt to `gpt-6.1-sol` (supports optional `workdir`, `sandbox` [`read-only` | `workspace-write` | `full-access`], `reasoning_effort` [`low` | `medium` | `high` | `xhigh` | `max` | `ultra`], `response_mode` [`text` | `plan` | `execute` | `review`], `persist_session`, `resume_session_id`, `allowed_files`, `web_search`, `images`, `timeout` [10–1500s; defaults to 120s, or 900s for `max`/`ultra`], `overall_deadline` [30–1740s; defaults to 1680s], `max_output_chars` [defaults to 12000], and `max_retries`).
- `xingchi_batch`: Run 1–12 independent XingChi agents in parallel (`max_concurrency` 1–8, default 4) for multi-module exploration, disjoint writable implementation (enforces strictly non-overlapping `allowed_files`), or multi-angle independent reviews, with optional post-batch `verify_commands`.
- `xingchi_review`: Review uncommitted changes, a branch diff (`base`), or a commit (`commit`) in a Git repository (also supports `reasoning_effort`, `response_mode` [`text` | `review`], `timeout`, `overall_deadline`, `max_output_chars`, and `max_retries`).
- `xingchi_models`: List available models from `GET /v1/models`.

Note on resilience, hard safety & error classification:

- Hard Security Gate in `xingchi.py`: scans prompts for secret patterns (returning `security_error` before dispatch) and blocks writable sandboxes on root/home/system/credential directories.
- Transient network/stream/rate-limit/5xx failures automatically retry (default up to 3 retries with exponential backoff + jitter + `/v1/models` reconnect ping), bounded by `overall_deadline` (`1680`s), automatically stepping `ultra` → `max` → `xhigh` after a clean timeout when `/v1/models` is healthy (`XINGCHI_TIMEOUT_FALLBACK_EFFORT`), and aborted immediately if a writable run already modified files (`partial_writes_detected: true`).
- MCP failures return structured JSON with `error_type` (`security_error`, `transient_network_error`, `auth_error`, `config_error`, or `execution_error`), `retryable`, `attempts`, and `retries_exhausted`.

## Fallback CLI Usage (`scripts/xingchi.py`)

If MCP tools are unavailable in a shell/CLI context, run `xingchi.py` directly:

```powershell
# List models
python "$HOME\.gemini\config\plugins\xingchi\skills\xingchi-api\scripts\xingchi.py" models

# Ask gpt-6.1-sol (read-only)
python "$HOME\.gemini\config\plugins\xingchi\skills\xingchi-api\scripts\xingchi.py" ask --prompt "Giải thích ngắn gọn ưu/nhược điểm của cách thiết kế này."

# Inspect current workspace read-only
python "$HOME\.gemini\config\plugins\xingchi\skills\xingchi-api\scripts\xingchi.py" ask --workdir "." --effort high --prompt "Review kiến trúc module auth và chỉ ra các edge case."

# Let gpt-6.1-sol edit files directly with schema, scope audit, and persisted session
python "$HOME\.gemini\config\plugins\xingchi\skills\xingchi-api\scripts\xingchi.py" ask --workdir "." --sandbox full-access --effort ultra --mode execute --persist-session --allow-file "src/auth.py" --prompt "Cập nhật hàm X trong file Y theo spec..."

# Resume a persisted coding session for follow-up fixes (never use --resume for review)
python "$HOME\.gemini\config\plugins\xingchi\skills\xingchi-api\scripts\xingchi.py" ask --workdir "." --sandbox full-access --effort ultra --resume "<session_id>" --prompt "Sửa lỗi test case còn lại..."

# Review uncommitted git changes (structured JSON)
python "$HOME\.gemini\config\plugins\xingchi\skills\xingchi-api\scripts\xingchi.py" review --workdir "." --effort ultra --mode review
```

## Guardrails

- Never hardcode or print `XINGCHI_API_KEY` in files, commands, or chat output.
- Do not bypass `api.xingchiapi.com`'s client restriction (`client_not_allowed`) with custom HTTP header spoofing; always use `xingchi.py` / `xingchi_gpt` which runs the official `codex` CLI with an isolated `CODEX_HOME`.
