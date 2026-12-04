#!/usr/bin/env python3
"""Zero-dependency stdio MCP server exposing XingChi (gpt-6.1-sol) tools."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import xingchi  # noqa: E402

SERVER_INFO = {"name": "xingchi-gpt", "version": "1.5.0"}
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}

_REASONING_EFFORT_PROP = {
    "type": "string",
    "enum": list(xingchi.VALID_REASONING_EFFORTS),
    "description": (
        "Optional reasoning effort level (low, medium, high, xhigh, max, ultra). "
        "Default to 'ultra' in /xingchi-orchestrator workflows unless overridden."
    ),
}
_TIMEOUT_PROP = {
    "type": "integer",
    "minimum": 10,
    "maximum": 1500,
    "description": (
        f"Per-attempt timeout in seconds (default: {xingchi.DEFAULT_ATTEMPT_TIMEOUT}, "
        f"or {xingchi.DEFAULT_DEEP_ATTEMPT_TIMEOUT} for max/ultra)."
    ),
}
_OVERALL_DEADLINE_PROP = {
    "type": "integer",
    "minimum": 30,
    "maximum": 1740,
    "description": (
        f"Cumulative deadline across retries in seconds (default: {xingchi.DEFAULT_OVERALL_DEADLINE}, "
        "bounded below MCP 1800s timeout)."
    ),
}
_MAX_OUTPUT_CHARS_PROP = {
    "type": "integer",
    "minimum": 0,
    "maximum": 100000,
    "description": (
        f"Archive full output and truncate above N chars (default: {xingchi.DEFAULT_MAX_OUTPUT_CHARS}, "
        "0 disables)."
    ),
}
_MAX_RETRIES_PROP = {
    "type": "integer",
    "minimum": 0,
    "maximum": 5,
    "description": f"Max automatic retries on transient_network_error (default: {xingchi.DEFAULT_MAX_RETRIES}).",
}

TOOLS = [
    {
        "name": "xingchi_ask",
        "description": (
            "Ask or delegate execution to gpt-6.1-sol via the XingChi API gateway "
            "(https://api.xingchiapi.com/v1) using the official Codex CLI Responses runtime. "
            "Enforces Security Gate prompt/workdir checks, dirty-workspace retry guard, and "
            "optional structured JSON schemas."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "The prompt or scoped execution instruction for gpt-6.1-sol.",
                },
                "model": {
                    "type": "string",
                    "description": "Model ID (defaults to gpt-6.1-sol).",
                    "default": "gpt-6.1-sol",
                },
                "workdir": {
                    "type": "string",
                    "description": "Optional workspace folder path for codebase inspection or edits.",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write", "full-access"],
                    "description": (
                        "Execution permission mode (default: read-only). Only use 'full-access' "
                        "after passing the Security Gate (never auto-grant for sensitive/security tasks)."
                    ),
                    "default": "read-only",
                },
                "reasoning_effort": _REASONING_EFFORT_PROP,
                "response_mode": {
                    "type": "string",
                    "enum": list(xingchi.VALID_RESPONSE_MODES),
                    "default": "text",
                    "description": (
                        "Output schema enforcement mode: 'text' (freeform), 'plan', 'execute', or 'review'."
                    ),
                },
                "persist_session": {
                    "type": "boolean",
                    "default": False,
                    "description": "Persist Codex session so follow-up fixes can pass resume_session_id.",
                },
                "resume_session_id": {
                    "type": "string",
                    "description": "Optional prior Codex session ID to resume (not for review).",
                },
                "allowed_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional approved relative/repo file paths for post-run scope audit.",
                },
                "web_search": {
                    "type": "boolean",
                    "description": "Enable live web search (default: true).",
                    "default": True,
                },
                "images": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional local image paths to attach.",
                },
                "timeout": _TIMEOUT_PROP,
                "overall_deadline": _OVERALL_DEADLINE_PROP,
                "max_output_chars": _MAX_OUTPUT_CHARS_PROP,
                "max_retries": _MAX_RETRIES_PROP,
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "xingchi_review",
        "description": (
            "Run an independent non-interactive Git code review with gpt-6.1-sol on XingChi. "
            "Defaults to reviewing uncommitted changes in workdir."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workdir": {
                    "type": "string",
                    "description": "Absolute path to the Git repository to review.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Optional custom review instructions.",
                },
                "base": {
                    "type": "string",
                    "description": "Optional base branch to diff against instead of uncommitted changes.",
                },
                "commit": {
                    "type": "string",
                    "description": "Optional commit SHA to review.",
                },
                "model": {
                    "type": "string",
                    "description": "Model ID (defaults to gpt-6.1-sol).",
                    "default": "gpt-6.1-sol",
                },
                "reasoning_effort": _REASONING_EFFORT_PROP,
                "response_mode": {
                    "type": "string",
                    "enum": ["text", "review"],
                    "default": "text",
                    "description": "Output schema enforcement mode: 'text' or structured 'review' JSON.",
                },
                "timeout": _TIMEOUT_PROP,
                "overall_deadline": _OVERALL_DEADLINE_PROP,
                "max_output_chars": _MAX_OUTPUT_CHARS_PROP,
                "max_retries": _MAX_RETRIES_PROP,
            },
            "required": ["workdir"],
        },
    },
    {
        "name": "xingchi_batch",
        "description": (
            "Run multiple independent XingChi (gpt-6.1-sol) agents in parallel (up to 8 concurrent "
            "workers) for multi-module exploration, disjoint writable implementation, or multi-angle "
            "independent diff reviews. Enforces strict disjoint allowed_files for parallel writable "
            "tasks, hard Security Gate checks, and optional post-batch verify_commands."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": xingchi.MAX_BATCH_TASKS,
                    "description": "Ordered list of independent tasks to run concurrently.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "Optional unique task identifier."},
                            "prompt": {"type": "string", "description": "Task prompt or scoped instruction."},
                            "model": {"type": "string", "description": "Optional per-task model override."},
                            "workdir": {"type": "string", "description": "Optional per-task workdir override."},
                            "sandbox": {
                                "type": "string",
                                "enum": ["read-only", "workspace-write", "full-access"],
                                "description": "Optional per-task sandbox override.",
                            },
                            "reasoning_effort": _REASONING_EFFORT_PROP,
                            "response_mode": {
                                "type": "string",
                                "enum": list(xingchi.VALID_RESPONSE_MODES),
                                "description": "Optional per-task response_mode override.",
                            },
                            "allowed_files": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    "Required and strictly disjoint across parallel writable tasks in the same workdir."
                                ),
                            },
                            "persist_session": {"type": "boolean", "default": False},
                            "resume_session_id": {"type": "string"},
                            "web_search": {"type": "boolean", "default": True},
                            "timeout": _TIMEOUT_PROP,
                        },
                        "required": ["prompt"],
                    },
                },
                "workdir": {
                    "type": "string",
                    "description": "Default workspace folder path for all tasks and post-batch verify_commands.",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write", "full-access"],
                    "default": "read-only",
                    "description": "Default sandbox mode for tasks (default: read-only).",
                },
                "model": {
                    "type": "string",
                    "default": "gpt-6.1-sol",
                    "description": "Default model ID (defaults to gpt-6.1-sol).",
                },
                "reasoning_effort": _REASONING_EFFORT_PROP,
                "response_mode": {
                    "type": "string",
                    "enum": list(xingchi.VALID_RESPONSE_MODES),
                    "default": "text",
                    "description": "Default output schema mode for tasks.",
                },
                "max_concurrency": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": xingchi.MAX_ALLOWED_CONCURRENCY,
                    "default": xingchi.DEFAULT_MAX_CONCURRENCY,
                    "description": (
                        f"Max concurrent XingChi agents (1..{xingchi.MAX_ALLOWED_CONCURRENCY}, "
                        f"default: {xingchi.DEFAULT_MAX_CONCURRENCY})."
                    ),
                },
                "verify_commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional post-batch build/lint/test commands run automatically in workdir "
                        "after all tasks succeed (destructive commands blocked by Security Gate)."
                    ),
                },
                "overall_deadline": _OVERALL_DEADLINE_PROP,
                "max_output_chars": _MAX_OUTPUT_CHARS_PROP,
                "max_retries": _MAX_RETRIES_PROP,
            },
            "required": ["tasks"],
        },
    },
    {
        "name": "xingchi_models",
        "description": "List available models from the XingChi API catalog (GET /v1/models).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "search": {
                    "type": "string",
                    "description": "Optional case-insensitive filter on model ID or display name.",
                }
            },
        },
    },
]


def _read_message() -> Tuple[Optional[Dict[str, Any]], str]:
    """Read one JSON-RPC message (supports newline-delimited JSON or Content-Length framing)."""
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None, "newline"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = sys.stdin.buffer.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = sys.stdin.buffer.read(length)
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(stripped.decode("utf-8")), "newline"


def _write_message(msg: Dict[str, Any], mode: str) -> None:
    """Write one JSON-RPC response matching the incoming framing mode."""
    payload = json.dumps(msg, ensure_ascii=False)
    if mode == "lsp":
        raw = payload.encode("utf-8")
        sys.stdout.buffer.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
    else:
        sys.stdout.buffer.write((payload + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def _tool_result(text: str, is_error: bool = False) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _format_failure_payload(
    *,
    model: str,
    error_type: str,
    retryable: bool,
    attempts: int,
    retries_exhausted: bool,
    message: str,
    sandbox: Optional[str] = None,
    attempt_history: Optional[list] = None,
    partial_writes_detected: bool = False,
    partial_changed_files: Optional[list] = None,
    deadline_exceeded: bool = False,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a structured JSON error payload so orchestrators distinguish error classes."""
    if error_type == "security_error":
        hint = (
            "Blocked by hard Security Gate before dispatching to XingChi. "
            "Remove secret patterns from prompt or choose a safe repository workdir."
        )
    elif error_type == "transient_network_error":
        if partial_writes_detected:
            hint = (
                "Writable XingChi run modified file(s) before disconnecting, so automatic retry "
                "stopped safely. Inspect git status/diff and partial_changed_files, then resume "
                "with only remaining work (optionally passing session_id)."
            )
        elif sandbox in ("workspace-write", "full-access"):
            hint = (
                "Transient XingChi disconnect/timeout after retries. Inspect git status/diff "
                "and target files before re-dispatching remaining work; do NOT count this "
                "against the 2-attempt logic-error limit. Ask the user whether to retry or "
                "let the active Antigravity model continue."
            )
        else:
            hint = (
                "Transient XingChi disconnect/timeout after retries. Do NOT count this against "
                "the 2-attempt logic-error limit. Ask the user whether to wait/retry or let "
                "the active Antigravity model continue."
            )
    elif error_type == "auth_error":
        hint = "Check XINGCHI_API_KEY, balance/permissions, or client_not_allowed constraints."
    elif error_type == "config_error":
        hint = "Verify Codex CLI installation, workdir path, sandbox mode, and image paths."
    else:
        hint = "Non-transient execution failure; inspect prompt/code and consider re-planning."

    payload: Dict[str, Any] = {
        "ok": False,
        "error_type": error_type,
        "retryable": retryable,
        "retries_exhausted": retries_exhausted,
        "model": model,
        "attempts": attempts,
        "message": message,
        "hint": hint,
        "attempt_history": attempt_history or [],
    }
    if partial_writes_detected:
        payload["partial_writes_detected"] = True
        payload["partial_changed_files"] = partial_changed_files or []
    if deadline_exceeded:
        payload["deadline_exceeded"] = True
    if session_id:
        payload["session_id"] = session_id

    return _tool_result(
        json.dumps(payload, indent=2, ensure_ascii=False),
        is_error=True,
    )


