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

SERVER_INFO = {"name": "xingchi-gpt", "version": "1.2.0"}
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
    "maximum": 600,
    "description": (
        f"Per-attempt timeout in seconds (default: {xingchi.DEFAULT_ATTEMPT_TIMEOUT}, "
        f"or {xingchi.DEFAULT_DEEP_ATTEMPT_TIMEOUT} for max/ultra)."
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
            "Automatically retries transient network/gateway errors with exponential backoff."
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
                "max_retries": _MAX_RETRIES_PROP,
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "xingchi_review",
        "description": (
            "Run a non-interactive Git code review with gpt-6.1-sol on XingChi. "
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
                "timeout": _TIMEOUT_PROP,
                "max_retries": _MAX_RETRIES_PROP,
            },
            "required": ["workdir"],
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
) -> Dict[str, Any]:
    """Build a structured JSON error payload so orchestrators distinguish error classes."""
    if error_type == "transient_network_error":
        if sandbox in ("workspace-write", "full-access"):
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

    return _tool_result(
        json.dumps(
            {
                "ok": False,
                "error_type": error_type,
                "retryable": retryable,
                "retries_exhausted": retries_exhausted,
                "model": model,
                "attempts": attempts,
                "message": message,
                "hint": hint,
                "attempt_history": attempt_history or [],
            },
            indent=2,
            ensure_ascii=False,
        ),
        is_error=True,
    )


def _format_codex_result(res: Dict[str, Any], *, sandbox: Optional[str] = None) -> Dict[str, Any]:
    """Convert a run_codex_ask / run_codex_review dict into an MCP tool result."""
    if res.get("ok"):
        return _tool_result(res.get("output") or "(empty response)")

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
    args: Dict[str, Any], model: str
) -> Tuple[Optional[str], Optional[int], Optional[int], Optional[Dict[str, Any]]]:
    """Validate optional reasoning_effort, timeout, and max_retries MCP arguments."""
    raw_effort = args.get("reasoning_effort")
    effort: Optional[str] = None
    if raw_effort is not None:
        if not isinstance(raw_effort, str):
            return None, None, None, _format_failure_payload(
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
            return None, None, None, _format_failure_payload(
                model=model,
                error_type=exc.error_type,
                retryable=False,
                attempts=1,
                retries_exhausted=False,
                message=str(exc),
            )

    timeout, err = _parse_int_bound(args, "timeout", 10, 600, model)
    if err is not None:
        return None, None, None, err
    max_retries, err = _parse_int_bound(args, "max_retries", 0, 5, model)
    if err is not None:
        return None, None, None, err
    return effort, timeout, max_retries, None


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
        effort, timeout, max_retries, err_payload = _parse_exec_options(args, chosen_model)
        if err_payload is not None:
            return err_payload
        res = xingchi.run_codex_ask(
            prompt,
            model=args.get("model"),
            workdir=args.get("workdir"),
            sandbox=sandbox,
            reasoning_effort=effort,
            images=args.get("images"),
            web_search=bool(args.get("web_search", True)),
            timeout=timeout,
            max_retries=max_retries,
        )
        return _format_codex_result(res, sandbox=sandbox)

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
        effort, timeout, max_retries, err_payload = _parse_exec_options(args, chosen_model)
        if err_payload is not None:
            return err_payload
        base = args.get("base")
        commit = args.get("commit")
        res = xingchi.run_codex_review(
            workdir=workdir,
            prompt=args.get("prompt"),
            model=args.get("model"),
            reasoning_effort=effort,
            uncommitted=not (base or commit),
            base=base,
            commit=commit,
            timeout=timeout,
            max_retries=max_retries,
        )
        return _format_codex_result(res, sandbox="read-only")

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