def _build_compact_meta(
    res: Dict[str, Any], *, sandbox: Optional[str], include_session_id: bool
) -> Dict[str, Any]:
    """Extract only non-empty runtime metadata so Antigravity context stays compact."""
    meta: Dict[str, Any] = {}
    if include_session_id and res.get("session_id"):
        meta["session_id"] = res["session_id"]
    ws = res.get("workspace_changes")
    if isinstance(ws, dict) and sandbox in ("workspace-write", "full-access"):
        if ws.get("changed_files"):
            meta["changed_files"] = ws["changed_files"]
        if ws.get("out_of_scope_files"):
            meta["out_of_scope_files"] = ws["out_of_scope_files"]
        if ws.get("git_diff_stat"):
            meta["git_diff_stat"] = ws["git_diff_stat"]
    if res.get("effort_fallbacks"):
        meta["effort_fallbacks"] = res["effort_fallbacks"]
    if res.get("output_truncated"):
        meta["output_truncated"] = True
        if res.get("full_output_path"):
            meta["full_output_path"] = res["full_output_path"]
    return meta


def _format_codex_result(
    res: Dict[str, Any],
    *,
    sandbox: Optional[str] = None,
    response_mode: str = "text",
    include_session_id: bool = False,
) -> Dict[str, Any]:
    """Convert a run_codex_ask / run_codex_review dict into an MCP tool result."""
    if res.get("ok"):
        output = res.get("output") or "(empty response)"
        meta = _build_compact_meta(res, sandbox=sandbox, include_session_id=include_session_id)
        if meta:
            if response_mode != "text" and not res.get("output_truncated"):
                try:
                    parsed = json.loads(output)
                    if isinstance(parsed, dict):
                        parsed["_meta"] = meta
                        return _tool_result(json.dumps(parsed, ensure_ascii=False))
                except ValueError:
                    pass
            return _tool_result(output + "\n\n[xingchi_meta] " + json.dumps(meta, ensure_ascii=False))
        return _tool_result(output)

    message = (
        res.get("reason")
        or res.get("stderr")
        or res.get("output")
        or f"codex exited with code {res.get('returncode')}"
    )
    return _format_failure_payload(
        model=str(res.get("model") or xingchi.get_default_model()),
        error_type=str(res.get("error_type") or "execution_error"),
        retryable=bool(res.get("retryable")),
        attempts=int(res.get("attempts") or 1),
        retries_exhausted=bool(res.get("retries_exhausted")),
        message=str(message),
        sandbox=sandbox,
        attempt_history=res.get("attempt_history"),
        partial_writes_detected=bool(res.get("partial_writes_detected")),
        partial_changed_files=res.get("partial_changed_files"),
        deadline_exceeded=bool(res.get("deadline_exceeded")),
        session_id=res.get("session_id"),
    )


def _parse_int_bound(
    args: Dict[str, Any], key: str, minimum: int, maximum: int, model: str
) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """Parse an optional bounded integer MCP argument (rejecting booleans)."""
    raw = args.get(key)
    if raw is None:
        return None, None
    val = -1
    if not isinstance(raw, bool):
        try:
            val = int(raw)
        except (TypeError, ValueError):
            val = -1
    if isinstance(raw, bool) or val < minimum or val > maximum:
        return None, _format_failure_payload(
            model=model,
            error_type="config_error",
            retryable=False,
            attempts=1,
            retries_exhausted=False,
            message=f"Invalid {key} '{raw}'. Expected integer in {minimum}..{maximum}.",
        )
    return val, None


def _parse_exec_options(
    args: Dict[str, Any], model: str, *, allowed_modes: Tuple[str, ...]
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Validate common MCP execution parameters for ask and review."""
    raw_effort = args.get("reasoning_effort")
    effort: Optional[str] = None
    if raw_effort is not None:
        if not isinstance(raw_effort, str):
            return None, _format_failure_payload(
                model=model,
                error_type="config_error",
                retryable=False,
                attempts=1,
                retries_exhausted=False,
                message=f"Invalid reasoning_effort '{raw_effort}'.",
            )
        try:
            effort = xingchi.normalize_reasoning_effort(raw_effort)
        except xingchi.XingChiError as exc:
            return None, _format_failure_payload(
                model=model,
                error_type=exc.error_type,
                retryable=False,
                attempts=1,
                retries_exhausted=False,
                message=str(exc),
            )

    raw_mode = args.get("response_mode")
    if raw_mode is not None and not isinstance(raw_mode, str):
        return None, _format_failure_payload(
            model=model,
            error_type="config_error",
            retryable=False,
            attempts=1,
            retries_exhausted=False,
            message=f"Invalid response_mode '{raw_mode}'.",
        )
    try:
        response_mode = xingchi.normalize_response_mode(raw_mode, allowed=allowed_modes)
    except xingchi.XingChiError as exc:
        return None, _format_failure_payload(
            model=model,
            error_type=exc.error_type,
            retryable=False,
            attempts=1,
            retries_exhausted=False,
            message=str(exc),
        )

    timeout, err = _parse_int_bound(args, "timeout", 10, 1500, model)
    if err is not None:
        return None, err
    overall_deadline, err = _parse_int_bound(args, "overall_deadline", 30, 1740, model)
    if err is not None:
        return None, err
    max_output_chars, err = _parse_int_bound(args, "max_output_chars", 0, 100000, model)
    if err is not None:
        return None, err
    max_retries, err = _parse_int_bound(args, "max_retries", 0, 5, model)
    if err is not None:
        return None, err

    return {
        "effort": effort,
        "response_mode": response_mode,
        "timeout": timeout,
        "overall_deadline": overall_deadline,
        "max_output_chars": max_output_chars,
        "max_retries": max_retries,
    }, None


def _parse_ask_extra_args(
    args: Dict[str, Any], model: str
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Validate ask-specific session and allowed_files options."""
    raw_persist = args.get("persist_session", False)
    if not isinstance(raw_persist, bool):
        return None, _format_failure_payload(
            model=model,
            error_type="config_error",
            retryable=False,
            attempts=1,
            retries_exhausted=False,
            message="persist_session must be a boolean.",
        )

    raw_resume = args.get("resume_session_id")
    resume_id: Optional[str] = None
    if raw_resume is not None:
        if not isinstance(raw_resume, str) or not raw_resume.strip():
            return None, _format_failure_payload(
                model=model,
                error_type="config_error",
                retryable=False,
                attempts=1,
                retries_exhausted=False,
                message="resume_session_id must be a non-empty string.",
            )
        resume_id = raw_resume.strip()

    raw_allowed = args.get("allowed_files")
    allowed_files: Optional[list] = None
    if raw_allowed is not None:
        if not isinstance(raw_allowed, list) or not all(
            isinstance(x, str) and x.strip() for x in raw_allowed
        ):
            return None, _format_failure_payload(
                model=model,
                error_type="config_error",
                retryable=False,
                attempts=1,
                retries_exhausted=False,
                message="allowed_files must be an array of non-empty strings.",
            )
        allowed_files = [x.strip() for x in raw_allowed]

    return {
        "persist_session": raw_persist,
        "resume_session_id": resume_id,
        "allowed_files": allowed_files,
    }, None


def _format_batch_result(
    res: Dict[str, Any], *, max_output_chars: Optional[int] = None
) -> Dict[str, Any]:
    """Format a run_codex_batch result compactly and archive oversized batch payloads."""
    compact_items = []
    for item in res.get("results") or []:
        entry: Dict[str, Any] = {
            "id": item.get("id"),
            "ok": bool(item.get("ok")),
            "attempts": item.get("attempts", 1),
        }
        if item.get("elapsed_s") is not None:
            entry["elapsed_s"] = item["elapsed_s"]
        if item.get("session_id"):
            entry["session_id"] = item["session_id"]
        if item.get("ok"):
            raw_out = item.get("output") or ""
            mode = item.get("response_mode") or "text"
            if mode != "text" and not item.get("output_truncated"):
                try:
                    entry["output"] = json.loads(raw_out)
                except ValueError:
                    entry["output"] = raw_out
            else:
                entry["output"] = raw_out
            if item.get("output_truncated") and item.get("full_output_path"):
                entry["full_output_path"] = item["full_output_path"]
        else:
            entry["error_type"] = item.get("error_type") or "execution_error"
            entry["reason"] = item.get("reason") or "Task failed."
            if item.get("partial_writes_detected"):
                entry["partial_writes_detected"] = True
                entry["partial_changed_files"] = item.get("partial_changed_files") or []
            if item.get("deadline_exceeded"):
                entry["deadline_exceeded"] = True
        if item.get("skipped"):
            entry["skipped"] = True
        if item.get("stop_reason"):
            entry["stop_reason"] = item["stop_reason"]
        if item.get("effort_fallbacks"):
            entry["effort_fallbacks"] = item["effort_fallbacks"]
        compact_items.append(entry)

    payload: Dict[str, Any] = {
        "ok": bool(res.get("ok")),
        "total_tasks": res.get("total_tasks", len(compact_items)),
        "succeeded_tasks": res.get("succeeded_tasks", 0),
        "failed_tasks": res.get("failed_tasks", 0),
        "skipped_tasks": res.get("skipped_tasks", 0),
        "max_concurrency": res.get("max_concurrency", 1),
        "elapsed_s": res.get("elapsed_s", 0.0),
        "all_checks_passed": bool(res.get("all_checks_passed", True)),
        "results": compact_items,
    }
    if res.get("stop_reason"):
        payload["stop_reason"] = res["stop_reason"]
    if res.get("verification_results"):
        payload["verification_results"] = res["verification_results"]
    if res.get("verification_skipped_reason"):
        payload["verification_skipped_reason"] = res["verification_skipped_reason"]
    if res.get("out_of_scope_files"):
        payload["out_of_scope_files"] = res["out_of_scope_files"]
    if res.get("workspace_changes"):
        ws_compact: Dict[str, Any] = {}
        for wd, info in res["workspace_changes"].items():
            ws_entry: Dict[str, Any] = {}
            if info.get("changed_files"):
                ws_entry["changed_files"] = info["changed_files"]
            if info.get("out_of_scope_files"):
                ws_entry["out_of_scope_files"] = info["out_of_scope_files"]
            if info.get("git_diff_stat"):
                ws_entry["git_diff_stat"] = info["git_diff_stat"]
            if ws_entry:
                ws_compact[wd] = ws_entry
        if ws_compact:
            payload["workspace_changes"] = ws_compact

    serialized = json.dumps(payload, ensure_ascii=False)
    cap = xingchi.resolve_max_output_chars(max_output_chars)
    if cap > 0 and len(serialized) > cap:
        codex_home = xingchi.ensure_codex_home()
        _, truncated, archive_path = xingchi.truncate_and_archive_output(
            serialized, codex_home=codex_home, max_chars=cap
        )
        if truncated and archive_path:
            summary_payload = {
                "ok": payload["ok"],
                "total_tasks": payload["total_tasks"],
                "succeeded_tasks": payload["succeeded_tasks"],
                "failed_tasks": payload["failed_tasks"],
                "max_concurrency": payload["max_concurrency"],
                "elapsed_s": payload["elapsed_s"],
                "all_checks_passed": payload["all_checks_passed"],
                "out_of_scope_files": payload.get("out_of_scope_files", []),
                "verification_results": payload.get("verification_results", []),
                "output_truncated": True,
                "full_output_path": archive_path,
                "task_statuses": [
                    {
                        "id": x["id"],
                        "ok": x["ok"],
                        "error_type": x.get("error_type"),
                        "reason": x.get("reason"),
                    }
                    for x in compact_items
                ],
            }
            return _tool_result(
                json.dumps(summary_payload, ensure_ascii=False),
                is_error=not payload["ok"],
            )

    return _tool_result(serialized, is_error=not payload["ok"])


def _handle_tool_call(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if name == "xingchi_models":
        items = xingchi.fetch_models(search=args.get("search"))
        return _tool_result(json.dumps(items, indent=2, ensure_ascii=False))

    if name == "xingchi_ask":
        chosen_model = str(args.get("model") or xingchi.get_default_model())
        prompt = str(args.get("prompt", "")).strip()
        if not prompt:
            return _format_failure_payload(
                model=chosen_model,
                error_type="config_error",
                retryable=False,
                attempts=1,
                retries_exhausted=False,
                message="prompt is required.",
            )
        sandbox = str(args.get("sandbox", "read-only"))
        if sandbox not in {"read-only", "workspace-write", "full-access"}:
            return _format_failure_payload(
                model=chosen_model,
                error_type="config_error",
                retryable=False,
                attempts=1,
                retries_exhausted=False,
                message=f"Invalid sandbox '{sandbox}'.",
            )
        opts, err_payload = _parse_exec_options(
            args, chosen_model, allowed_modes=xingchi.VALID_RESPONSE_MODES
        )
        if err_payload is not None or opts is None:
            return err_payload  # type: ignore[return-value]
        extras, err_payload = _parse_ask_extra_args(args, chosen_model)
        if err_payload is not None or extras is None:
            return err_payload  # type: ignore[return-value]

        res = xingchi.run_codex_ask(
            prompt,
            model=args.get("model"),
            workdir=args.get("workdir"),
            sandbox=sandbox,
            reasoning_effort=opts["effort"],
            response_mode=opts["response_mode"],
            persist_session=extras["persist_session"],
            resume_session_id=extras["resume_session_id"],
            allowed_files=extras["allowed_files"],
            images=args.get("images"),
            web_search=bool(args.get("web_search", True)),
            timeout=opts["timeout"],
            overall_deadline=opts["overall_deadline"],
            max_output_chars=opts["max_output_chars"],
            max_retries=opts["max_retries"],
        )
        return _format_codex_result(
            res,
            sandbox=sandbox,
            response_mode=opts["response_mode"],
            include_session_id=bool(extras["persist_session"] or extras["resume_session_id"]),
        )

    if name == "xingchi_review":
        chosen_model = str(args.get("model") or xingchi.get_default_model())
        workdir = str(args.get("workdir", "")).strip()
        if not workdir:
            return _format_failure_payload(
                model=chosen_model,
                error_type="config_error",
                retryable=False,
                attempts=1,
                retries_exhausted=False,
                message="workdir is required.",
            )
        opts, err_payload = _parse_exec_options(args, chosen_model, allowed_modes=("text", "review"))
        if err_payload is not None or opts is None:
            return err_payload  # type: ignore[return-value]
        base = args.get("base")
        commit = args.get("commit")
        res = xingchi.run_codex_review(
            workdir=workdir,
            prompt=args.get("prompt"),
            model=args.get("model"),
            reasoning_effort=opts["effort"],
            response_mode=opts["response_mode"],
            uncommitted=not (base or commit),
            base=base,
            commit=commit,
            timeout=opts["timeout"],
            overall_deadline=opts["overall_deadline"],
            max_output_chars=opts["max_output_chars"],
            max_retries=opts["max_retries"],
        )
        return _format_codex_result(
            res,
            sandbox="read-only",
            response_mode=opts["response_mode"],
            include_session_id=False,
        )

    if name == "xingchi_batch":
        chosen_model = str(args.get("model") or xingchi.get_default_model())
        raw_tasks = args.get("tasks")
        if not isinstance(raw_tasks, list) or not raw_tasks:
            return _format_failure_payload(
                model=chosen_model,
                error_type="config_error",
                retryable=False,
                attempts=1,
                retries_exhausted=False,
                message="tasks must be a non-empty array of task objects.",
            )
        sandbox = str(args.get("sandbox", "read-only"))
        if sandbox not in {"read-only", "workspace-write", "full-access"}:
            return _format_failure_payload(
                model=chosen_model,
                error_type="config_error",
                retryable=False,
                attempts=1,
                retries_exhausted=False,
                message=f"Invalid sandbox '{sandbox}'.",
            )
        opts, err_payload = _parse_exec_options(
            args, chosen_model, allowed_modes=xingchi.VALID_RESPONSE_MODES
        )
        if err_payload is not None or opts is None:
            return err_payload  # type: ignore[return-value]
        max_concurrency, err_payload = _parse_int_bound(
            args, "max_concurrency", 1, xingchi.MAX_ALLOWED_CONCURRENCY, chosen_model
        )
        if err_payload is not None:
            return err_payload
        raw_verify = args.get("verify_commands")
        verify_commands: Optional[list] = None
        if raw_verify is not None:
            if not isinstance(raw_verify, list) or not all(
                isinstance(c, str) and c.strip() for c in raw_verify
            ):
                return _format_failure_payload(
                    model=chosen_model,
                    error_type="config_error",
                    retryable=False,
                    attempts=1,
                    retries_exhausted=False,
                    message="verify_commands must be an array of non-empty command strings.",
                )
            verify_commands = [c.strip() for c in raw_verify]

        res = xingchi.run_codex_batch(
            raw_tasks,
            model=args.get("model"),
            workdir=args.get("workdir"),
            sandbox=sandbox,
            reasoning_effort=opts["effort"],
            response_mode=opts["response_mode"],
            max_concurrency=max_concurrency,
            overall_deadline=opts["overall_deadline"],
            max_output_chars=opts["max_output_chars"],
            max_retries=opts["max_retries"],
            verify_commands=verify_commands,
        )
        return _format_batch_result(res, max_output_chars=opts["max_output_chars"])

    return _format_failure_payload(
        model=xingchi.get_default_model(),
        error_type="config_error",
        retryable=False,
        attempts=1,
        retries_exhausted=False,
        message=f"Unknown tool: {name}",
    )


def handle_request(req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Handle one JSON-RPC request and return a response dict (or None for notifications)."""
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    if req_id is None:
        return None

    try:
        if method == "initialize":
            client_proto = str(params.get("protocolVersion", "2024-11-05"))
            proto = client_proto if client_proto in SUPPORTED_PROTOCOL_VERSIONS else "2024-11-05"
            result = {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            tool_name = str(params.get("name", ""))
            tool_args = params.get("arguments") or {}
            result = _handle_tool_call(tool_name, tool_args)
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except xingchi.XingChiError as exc:
        if method == "tools/call":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": _format_failure_payload(
                    model=xingchi.get_default_model(),
                    error_type=exc.error_type,
                    retryable=exc.retryable,
                    attempts=exc.attempts,
                    retries_exhausted=exc.retries_exhausted,
                    message=str(exc),
                    attempt_history=exc.attempt_history,
                ),
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32603, "message": f"[{exc.error_type}] {exc}"},
        }
    except Exception as exc:
        if method == "tools/call":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": _format_failure_payload(
                    model=xingchi.get_default_model(),
                    error_type="execution_error",
                    retryable=False,
                    attempts=1,
                    retries_exhausted=False,
                    message=str(exc),
                ),
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32603, "message": str(exc)},
        }


def main() -> int:
    while True:
        try:
            msg, mode = _read_message()
        except Exception as exc:
            sys.stderr.write(f"xingchi_mcp read error: {exc}\n")
            return 1
        if msg is None:
            return 0
        resp = handle_request(msg)
        if resp is not None:
            _write_message(resp, mode)


if __name__ == "__main__":
    raise SystemExit(main())
