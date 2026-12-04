#!/usr/bin/env python3
"""Helper CLI and shared runtime for the XingChi Antigravity plugin.

Uses the official Codex CLI (`codex exec`) with an isolated CODEX_HOME so
requests to https://api.xingchiapi.com/v1 comply with the provider's Responses
API and client allowlist without modifying the user's primary ~/.codex setup.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import random
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_BASE_URL = "https://api.xingchiapi.com/v1"
DEFAULT_MODEL = "gpt-6.1-sol"
ACTOR_HEADER_VALUE = "local-image-extension"

DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_DELAY = 1.5
DEFAULT_MAX_DELAY = 20.0
DEFAULT_ATTEMPT_TIMEOUT = 120
DEFAULT_DEEP_ATTEMPT_TIMEOUT = 900
DEFAULT_OVERALL_DEADLINE = 1680
DEFAULT_MAX_OUTPUT_CHARS = 12000
DEFAULT_MAX_CONCURRENCY = 4
MAX_ALLOWED_CONCURRENCY = 8
MAX_BATCH_TASKS = 12
DEFAULT_BATCH_STAGGER = 0.2
DEFAULT_VERIFY_CMD_TIMEOUT = 120
DEFAULT_TIMEOUT_FALLBACK_CHAIN: Dict[str, str] = {
    "ultra": "max",
    "max": "xhigh",
}
VALID_REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
DEEP_REASONING_EFFORTS = {"max", "ultra"}
VALID_RESPONSE_MODES = ("text", "plan", "execute", "review")
ROLE_EFFORT_ENV_VARS = {
    "plan": "XINGCHI_PLAN_EFFORT",
    "execute": "XINGCHI_EXEC_EFFORT",
    "review": "XINGCHI_REVIEW_EFFORT",
}

_CODEX_HOME_LOCK = threading.Lock()
_SESSION_ID_RE = re.compile(r"^\s*session id:\s*([0-9a-fA-F-]{8,})\s*$", re.MULTILINE | re.IGNORECASE)
_VALID_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,127}$")
_DANGEROUS_CMD_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("rm_rf", re.compile(r"(?i)\brm\s+-[a-z]*[rf][a-z]*\b")),
    ("powershell_recurse_delete", re.compile(r"(?i)\bremove-item\b[^\n]*-recurse\b")),
    ("git_reset_hard", re.compile(r"(?i)\bgit\s+reset\s+--hard\b")),
    ("git_push", re.compile(r"(?i)\bgit\s+push\b")),
    ("git_clean_fd", re.compile(r"(?i)\bgit\s+clean\s+-[a-z]*[fd][a-z]*\b")),
    ("win_force_delete", re.compile(r"(?i)\b(?:del\s+/f|rd\s+/s|rmdir\s+/s|format\s+[a-z]:)\b")),
    ("system_admin_cmd", re.compile(r"(?i)\b(?:shutdown|reg\s+delete)\b")),
    ("pipe_to_shell", re.compile(r"(?i)\b(?:curl|wget|irm|iwr)\b[^\n|]*\|\s*(?:sh|bash|pwsh|powershell|iex)\b")),
)

TRANSIENT_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}

_AUTH_ERROR_RE = re.compile(
    r"(client_not_allowed|invalid_api_key|incorrect api key|authentication|"
    r"unauthorized|forbidden|\b401\b|\b403\b|insufficient_quota|permission_error)",
    re.IGNORECASE,
)
_TRANSIENT_ERROR_RE = re.compile(
    r"(timed out|timeout|stream disconnected|disconnected before completion|"
    r"connection reset|connection refused|connection aborted|broken pipe|"
    r"unexpected eof|eof occurred|remote end closed|network error|"
    r"temporary failure in name resolution|name or service not known|"
    r"getaddrinfo failed|nodename nor servname|ssl:.*eof|tlsv1 alert|"
    r"error sending request|transport error|reconnecting|"
    r"too many requests|rate limit|server_error|bad gateway|service unavailable|"
    r"gateway timeout|\b(?:408|425|429|500|502|503|504|520|521|522|523|524)\b)",
    re.IGNORECASE,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


class XingChiError(RuntimeError):
    """Structured error carrying classification metadata for callers/MCP."""

    def __init__(
        self,
        message: str,
        *,
        error_type: str = "execution_error",
        retryable: bool = False,
        attempts: int = 1,
        retries_exhausted: bool = False,
        attempt_history: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.retryable = retryable
        self.attempts = attempts
        self.retries_exhausted = retries_exhausted
        self.attempt_history = attempt_history or []

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": False,
            "error_type": self.error_type,
            "retryable": self.retryable,
            "attempts": self.attempts,
            "retries_exhausted": self.retries_exhausted,
            "message": str(self),
            "attempt_history": self.attempt_history,
        }


def get_base_url() -> str:
    """Return the configured XingChi base URL (without trailing slash)."""
    return os.environ.get("XINGCHI_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")


def get_default_model() -> str:
    """Return the default model ID for XingChi requests."""
    return os.environ.get("XINGCHI_DEFAULT_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL


def normalize_reasoning_effort(reasoning_effort: Optional[str]) -> Optional[str]:
    """Validate and normalize an explicit reasoning effort value."""
    if reasoning_effort is None:
        return None
    eff = reasoning_effort.strip().lower()
    if not eff:
        return None
    if eff not in VALID_REASONING_EFFORTS:
        raise XingChiError(
            f"Invalid reasoning_effort '{reasoning_effort}'. "
            f"Expected one of: {', '.join(VALID_REASONING_EFFORTS)}.",
            error_type="config_error",
            retryable=False,
        )
    return eff


def get_default_effort() -> Optional[str]:
    """Return optional default reasoning effort from XINGCHI_DEFAULT_EFFORT."""
    return normalize_reasoning_effort(os.environ.get("XINGCHI_DEFAULT_EFFORT"))


def resolve_reasoning_effort(
    reasoning_effort: Optional[str], *, role: Optional[str] = None
) -> Optional[str]:
    """Resolve reasoning effort: explicit > role env var > XINGCHI_DEFAULT_EFFORT."""
    explicit = normalize_reasoning_effort(reasoning_effort)
    if explicit is not None:
        return explicit
    if role and role in ROLE_EFFORT_ENV_VARS:
        role_effort = normalize_reasoning_effort(os.environ.get(ROLE_EFFORT_ENV_VARS[role]))
        if role_effort is not None:
            return role_effort
    return get_default_effort()


def get_role_efforts() -> Dict[str, Optional[str]]:
    """Return configured per-role effort overrides from environment variables."""
    return {
        role: normalize_reasoning_effort(os.environ.get(env_name))
        for role, env_name in ROLE_EFFORT_ENV_VARS.items()
    }


def normalize_response_mode(
    mode: Optional[str], *, allowed: Tuple[str, ...] = VALID_RESPONSE_MODES
) -> str:
    """Validate and normalize response_mode for structured Codex output."""
    val = (mode or "text").strip().lower() or "text"
    if val not in allowed:
        raise XingChiError(
            f"Invalid response_mode '{mode}'. Expected one of: {', '.join(allowed)}.",
            error_type="config_error",
            retryable=False,
        )
    return val


def resolve_attempt_timeout(timeout: Optional[int], reasoning_effort: Optional[str]) -> int:
    """Resolve per-attempt timeout, giving deep reasoning efforts a larger default."""
    if timeout is not None:
        return max(1, int(timeout))
    if reasoning_effort in DEEP_REASONING_EFFORTS:
        return _get_int_env("XINGCHI_DEEP_ATTEMPT_TIMEOUT", DEFAULT_DEEP_ATTEMPT_TIMEOUT, minimum=10)
    return _get_int_env("XINGCHI_ATTEMPT_TIMEOUT", DEFAULT_ATTEMPT_TIMEOUT, minimum=10)


def resolve_timeout_fallback_effort(current_effort: Optional[str]) -> Optional[str]:
    """Return next lower effort after a genuine timeout, respecting XINGCHI_TIMEOUT_FALLBACK_EFFORT."""
    if not current_effort:
        return None
    raw = os.environ.get("XINGCHI_TIMEOUT_FALLBACK_EFFORT", "auto").strip().lower()
    if raw in ("none", "off", "false", "0"):
        return None
    if not raw or raw == "auto":
        return DEFAULT_TIMEOUT_FALLBACK_CHAIN.get(current_effort)
    target = normalize_reasoning_effort(raw)
    if target == current_effort:
        return None
    return target


def _replace_effort_arg(args: List[str], new_effort: str) -> List[str]:
    """Return a copy of Codex CLI args with model_reasoning_effort updated to new_effort."""
    updated = list(args)
    for idx in range(len(updated) - 1):
        if updated[idx] == "-c" and updated[idx + 1].startswith("model_reasoning_effort="):
            updated[idx + 1] = f'model_reasoning_effort="{new_effort}"'
            return updated
    insert_at = len(updated) - 1 if updated and updated[-1] == "-" else len(updated)
    updated[insert_at:insert_at] = ["-c", f'model_reasoning_effort="{new_effort}"']
    return updated


def resolve_overall_deadline(overall_deadline: Optional[int]) -> Optional[int]:
    """Resolve cumulative deadline across retries (defaults below MCP 600s cap)."""
    if overall_deadline is not None:
        return max(10, int(overall_deadline))
    return _get_int_env("XINGCHI_OVERALL_DEADLINE", DEFAULT_OVERALL_DEADLINE, minimum=10)


def resolve_max_output_chars(max_output_chars: Optional[int]) -> int:
    """Resolve output character cap before archiving full logs to disk."""
    if max_output_chars is not None:
        return max(0, int(max_output_chars))
    return _get_int_env("XINGCHI_MAX_OUTPUT_CHARS", DEFAULT_MAX_OUTPUT_CHARS, minimum=0)


def resolve_max_concurrency(max_concurrency: Optional[int]) -> int:
    """Resolve parallel worker limit (1..MAX_ALLOWED_CONCURRENCY)."""
    if max_concurrency is not None:
        if isinstance(max_concurrency, bool):
            raise XingChiError(
                f"Invalid max_concurrency '{max_concurrency}'. Expected 1..{MAX_ALLOWED_CONCURRENCY}.",
                error_type="config_error",
                retryable=False,
            )
        val = int(max_concurrency)
        if val < 1 or val > MAX_ALLOWED_CONCURRENCY:
            raise XingChiError(
                f"Invalid max_concurrency '{max_concurrency}'. Expected 1..{MAX_ALLOWED_CONCURRENCY}.",
                error_type="config_error",
                retryable=False,
            )
        return val
    env_val = _get_int_env("XINGCHI_MAX_CONCURRENCY", DEFAULT_MAX_CONCURRENCY, minimum=1)
    return min(MAX_ALLOWED_CONCURRENCY, max(1, env_val))


_RESPONSE_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "plan": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "objective": {"type": "string"},
            "out_of_scope": {"type": "array", "items": {"type": "string"}},
            "target_files": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "path": {"type": "string"},
                        "action": {"type": "string", "enum": ["create", "modify", "delete"]},
                        "symbols": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["path", "action", "symbols"],
                },
            },
            "steps": {"type": "array", "items": {"type": "string"}},
            "security_flags": {"type": "array", "items": {"type": "string"}},
            "verification_commands": {"type": "array", "items": {"type": "string"}},
            "open_questions": {"type": "array", "items": {"type": "string"}},
        },
        "required": [
            "objective",
            "out_of_scope",
            "target_files",
            "steps",
            "security_flags",
            "verification_commands",
            "open_questions",
        ],
    },
    "execute": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "status": {"type": "string", "enum": ["completed", "blocked", "partial"]},
            "changed_files": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "path": {"type": "string"},
                        "summary": {"type": "string"},
                    },
                    "required": ["path", "summary"],
                },
            },
            "checks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "command": {"type": "string"},
                        "passed": {"type": "boolean"},
                        "summary": {"type": "string"},
                    },
                    "required": ["command", "passed", "summary"],
                },
            },
            "security_flags": {"type": "array", "items": {"type": "string"}},
            "blockers": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["status", "changed_files", "checks", "security_flags", "blockers"],
    },
    "review": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "verdict": {"type": "string", "enum": ["pass", "issues_found"]},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                        "location": {"type": "string"},
                        "issue": {"type": "string"},
                        "fix": {"type": "string"},
                    },
                    "required": ["severity", "location", "issue", "fix"],
                },
            },
            "summary": {"type": "string"},
        },
        "required": ["verdict", "findings", "summary"],
    },
}


def _get_int_env(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _get_float_env(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


def _read_windows_user_env(name: str) -> str:
    """Read a Windows HKCU\\Environment variable so GUI apps pick up new keys."""
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            val, _ = winreg.QueryValueEx(key, name)
            return str(val).strip()
    except OSError:
        return ""


def get_api_key(required: bool = True) -> Optional[str]:
    """Return XINGCHI_API_KEY from process env or Windows User Environment."""
    key = os.environ.get("XINGCHI_API_KEY", "").strip()
    if not key:
        key = _read_windows_user_env("XINGCHI_API_KEY")
    if required and not key:
        raise XingChiError(
            "XINGCHI_API_KEY is not set. Set it in your environment or Windows User "
            "Environment Variables, e.g.: "
            '[Environment]::SetEnvironmentVariable("XINGCHI_API_KEY", "sk-...", "User")',
            error_type="auth_error",
            retryable=False,
        )
    return key or None


def mask_key(key: Optional[str]) -> str:
    """Return a non-sensitive masked preview of an API key."""
    if not key:
        return "<not set>"
    if len(key) <= 10:
        return "***"
    return f"{key[:6]}...{key[-4:]} (len={len(key)})"


def build_ssl_context() -> ssl.SSLContext:
    """Build an SSL context using SSL_CERT_FILE or certifi when available."""
    cafile = os.environ.get("SSL_CERT_FILE")
    if not cafile:
        try:
            import certifi  # type: ignore

            cafile = certifi.where()
        except Exception:
            cafile = None
    return ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()


def find_codex_exe() -> str:
    """Locate the official Codex CLI binary."""
    found = shutil.which("codex")
    if found:
        return found
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            Path(local_app_data) / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe",
            Path.home() / "AppData" / "Local" / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
    raise XingChiError(
        "Official Codex CLI (`codex`) was not found on PATH or in standard install directories.",
        error_type="config_error",
        retryable=False,
    )


def get_codex_home() -> Path:
    """Return the isolated CODEX_HOME directory for XingChi runs."""
    override = os.environ.get("XINGCHI_CODEX_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".gemini" / "antigravity" / "plugin_data" / "xingchi" / "codex_home"


def ensure_codex_home() -> Path:
    """Ensure the isolated CODEX_HOME exists with a hardened, secret-free config.toml."""
    with _CODEX_HOME_LOCK:
        codex_home = get_codex_home().resolve()
        home = Path.home().resolve()
        primary_homes = {(home / ".codex").resolve()}
        if os.environ.get("CODEX_HOME"):
            primary_homes.add(Path(os.environ["CODEX_HOME"]).expanduser().resolve())
        cfg_path = codex_home / "config.toml"
        if (
            codex_home in primary_homes
            or codex_home == home
            or (cfg_path.exists() and cfg_path.is_symlink())
        ):
            raise XingChiError(
                f"Refusing unsafe isolated CODEX_HOME '{codex_home}'. Use a dedicated private directory.",
                error_type="security_error",
                retryable=False,
            )

        codex_home.mkdir(parents=True, exist_ok=True)
        (codex_home / "scratch_cwd").mkdir(parents=True, exist_ok=True)

        base_url = get_base_url()
        default_model = get_default_model()
        config_text = (
            f'model_provider = "OpenAI"\n'
            f'model = "{default_model}"\n'
            f'review_model = "{default_model}"\n'
            f'web_search = "live"\n'
            f'approval_policy = "never"\n\n'
            f'[features]\n'
            f'apps = false\n'
            f'plugins = false\n'
            f'hooks = false\n\n'
            f'[shell_environment_policy]\n'
            f'inherit = "core"\n'
            f'exclude = ["*KEY*", "*TOKEN*", "*PASSWORD*", "*SECRET*"]\n\n'
            f'[model_providers.OpenAI]\n'
            f'name = "OpenAI"\n'
            f'base_url = "{base_url}"\n'
            f'model_catalog_url = "{base_url}/models"\n'
            f'wire_api = "responses"\n'
            f'requires_openai_auth = false\n'
            f'request_max_retries = 0\n'
            f'stream_max_retries = 0\n'
            f'env_key = "XINGCHI_API_KEY"\n'
            f'http_headers = {{ "x-openai-actor-authorization" = "{ACTOR_HEADER_VALUE}" }}\n'
        )
        if not cfg_path.exists() or cfg_path.read_text(encoding="utf-8") != config_text:
            tmp_path: Optional[Path] = None
            try:
                with tempfile.NamedTemporaryFile(
                    "w", encoding="utf-8", dir=codex_home, prefix="config_", suffix=".tmp", delete=False
                ) as tmp:
                    tmp.write(config_text)
                    tmp_path = Path(tmp.name)
                os.replace(tmp_path, cfg_path)
            finally:
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
        return codex_home


def compute_backoff_delay(
    retry_index: int,
    *,
    base_delay: float = DEFAULT_BASE_DELAY,
    max_delay: float = DEFAULT_MAX_DELAY,
    jitter_fn: Optional[Callable[[float, float], float]] = None,
) -> float:
    """Compute exponential backoff delay with positive random jitter."""
    raw_delay = min(max_delay, base_delay * (2**retry_index))
    rand = jitter_fn or random.uniform
    jitter = max(0.0, rand(0.0, 0.4 * raw_delay))
    return round(min(max_delay, raw_delay + jitter), 3)


def _http_get_fresh(url: str, headers: Dict[str, str], timeout: int) -> str:
    """Perform a single non-pooled HTTPS GET request, falling back to curl on SSL issues."""
    req_headers = {**headers, "Connection": "close"}
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=build_ssl_context()) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if exc.code in (401, 403):
            raise XingChiError(
                f"HTTP {exc.code} {exc.reason} from GET {url}: {body}",
                error_type="auth_error",
                retryable=False,
            ) from exc
        if exc.code in TRANSIENT_HTTP_CODES:
            raise XingChiError(
                f"HTTP {exc.code} {exc.reason} from GET {url}: {body}",
                error_type="transient_network_error",
                retryable=True,
            ) from exc
        raise XingChiError(
            f"HTTP {exc.code} {exc.reason} from GET {url}: {body}",
            error_type="execution_error",
            retryable=False,
        ) from exc
    except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError) as exc:
        curl_bin = shutil.which("curl.exe") or shutil.which("curl")
        if not curl_bin:
            raise XingChiError(
                f"Network error calling {url}: {exc}",
                error_type="transient_network_error",
                retryable=True,
            ) from exc
        res = subprocess.run(
            [
                curl_bin,
                "-sS",
                "--no-keepalive",
                "--max-time",
                str(timeout),
                "-w",
                "\n__XINGCHI_HTTP_CODE__:%{http_code}",
                url,
                "-H",
                f"Authorization: {headers.get('Authorization', '')}",
                "-H",
                f"x-openai-actor-authorization: {headers.get('x-openai-actor-authorization', '')}",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if res.returncode != 0:
            raise XingChiError(
                f"Network error calling {url}: {res.stderr.strip() or res.stdout.strip()}",
                error_type="transient_network_error",
                retryable=True,
            ) from exc
        stdout = res.stdout or ""
        body, _, status_str = stdout.rpartition("\n__XINGCHI_HTTP_CODE__:")
        try:
            status_code = int(status_str.strip())
        except ValueError:
            status_code = 0
        if status_code in (401, 403):
            raise XingChiError(
                f"HTTP {status_code} from GET {url}: {body.strip()}",
                error_type="auth_error",
                retryable=False,
            )
        if status_code in TRANSIENT_HTTP_CODES or status_code == 0:
            raise XingChiError(
                f"HTTP {status_code} from GET {url}: {body.strip()}",
                error_type="transient_network_error",
                retryable=True,
            )
        if status_code >= 400:
            raise XingChiError(
                f"HTTP {status_code} from GET {url}: {body.strip()}",
                error_type="execution_error",
                retryable=False,
            )
        return body


def ping_endpoint(timeout: int = 10) -> Tuple[bool, Optional[str], str]:
    """Perform a lightweight GET /v1/models check to verify connectivity before retry."""
    api_key = get_api_key(required=True)
    url = f"{get_base_url()}/models"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "x-openai-actor-authorization": ACTOR_HEADER_VALUE,
        "Accept": "application/json",
        "User-Agent": "xingchi-antigravity-plugin/1.1",
    }
    try:
        _http_get_fresh(url, headers, timeout)
        return True, None, "ok"
    except XingChiError as exc:
        return False, exc.error_type, str(exc)


def fetch_models(
    search: Optional[str] = None,
    timeout: int = 20,
    *,
    max_retries: Optional[int] = None,
    base_delay: float = DEFAULT_BASE_DELAY,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> List[Dict[str, Any]]:
    """Fetch the model catalog from GET /v1/models with transient retry."""
    api_key = get_api_key(required=True)
    url = f"{get_base_url()}/models"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "x-openai-actor-authorization": ACTOR_HEADER_VALUE,
        "Accept": "application/json",
        "User-Agent": "xingchi-antigravity-plugin/1.1",
    }

    retries = _get_int_env("XINGCHI_MAX_RETRIES", DEFAULT_MAX_RETRIES) if max_retries is None else max_retries
    history: List[Dict[str, Any]] = []
    raw_text = ""

    for attempt_idx in range(retries + 1):
        try:
            raw_text = _http_get_fresh(url, headers, timeout)
            break
        except XingChiError as exc:
            history.append(
                {
                    "attempt": attempt_idx + 1,
                    "ok": False,
                    "error_type": exc.error_type,
                    "reason": str(exc),
                }
            )
            if not exc.retryable or attempt_idx >= retries:
                raise XingChiError(
                    str(exc),
                    error_type=exc.error_type,
                    retryable=exc.retryable,
                    attempts=attempt_idx + 1,
                    retries_exhausted=exc.retryable and attempt_idx >= retries,
                    attempt_history=history,
                ) from exc
            delay = compute_backoff_delay(attempt_idx, base_delay=base_delay)
            sys.stderr.write(
                f"[xingchi] GET /v1/models transient error ({exc}); retrying in {delay:.2f}s "
                f"(attempt {attempt_idx + 2}/{retries + 1})\n"
            )
            sleep_fn(delay)

    data = json.loads(raw_text)
    items = data.get("data", data) if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []

    term = (search or "").strip().lower()
    if not term:
        return items
    return [
        item
        for item in items
        if term in str(item.get("id", "") if isinstance(item, dict) else item).lower()
        or term in str(item.get("display_name", "") if isinstance(item, dict) else "").lower()
    ]


def classify_codex_failure(
    returncode: Optional[int],
    stderr: str,
    *,
    output: str = "",
    has_out_file: bool = False,
    timed_out: bool = False,
) -> Tuple[str, str]:
    """Classify a failed Codex execution into a structured error_type and reason.

    Only inspects `output` when `has_out_file` is False so valid model prose
    mentioning HTTP status codes or timeouts is never misclassified.
    """
    if timed_out:
        return "transient_network_error", "Codex request timed out waiting for XingChi response."

    diagnostic = stderr or ""
    if not has_out_file and output:
        diagnostic = f"{diagnostic}\n{output}".strip()

    if _AUTH_ERROR_RE.search(diagnostic):
        return "auth_error", _extract_reason(diagnostic, "Authentication or client permission error.")

    if _TRANSIENT_ERROR_RE.search(diagnostic):
        return "transient_network_error", _extract_reason(
            diagnostic, "Transient connection, stream, rate-limit, or gateway error."
        )

    if returncode in (None, 0) and not has_out_file and not output.strip():
        return "transient_network_error", "Codex exited without producing a final response message."

    return "execution_error", _extract_reason(diagnostic, f"Codex exited with code {returncode}.")


_SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("sk_api_key", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("bearer_jwt", re.compile(r"Bearer\s+eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    (
        "dotenv_secret_assignment",
        re.compile(
            r"(?im)^\s*(?:XINGCHI_API_KEY|OPENAI_API_KEY|AWS_SECRET_ACCESS_KEY|DATABASE_URL|PRIVATE_KEY|[A-Z0-9_]*(?:PASSWORD|TOKEN|API_KEY|CLIENT_SECRET))\s*=\s*[\"']?[^\s\"'#]{12,}"
        ),
    ),
)

_SENSITIVE_DIR_NAMES = {".ssh", ".aws", ".gnupg", ".kube", ".codex"}


def redact_secrets(text: str, api_key: Optional[str] = None) -> str:
    """Redact active API key and known secret patterns from diagnostics/logs."""
    if not text:
        return text
    cleaned = text
    if api_key and len(api_key) >= 12:
        cleaned = cleaned.replace(api_key, "[redacted]")
    for _, pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[redacted]", cleaned)
    return cleaned


def scan_prompt_for_secrets(prompt: str, api_key: Optional[str] = None) -> List[str]:
    """Return deduplicated secret rule names matched in prompt (never the secret text)."""
    if not prompt:
        return []
    findings: List[str] = []
    if api_key and len(api_key) >= 12 and api_key in prompt:
        findings.append("active_xingchi_api_key")
    for name, pattern in _SECRET_PATTERNS:
        if pattern.search(prompt):
            findings.append(name)
    return findings


def enforce_prompt_security(prompt: Optional[str], api_key: Optional[str] = None) -> None:
    """Block dispatch when prompt contains detected secret patterns."""
    if not prompt:
        return
    findings = scan_prompt_for_secrets(prompt, api_key=api_key)
    if findings:
        raise XingChiError(
            "Prompt blocked by Security Gate: detected potential secret pattern(s): "
            f"{', '.join(findings)}. Remove secrets before dispatching to XingChi.",
            error_type="security_error",
            retryable=False,
        )


def validate_writable_workdir(target_dir: Path, sandbox: str) -> None:
    """Reject dangerous system, root, home, or credential directories for writable runs."""
    if sandbox not in ("workspace-write", "full-access"):
        return
    resolved = target_dir.resolve()
    home = Path.home().resolve()

    if resolved == resolved.parent:
        raise XingChiError(
            f"Refusing writable sandbox '{sandbox}' on filesystem root: {resolved}",
            error_type="security_error",
            retryable=False,
        )
    if resolved == home:
        raise XingChiError(
            f"Refusing writable sandbox '{sandbox}' directly on user home directory: {resolved}",
            error_type="security_error",
            retryable=False,
        )
    if any(resolved == parent for parent in home.parents):
        raise XingChiError(
            f"Refusing writable sandbox '{sandbox}' on a parent of the home directory: {resolved}",
            error_type="security_error",
            retryable=False,
        )

    lower_parts = [p.lower() for p in resolved.parts]
    for bad in _SENSITIVE_DIR_NAMES:
        if bad in lower_parts:
            raise XingChiError(
                f"Refusing writable sandbox '{sandbox}' inside sensitive directory '{bad}': {resolved}",
                error_type="security_error",
                retryable=False,
            )

    if sys.platform == "win32":
        if len(lower_parts) >= 2 and lower_parts[1] in {
            "windows",
            "program files",
            "program files (x86)",
            "programdata",
        }:
            raise XingChiError(
                f"Refusing writable sandbox '{sandbox}' on Windows system directory: {resolved}",
                error_type="security_error",
                retryable=False,
            )
    else:
        blocked_exact = {Path("/var")}
        blocked_prefixes = (
            Path("/etc"),
            Path("/boot"),
            Path("/root"),
            Path("/dev"),
            Path("/proc"),
            Path("/sys"),
            Path("/lib"),
            Path("/lib64"),
            Path("/usr"),
            Path("/bin"),
            Path("/sbin"),
            Path("/System"),
            Path("/Library"),
        )
        if resolved in blocked_exact or any(
            resolved == p or resolved.is_relative_to(p) for p in blocked_prefixes
        ):
            raise XingChiError(
                f"Refusing writable sandbox '{sandbox}' on system directory: {resolved}",
                error_type="security_error",
                retryable=False,
            )


def _normalize_rel_path(path_str: str) -> str:
    """Normalize a relative repo path for cross-platform comparison."""
    cleaned = path_str.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    return cleaned.lower() if sys.platform == "win32" else cleaned


def _normalize_allowed_entries(allowed_files: List[str], workdir: Path) -> List[str]:
    """Normalize relative or repo-absolute allowed file/dir paths."""
    resolved_root = workdir.resolve()
    normalized: List[str] = []
    for raw_allowed in allowed_files:
        p = Path(raw_allowed)
        if p.is_absolute():
            try:
                rel = p.resolve().relative_to(resolved_root)
                entry = _normalize_rel_path(str(rel))
            except ValueError:
                entry = _normalize_rel_path(raw_allowed)
        else:
            entry = _normalize_rel_path(raw_allowed)
        if entry:
            normalized.append(entry)
    return normalized


def _path_matches_any(rel_path: str, normalized_prefixes: List[str]) -> bool:
    """Return True if rel_path matches any allowed file or directory prefix."""
    norm = _normalize_rel_path(rel_path)
    return any(norm == p or norm.startswith(p + "/") for p in normalized_prefixes)


def _fingerprint_file(path: Path) -> str:
    """Return a compact content/metadata fingerprint for dirty-workspace detection."""
    try:
        if path.is_symlink():
            return f"symlink:{os.readlink(path)}"
        if not path.is_file():
            return "missing"
        st = path.stat()
        if st.st_size <= 1_048_576:
            return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        return f"stat:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return "unreadable"


def scoped_file_hashes(workdir: Path, filenames: List[str]) -> Dict[str, Optional[str]]:
    """Hash named files directly on disk so gitignored or binary deliverables are verified."""
    resolved_root = workdir.resolve()
    evidence: Dict[str, Optional[str]] = {}
    for raw in filenames:
        p = Path(raw)
        if p.is_absolute():
            full = p.resolve()
            if not full.is_relative_to(resolved_root):
                raise XingChiError(
                    f"Cannot verify allowed_files path outside working directory: {raw}",
                    error_type="security_error",
                    retryable=False,
                )
            rel_key = full.relative_to(resolved_root).as_posix()
        else:
            if ".." in p.parts or ":" in raw:
                raise XingChiError(
                    f"Unsafe relative path in allowed_files: {raw}",
                    error_type="security_error",
                    retryable=False,
                )
            full = (resolved_root / p).resolve()
            if not full.is_relative_to(resolved_root):
                raise XingChiError(
                    f"Cannot verify allowed_files path outside working directory: {raw}",
                    error_type="security_error",
                    retryable=False,
                )
            rel_key = p.as_posix().lstrip("./")
        if full.is_dir():
            continue
        if full.is_file():
            evidence[rel_key] = _fingerprint_file(full)
        else:
            evidence[rel_key] = None
    return evidence


def _parse_porcelain_z(raw: bytes) -> List[Tuple[str, str]]:
    """Parse NUL-delimited `git status --porcelain=v1 -uall -z` entries."""
    entries: List[Tuple[str, str]] = []
    tokens = raw.split(b"\0")
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        idx += 1
        if not tok:
            continue
        text = tok.decode("utf-8", errors="replace")
        if len(text) < 4:
            continue
        status = text[:2]
        rel_path = text[3:]
        entries.append((status, rel_path))
        if ("R" in status or "C" in status) and idx < len(tokens):
            if "R" in status:
                old_path = tokens[idx].decode("utf-8", errors="replace")
                if old_path:
                    entries.append(("D ", old_path))
            idx += 1
    return entries


def capture_workspace_snapshot(workdir: Path) -> Optional[Dict[str, str]]:
    """Capture a light Git working-tree snapshot; handles repo subdirectories cleanly."""
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    try:
        top = subprocess.run(
            [git_bin, "-C", str(workdir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            timeout=5,
        )
        if top.returncode != 0:
            return None
        repo_root = Path(os.fsdecode(top.stdout.rstrip(b"\r\n"))).resolve()
        res = subprocess.run(
            [git_bin, "-C", str(repo_root), "status", "--porcelain=v1", "-uall", "-z"],
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None

    resolved_wd = workdir.resolve()
    snapshot: Dict[str, str] = {}
    for idx, (status, rel_path) in enumerate(_parse_porcelain_z(res.stdout or b"")):
        location = repo_root / rel_path
        fp = _fingerprint_file(location) if idx < 500 else "unhashed"
        try:
            key = Path(os.path.relpath(location, resolved_wd)).as_posix()
        except ValueError:
            key = rel_path.replace("\\", "/")
        snapshot[key] = f"{status}|{fp}"
    return snapshot


def diff_workspace_snapshots(
    before: Optional[Dict[str, str]],
    after: Optional[Dict[str, str]],
    *,
    watch_files: Optional[List[str]] = None,
    workdir: Optional[Path] = None,
) -> List[str]:
    """Return sorted relative file paths that changed between two Git snapshots.

    When `watch_files` is provided, only changes matching those paths/prefixes
    are reported (preventing false dirty-workspace aborts across parallel workers).
    """
    if before is None or after is None:
        return []
    keys = set(before.keys()) | set(after.keys())
    changed = sorted(k for k in keys if before.get(k) != after.get(k))
    if not watch_files:
        return changed
    prefixes = (
        _normalize_allowed_entries(watch_files, workdir)
        if workdir is not None
        else [_normalize_rel_path(x) for x in watch_files if _normalize_rel_path(x)]
    )
    if not prefixes:
        return changed
    return [k for k in changed if _path_matches_any(k, prefixes)]


def _run_git_text(git_bin: str, workdir: Path, args: List[str], *, max_lines: int = 40) -> str:
    """Run a read-only git summary command and cap its line count."""
    try:
        res = subprocess.run(
            [git_bin, "-C", str(workdir), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if res.returncode != 0:
        return ""
    lines = [ln for ln in (res.stdout or "").splitlines() if ln.strip()]
    if len(lines) > max_lines:
        return "\n".join(lines[:max_lines] + [f"... (+{len(lines) - max_lines} more lines)"])
    return "\n".join(lines)


def collect_git_change_summary(
    workdir: Path,
    *,
    before_snapshot: Optional[Dict[str, str]] = None,
    allowed_files: Optional[List[str]] = None,
    scoped_before: Optional[Dict[str, Optional[str]]] = None,
    watch_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Summarize post-run Git & named-file changes and flag edits outside allowed_files."""
    after_snapshot = capture_workspace_snapshot(workdir)
    named_changed: List[str] = []
    if scoped_before is not None and allowed_files:
        scoped_after = scoped_file_hashes(workdir, allowed_files)
        named_changed = sorted(
            k for k in (set(scoped_before) | set(scoped_after)) if scoped_before.get(k) != scoped_after.get(k)
        )

    if after_snapshot is None:
        return {
            "is_git_repo": False,
            "evidence_source": "named_files" if scoped_before is not None else "unverified",
            "changed_files": named_changed,
            "out_of_scope_files": [],
            "git_status_short": "",
            "git_diff_stat": "",
        }

    git_changed = (
        diff_workspace_snapshots(
            before_snapshot, after_snapshot, watch_files=watch_files, workdir=workdir
        )
        if before_snapshot is not None
        else sorted(after_snapshot.keys())
    )
    changed_files = sorted(set(git_changed) | set(named_changed))
    out_of_scope: List[str] = []
    if allowed_files:
        normalized_allowed = _normalize_allowed_entries(allowed_files, workdir)
        out_of_scope = [
            f for f in changed_files if not _path_matches_any(f, normalized_allowed)
        ]

    git_bin = shutil.which("git")
    status_short = _run_git_text(git_bin, workdir, ["status", "--short"]) if git_bin else ""
    diff_stat = _run_git_text(git_bin, workdir, ["diff", "--stat"]) if git_bin else ""
    return {
        "is_git_repo": True,
        "evidence_source": "git_and_named_files" if named_changed else "git",
        "changed_files": changed_files,
        "out_of_scope_files": out_of_scope,
        "git_status_short": status_short,
        "git_diff_stat": diff_stat,
    }


def extract_session_id(stderr: str) -> Optional[str]:
    """Extract Codex CLI session UUID from stderr banner."""
    if not stderr:
        return None
    match = _SESSION_ID_RE.search(stderr)
    return match.group(1) if match else None


def truncate_and_archive_output(
    text: str, *, codex_home: Path, max_chars: int
) -> Tuple[str, bool, Optional[str]]:
    """Archive full text to codex_home/runs when exceeding max_chars and return compact view."""
    if not text or max_chars <= 0 or len(text) <= max_chars:
        return text, False, None
    runs_dir = codex_home / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    archive_path = runs_dir / f"{int(time.time())}_{uuid.uuid4().hex[:8]}.txt"
    archive_path.write_text(text, encoding="utf-8")

    head_len = max(200, int(max_chars * 0.75))
    tail_len = max(200, max_chars - head_len - 200)
    notice = (
        f"\n\n... [truncated {len(text)} chars -> saved full output to: {archive_path}] ...\n\n"
    )
    if head_len + tail_len >= len(text):
        return text, False, None
    compact = text[:head_len] + notice + text[-tail_len:]
    return compact, True, str(archive_path)


def _extract_reason(text: str, fallback: str) -> str:
    """Return the most informative error line from Codex stderr/stdout."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if any(tok in ln.lower() for tok in ("error", "failed", "timeout", "timed out", "http", "429", "50")):
            return ln[:400]
    return lines[-1][:400] if lines else fallback


def _build_codex_env(codex_home: Path, api_key: str) -> Dict[str, str]:
    """Create a minimal, secret-isolated subprocess environment for XingChi execution."""
    core_keys = (
        "PATH",
        "PATHEXT",
        "SystemRoot",
        "SystemDrive",
        "WINDIR",
        "ComSpec",
        "OS",
        "TEMP",
        "TMP",
        "LOCALAPPDATA",
        "APPDATA",
        "USERPROFILE",
        "HOME",
        "LANG",
        "LC_ALL",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
    )
    env = {k: os.environ[k] for k in core_keys if k in os.environ}
    env["CODEX_HOME"] = str(codex_home)
    env["XINGCHI_API_KEY"] = api_key
    return env


def _run_codex_once(
    args: List[str],
    *,
    prompt: Optional[str],
    workdir: Path,
    out_file: Path,
    timeout: int,
    codex_exe: str,
    codex_home: Path,
    api_key: str,
) -> Dict[str, Any]:
    """Run one fresh codex CLI subprocess without reusing prior transport state."""
    if out_file.exists():
        out_file.unlink()
    env = _build_codex_env(codex_home, api_key)
    started = time.monotonic()
    timed_out = False
    stdout = ""
    stderr = ""
    returncode: Optional[int] = None

    try:
        proc = subprocess.run(
            [codex_exe, "--no-daemon", "-a", "never", *args],
            input=prompt,
            cwd=str(workdir),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        returncode = proc.returncode
        stdout = proc.stdout or ""
        stderr = (proc.stderr or "").strip()
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", errors="replace")
        stderr = (
            exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", errors="replace")
        ).strip()
    except OSError as exc:
        raise XingChiError(
            f"Failed to launch Codex CLI: {exc}",
            error_type="config_error",
            retryable=False,
        ) from exc

    elapsed = round(time.monotonic() - started, 2)
    file_text = ""
    if out_file.is_file():
        file_text = out_file.read_text(encoding="utf-8", errors="replace").strip()

    has_out_file = bool(file_text)
    output = file_text if has_out_file else stdout.strip()
    suspicious_missing_out = (
        not has_out_file
        and bool(_TRANSIENT_ERROR_RE.search(stderr) or _AUTH_ERROR_RE.search(stderr))
    )

    session_id = extract_session_id(stderr)
    stderr = redact_secrets(stderr, api_key)
    if output and scan_prompt_for_secrets(output, api_key):
        return {
            "ok": False,
            "returncode": 1,
            "error_type": "security_error",
            "retryable": False,
            "timed_out": False,
            "stop_reason": None,
            "reason": "Blocked by Security Gate: credential-like content detected in worker output.",
            "output": "",
            "stderr": stderr,
            "elapsed_s": elapsed,
            "session_id": session_id,
        }
    if not timed_out and returncode == 0 and not suspicious_missing_out and (has_out_file or output):
        return {
            "ok": True,
            "returncode": 0,
            "error_type": None,
            "retryable": False,
            "timed_out": False,
            "stop_reason": None,
            "reason": None,
            "output": output,
            "stderr": stderr,
            "elapsed_s": elapsed,
            "session_id": session_id,
        }

    error_type, reason = classify_codex_failure(
        returncode,
        stderr,
        output=output,
        has_out_file=has_out_file,
        timed_out=timed_out,
    )
    stop_reason: Optional[str] = None
    if error_type == "transient_network_error":
        diag = stderr if has_out_file else f"{stderr}\n{output}"
        if timed_out or re.search(r"timed out|time.?out|\b(?:408|504|524)\b", diag, re.I):
            stop_reason = "timeout"
        elif re.search(r"too many requests|rate[ _-]?limit|\b429\b", diag, re.I):
            stop_reason = "rate_limit"
    return {
        "ok": False,
        "returncode": returncode if returncode is not None else 124,
        "error_type": error_type,
        "retryable": error_type == "transient_network_error",
        "timed_out": timed_out,
        "stop_reason": stop_reason,
        "reason": redact_secrets(reason, api_key),
        "output": "" if error_type != "execution_error" else redact_secrets(output, api_key),
        "stderr": stderr,
        "elapsed_s": elapsed,
        "session_id": session_id,
    }


def _run_codex_command(
    args: List[str],
    *,
    prompt: Optional[str],
    workdir: Path,
    out_file: Path,
    timeout: int,
    current_effort: Optional[str] = None,
    writable: bool = False,
    watch_files: Optional[List[str]] = None,
    overall_deadline: Optional[int] = None,
    max_retries: Optional[int] = None,
    base_delay: Optional[float] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    ping_fn: Optional[Callable[[int], Tuple[bool, Optional[str], str]]] = None,
    runner_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    snapshot_fn: Optional[Callable[[Path], Optional[Dict[str, str]]]] = None,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Execute a codex subcommand with transient retry, timeout fallback, dirty guard, and deadline."""
    api_key = get_api_key(required=True) or ""
    codex_home = ensure_codex_home()
    codex_exe = find_codex_exe()

    retries = _get_int_env("XINGCHI_MAX_RETRIES", DEFAULT_MAX_RETRIES) if max_retries is None else max(0, max_retries)
    delay_base = _get_float_env("XINGCHI_RETRY_BASE_DELAY", DEFAULT_BASE_DELAY) if base_delay is None else max(0.0, base_delay)
    run_once = runner_fn or _run_codex_once
    do_ping = ping_fn or ping_endpoint
    do_snapshot = snapshot_fn or capture_workspace_snapshot
    deadline_at = (clock_fn() + overall_deadline) if overall_deadline is not None else None

    active_args = list(args)
    active_effort = current_effort
    effort_fallbacks: List[str] = []
    attempt_history: List[Dict[str, Any]] = []
    last_res: Dict[str, Any] = {}

    for attempt_idx in range(retries + 1):
        attempt_timeout = timeout
        if deadline_at is not None:
            remaining = deadline_at - clock_fn()
            if remaining < 5:
                return {
                    "ok": False,
                    "returncode": last_res.get("returncode", 124),
                    "error_type": "transient_network_error",
                    "retryable": False,
                    "retries_exhausted": True,
                    "deadline_exceeded": True,
                    "partial_writes_detected": False,
                    "partial_changed_files": [],
                    "attempts": len(attempt_history),
                    "attempt_history": attempt_history,
                    "final_reasoning_effort": active_effort,
                    "effort_fallbacks": effort_fallbacks,
                    "reason": (
                        f"Overall deadline ({overall_deadline}s) reached before attempt {attempt_idx + 1}."
                    ),
                    "output": last_res.get("output", ""),
                    "stderr": last_res.get("stderr", ""),
                    "session_id": last_res.get("session_id"),
                    "workdir": str(workdir),
                }
            attempt_timeout = min(timeout, max(5, int(remaining)))

        attempt_before_snap = do_snapshot(workdir) if writable else None
        res = run_once(
            active_args,
            prompt=prompt,
            workdir=workdir,
            out_file=out_file,
            timeout=attempt_timeout,
            codex_exe=codex_exe,
            codex_home=codex_home,
            api_key=api_key,
        )
        last_res = res
        attempt_entry: Dict[str, Any] = {
            "attempt": attempt_idx + 1,
            "ok": bool(res.get("ok")),
            "returncode": res.get("returncode"),
            "error_type": res.get("error_type"),
            "reason": res.get("reason"),
            "elapsed_s": res.get("elapsed_s"),
            "reasoning_effort": active_effort,
        }
        attempt_history.append(attempt_entry)

        if res.get("ok"):
            return {
                "ok": True,
                "returncode": 0,
                "error_type": None,
                "retryable": False,
                "retries_exhausted": False,
                "deadline_exceeded": False,
                "partial_writes_detected": False,
                "partial_changed_files": [],
                "attempts": attempt_idx + 1,
                "attempt_history": attempt_history,
                "final_reasoning_effort": active_effort,
                "effort_fallbacks": effort_fallbacks,
                "output": res.get("output", ""),
                "stderr": res.get("stderr", ""),
                "session_id": res.get("session_id"),
                "workdir": str(workdir),
            }

        is_retryable = bool(res.get("retryable")) and res.get("error_type") == "transient_network_error"
        if is_retryable and writable and attempt_before_snap is not None:
            attempt_after_snap = do_snapshot(workdir)
            dirty_delta = diff_workspace_snapshots(
                attempt_before_snap, attempt_after_snap, watch_files=watch_files, workdir=workdir
            )
            if dirty_delta:
                return {
                    "ok": False,
                    "returncode": res.get("returncode", 1),
                    "error_type": "transient_network_error",
                    "retryable": False,
                    "retries_exhausted": False,
                    "deadline_exceeded": False,
                    "partial_writes_detected": True,
                    "partial_changed_files": dirty_delta,
                    "attempts": attempt_idx + 1,
                    "attempt_history": attempt_history,
                    "final_reasoning_effort": active_effort,
                    "effort_fallbacks": effort_fallbacks,
                    "reason": (
                        f"{res.get('reason') or 'Transient failure'} Stopped automatic retry because "
                        f"writable run already modified: {', '.join(dirty_delta[:10])}"
                    ),
                    "output": res.get("output", ""),
                    "stderr": res.get("stderr", ""),
                    "session_id": res.get("session_id"),
                    "workdir": str(workdir),
                }

        if not is_retryable or attempt_idx >= retries:
            return {
                "ok": False,
                "returncode": res.get("returncode", 1),
                "error_type": res.get("error_type", "execution_error"),
                "retryable": is_retryable,
                "retries_exhausted": is_retryable and attempt_idx >= retries,
                "deadline_exceeded": False,
                "partial_writes_detected": False,
                "partial_changed_files": [],
                "attempts": attempt_idx + 1,
                "attempt_history": attempt_history,
                "final_reasoning_effort": active_effort,
                "effort_fallbacks": effort_fallbacks,
                "stop_reason": res.get("stop_reason"),
                "reason": res.get("reason"),
                "output": res.get("output", ""),
                "stderr": res.get("stderr", ""),
                "session_id": res.get("session_id"),
                "workdir": str(workdir),
            }

        was_timeout = bool(res.get("timed_out")) or res.get("returncode") == 124
        next_effort = resolve_timeout_fallback_effort(active_effort) if was_timeout else None
        delay = compute_backoff_delay(attempt_idx, base_delay=delay_base)
        if deadline_at is not None:
            remaining_after_backoff = deadline_at - (clock_fn() + delay)
            if remaining_after_backoff <= 5:
                return {
                    "ok": False,
                    "returncode": res.get("returncode", 124),
                    "error_type": "transient_network_error",
                    "retryable": False,
                    "retries_exhausted": True,
                    "deadline_exceeded": True,
                    "partial_writes_detected": False,
                    "partial_changed_files": [],
                    "attempts": attempt_idx + 1,
                    "attempt_history": attempt_history,
                    "final_reasoning_effort": active_effort,
                    "effort_fallbacks": effort_fallbacks,
                    "reason": (
                        f"{res.get('reason') or 'Transient failure'} Overall deadline "
                        f"({overall_deadline}s) would be exceeded by retry backoff."
                    ),
                    "output": res.get("output", ""),
                    "stderr": res.get("stderr", ""),
                    "session_id": res.get("session_id"),
                    "workdir": str(workdir),
                }
            # Avoid futile retry of a timed-out effort in an even shorter remaining window.
            if was_timeout and next_effort is None and remaining_after_backoff < attempt_timeout:
                return {
                    "ok": False,
                    "returncode": res.get("returncode", 124),
                    "error_type": "transient_network_error",
                    "retryable": False,
                    "retries_exhausted": True,
                    "deadline_exceeded": True,
                    "partial_writes_detected": False,
                    "partial_changed_files": [],
                    "attempts": attempt_idx + 1,
                    "attempt_history": attempt_history,
                    "final_reasoning_effort": active_effort,
                    "effort_fallbacks": effort_fallbacks,
                    "reason": (
                        f"Timed out after {attempt_timeout}s at effort='{active_effort or 'default'}'; "
                        f"remaining deadline ({int(remaining_after_backoff)}s) is shorter than the "
                        "timed-out attempt window, skipping futile retry."
                    ),
                    "output": res.get("output", ""),
                    "stderr": res.get("stderr", ""),
                    "session_id": res.get("session_id"),
                    "workdir": str(workdir),
                }

        sys.stderr.write(
            f"[xingchi] Attempt {attempt_idx + 1}/{retries + 1} failed with "
            f"{res.get('error_type')}: {res.get('reason')}. "
            f"Waiting {delay:.2f}s before clean reconnect...\n"
        )
        sleep_fn(delay)

        # Re-verify HTTPS connectivity cleanly before spawning a fresh codex session.
        ensure_codex_home()
        ping_ok, ping_err_type, ping_msg = do_ping(min(10, attempt_timeout))
        attempt_entry["reconnect_ping_ok"] = ping_ok
        if not ping_ok:
            attempt_entry["reconnect_ping_error"] = ping_msg
            if ping_err_type == "auth_error":
                return {
                    "ok": False,
                    "returncode": 1,
                    "error_type": "auth_error",
                    "retryable": False,
                    "retries_exhausted": False,
                    "deadline_exceeded": False,
                    "partial_writes_detected": False,
                    "partial_changed_files": [],
                    "attempts": attempt_idx + 1,
                    "attempt_history": attempt_history,
                    "final_reasoning_effort": active_effort,
                    "effort_fallbacks": effort_fallbacks,
                    "reason": ping_msg,
                    "output": res.get("output", ""),
                    "stderr": res.get("stderr", ""),
                    "session_id": res.get("session_id"),
                    "workdir": str(workdir),
                }
        elif was_timeout and next_effort:
            prev_effort = active_effort
            active_effort = next_effort
            active_args = _replace_effort_arg(active_args, next_effort)
            attempt_entry["fallback_effort"] = next_effort
            effort_fallbacks.append(f"{prev_effort}->{next_effort}")
            sys.stderr.write(
                f"[xingchi] Gateway healthy after timeout; stepping reasoning effort "
                f"'{prev_effort}' -> '{next_effort}' for attempt {attempt_idx + 2}.\n"
            )

    return {
        "ok": False,
        "returncode": last_res.get("returncode", 1),
        "error_type": last_res.get("error_type", "execution_error"),
        "retryable": False,
        "retries_exhausted": True,
        "deadline_exceeded": False,
        "partial_writes_detected": False,
        "partial_changed_files": [],
        "attempts": len(attempt_history),
        "attempt_history": attempt_history,
        "final_reasoning_effort": active_effort,
        "effort_fallbacks": effort_fallbacks,
        "reason": last_res.get("reason"),
        "output": last_res.get("output", ""),
        "stderr": last_res.get("stderr", ""),
        "session_id": last_res.get("session_id"),
        "workdir": str(workdir),
    }


def _resolve_sandbox_args(sandbox: str) -> List[str]:
    """Map logical sandbox names to Codex CLI flags across platforms."""
    if sandbox == "full-access":
        return ["-s", "danger-full-access"]
    if sandbox == "workspace-write":
        args = ["-s", "workspace-write"]
        if sys.platform == "win32":
            # Windows requires an explicit windows.sandbox mode; otherwise Codex
            # silently falls back to read-only even when -s workspace-write is passed.
            args.extend(["-c", 'windows.sandbox="unelevated"'])
        return args
    return ["-s", "read-only"]


def _resolve_resume_sandbox_args(sandbox: str) -> List[str]:
    """Map logical sandbox names to `-c sandbox_mode=...` flags for `codex exec resume`."""
    if sandbox == "full-access":
        return ["-c", 'sandbox_mode="danger-full-access"']
    if sandbox == "workspace-write":
        args = ["-c", 'sandbox_mode="workspace-write"']
        if sys.platform == "win32":
            args.extend(["-c", 'windows.sandbox="unelevated"'])
        return args
    return ["-c", 'sandbox_mode="read-only"']


def matches_schema(value: Any, schema: Dict[str, Any]) -> bool:
    """Validate a decoded JSON value strictly against one of _RESPONSE_SCHEMAS."""
    kind = schema["type"]
    if kind == "object":
        return (
            isinstance(value, dict)
            and set(value.keys()) == set(schema["required"])
            and all(matches_schema(value[k], spec) for k, spec in schema["properties"].items())
        )
    if kind == "array":
        return isinstance(value, list) and all(matches_schema(item, schema["items"]) for item in value)
    if kind == "boolean":
        return isinstance(value, bool)
    return isinstance(value, str) and ("enum" not in schema or value in schema["enum"])


def _output_semantic_error(
    parsed: Dict[str, Any], *, mode: str, workspace_changes: Optional[Dict[str, Any]]
) -> Optional[str]:
    """Return an actionable rejection reason when schema-valid worker output fails acceptance checks."""
    if mode == "execute":
        if parsed["blockers"]:
            return f"Worker execution reported blockers; first blocker: {parsed['blockers'][0]}"
        for check in parsed["checks"]:
            if not check["passed"]:
                return f"Worker verification check failed ({check['command']}): {check['summary']}"
        if parsed["status"] != "completed":
            return f"Worker execution status is '{parsed['status']}'; expected 'completed'."
        if not parsed["checks"]:
            return "Worker execution reported no verification checks; run and report at least one check."
        for idx, check in enumerate(parsed["checks"], start=1):
            if not check["command"].strip():
                return f"Verification check #{idx} has a blank command; report the exact command run."
            if not check["summary"].strip():
                return f"Verification check #{idx} ({check['command']}) has a blank summary."

        changes = workspace_changes or {}
        if changes.get("out_of_scope_files"):
            return "Observed changes include out-of-scope files: " + ", ".join(changes["out_of_scope_files"])
        if changes.get("evidence_source") == "unverified" and parsed["changed_files"]:
            return "Missing before/after disk evidence for claimed edits. Pass explicit allowed_files."
        if changes.get("is_git_repo") or changes.get("evidence_source") in ("named_files", "git_and_named_files"):
            reported = {_normalize_rel_path(item["path"]) for item in parsed["changed_files"]}
            observed = {_normalize_rel_path(path) for path in changes.get("changed_files", [])}
            if reported != observed:
                details = []
                if reported - observed:
                    details.append("reported but not observed: " + ", ".join(sorted(reported - observed)))
                if observed - reported:
                    details.append("observed but not reported: " + ", ".join(sorted(observed - reported)))
                return "Reported changed_files differ from observed workspace changes; " + "; ".join(details)
    elif mode == "review":
        if parsed["verdict"] == "pass" and parsed["findings"]:
            return "Worker review reported 'pass' with non-empty findings; resolve or report 'issues_found'."
        if parsed["verdict"] == "issues_found" and not parsed["findings"]:
            return "Worker review reported 'issues_found' without findings; provide findings or report 'pass'."
    return None


def _apply_output_cap(
    res: Dict[str, Any], *, codex_home: Path, max_chars: int, mode: str
) -> None:
    """Validate structured JSON output semantics, truncate oversized text, and archive full logs."""
    if res.get("ok") and mode in _RESPONSE_SCHEMAS:
        try:
            parsed = json.loads(res.get("output", ""))
        except ValueError:
            parsed = None
        if not matches_schema(parsed, _RESPONSE_SCHEMAS[mode]):
            res.update(
                ok=False,
                returncode=1,
                error_type="execution_error",
                reason="Worker final message did not satisfy the requested output schema.",
            )
        else:
            sem_err = _output_semantic_error(
                parsed, mode=mode, workspace_changes=res.get("workspace_changes")
            )
            if sem_err:
                res.update(
                    ok=False,
                    returncode=1,
                    error_type="execution_error",
                    reason=sem_err[:800],
                )
    compact_out, truncated, archive_path = truncate_and_archive_output(
        res.get("output", ""), codex_home=codex_home, max_chars=max_chars
    )
    res["output"] = compact_out
    res["output_truncated"] = truncated
    res["full_output_path"] = archive_path
    res["response_mode"] = mode


def run_codex_ask(
    prompt: str,
    *,
    model: Optional[str] = None,
    workdir: Optional[str] = None,
    sandbox: str = "read-only",
    reasoning_effort: Optional[str] = None,
    response_mode: str = "text",
    persist_session: bool = False,
    resume_session_id: Optional[str] = None,
    allowed_files: Optional[List[str]] = None,
    watch_files: Optional[List[str]] = None,
    images: Optional[List[str]] = None,
    web_search: bool = True,
    timeout: Optional[int] = None,
    overall_deadline: Optional[int] = None,
    max_output_chars: Optional[int] = None,
    max_retries: Optional[int] = None,
    base_delay: Optional[float] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    ping_fn: Optional[Callable[[int], Tuple[bool, Optional[str], str]]] = None,
    runner_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    snapshot_fn: Optional[Callable[[Path], Optional[Dict[str, str]]]] = None,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Run a non-interactive Codex prompt against the XingChi Responses endpoint."""
    mode = normalize_response_mode(response_mode, allowed=VALID_RESPONSE_MODES)
    enforce_prompt_security(prompt, get_api_key(required=False))

    resume_id = resume_session_id.strip() if resume_session_id else None
    if resume_id is not None and not _VALID_SESSION_ID_RE.match(resume_id):
        raise XingChiError(
            f"Invalid resume_session_id '{resume_session_id}'. Expected a valid session identifier.",
            error_type="config_error",
            retryable=False,
        )

    chosen_model = (model or get_default_model()).strip()
    role = (
        mode
        if mode in ROLE_EFFORT_ENV_VARS
        else ("execute" if sandbox in ("workspace-write", "full-access") else None)
    )
    effective_effort = resolve_reasoning_effort(reasoning_effort, role=role)
    effective_timeout = resolve_attempt_timeout(timeout, effective_effort)
    effective_deadline = resolve_overall_deadline(overall_deadline)
    effective_max_chars = resolve_max_output_chars(max_output_chars)
    codex_home = ensure_codex_home()
    target_dir = Path(workdir).expanduser().resolve() if workdir else (codex_home / "scratch_cwd")
    if not target_dir.is_dir():
        raise XingChiError(
            f"Working directory does not exist: {target_dir}",
            error_type="config_error",
            retryable=False,
        )
    validate_writable_workdir(target_dir, sandbox)

    if mode in {"plan", "review"} and (sandbox != "read-only" or resume_id or persist_session):
        raise XingChiError(
            f"response_mode='{mode}' requires a fresh read-only worker (no writable sandbox or session resume).",
            error_type="security_error",
            retryable=False,
        )

    writable = sandbox in ("workspace-write", "full-access")
    do_snapshot = snapshot_fn or capture_workspace_snapshot
    initial_snapshot = do_snapshot(target_dir) if writable else None
    scoped_before = (
        scoped_file_hashes(target_dir, allowed_files)
        if writable and allowed_files and (runner_fn is None or snapshot_fn is not None)
        else None
    )

    with tempfile.TemporaryDirectory(prefix="xingchi_out_") as tmp_dir:
        out_file = Path(tmp_dir) / "last_message.txt"
        if resume_id:
            args: List[str] = [
                "exec",
                "resume",
                *([] if persist_session else ["--ephemeral"]),
                "--skip-git-repo-check",
                "-m",
                chosen_model,
                *_resolve_resume_sandbox_args(sandbox),
                "-o",
                str(out_file),
            ]
        else:
            args = [
                "exec",
                *([] if persist_session else ["--ephemeral"]),
                "--skip-git-repo-check",
                "--color",
                "never",
                *_resolve_sandbox_args(sandbox),
                "-m",
                chosen_model,
                "-C",
                str(target_dir),
                "-o",
                str(out_file),
            ]
        if effective_effort:
            args.extend(["-c", f'model_reasoning_effort="{effective_effort}"'])
        if not web_search:
            args.extend(["-c", 'web_search="disabled"'])
        if mode != "text":
            schema_file = Path(tmp_dir) / "output_schema.json"
            schema_file.write_text(json.dumps(_RESPONSE_SCHEMAS[mode]), encoding="utf-8")
            args.extend(["--output-schema", str(schema_file)])
        for img in images or []:
            img_path = Path(img).expanduser().resolve()
            if not img_path.is_file():
                raise XingChiError(
                    f"Image file not found: {img_path}",
                    error_type="config_error",
                    retryable=False,
                )
            args.extend(["-i", str(img_path)])
        if resume_id:
            args.append(resume_id)
        args.append("-")

        res = _run_codex_command(
            args,
            prompt=prompt,
            workdir=target_dir,
            out_file=out_file,
            timeout=effective_timeout,
            current_effort=effective_effort,
            writable=writable,
            watch_files=watch_files,
            overall_deadline=effective_deadline,
            max_retries=max_retries,
            base_delay=base_delay,
            sleep_fn=sleep_fn,
            ping_fn=ping_fn,
            runner_fn=runner_fn,
            snapshot_fn=snapshot_fn,
            clock_fn=clock_fn,
        )
        res["model"] = chosen_model
        res["reasoning_effort"] = res.get("final_reasoning_effort") or effective_effort
        if writable and (runner_fn is None or snapshot_fn is not None):
            res["workspace_changes"] = collect_git_change_summary(
                target_dir,
                before_snapshot=initial_snapshot,
                allowed_files=allowed_files,
                scoped_before=scoped_before,
                watch_files=watch_files,
            )
        _apply_output_cap(res, codex_home=codex_home, max_chars=effective_max_chars, mode=mode)
        return res


def run_codex_review(
    *,
    workdir: str,
    prompt: Optional[str] = None,
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    response_mode: str = "text",
    uncommitted: bool = True,
    base: Optional[str] = None,
    commit: Optional[str] = None,
    timeout: Optional[int] = None,
    overall_deadline: Optional[int] = None,
    max_output_chars: Optional[int] = None,
    max_retries: Optional[int] = None,
    base_delay: Optional[float] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    ping_fn: Optional[Callable[[int], Tuple[bool, Optional[str], str]]] = None,
    runner_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Run a non-interactive Git review using Codex CLI and XingChi (always independent)."""
    mode = normalize_response_mode(response_mode, allowed=("text", "review"))
    enforce_prompt_security(prompt, get_api_key(required=False))

    chosen_model = (model or get_default_model()).strip()
    effective_effort = resolve_reasoning_effort(reasoning_effort, role="review")
    effective_timeout = resolve_attempt_timeout(timeout, effective_effort)
    effective_deadline = resolve_overall_deadline(overall_deadline)
    effective_max_chars = resolve_max_output_chars(max_output_chars)
    codex_home = ensure_codex_home()
    target_dir = Path(workdir).expanduser().resolve()
    if not target_dir.is_dir():
        raise XingChiError(
            f"Working directory does not exist: {target_dir}",
            error_type="config_error",
            retryable=False,
        )

    with tempfile.TemporaryDirectory(prefix="xingchi_rev_") as tmp_dir:
        out_file = Path(tmp_dir) / "review.txt"
        args: List[str] = [
            "exec",
            "review",
            "--ephemeral",
            "--skip-git-repo-check",
            "-m",
            chosen_model,
            "-o",
            str(out_file),
        ]
        if effective_effort:
            args.extend(["-c", f'model_reasoning_effort="{effective_effort}"'])
        if mode == "review":
            schema_file = Path(tmp_dir) / "review_schema.json"
            schema_file.write_text(json.dumps(_RESPONSE_SCHEMAS["review"]), encoding="utf-8")
            args.extend(["--output-schema", str(schema_file)])
        if commit:
            args.extend(["--commit", commit])
        elif base:
            args.extend(["--base", base])
        elif uncommitted:
            args.append("--uncommitted")

        if prompt:
            args.append("-")

        res = _run_codex_command(
            args,
            prompt=prompt,
            workdir=target_dir,
            out_file=out_file,
            timeout=effective_timeout,
            current_effort=effective_effort,
            writable=False,
            overall_deadline=effective_deadline,
            max_retries=max_retries,
            base_delay=base_delay,
            sleep_fn=sleep_fn,
            ping_fn=ping_fn,
            runner_fn=runner_fn,
            clock_fn=clock_fn,
        )
        res["model"] = chosen_model
        res["reasoning_effort"] = res.get("final_reasoning_effort") or effective_effort
        _apply_output_cap(res, codex_home=codex_home, max_chars=effective_max_chars, mode=mode)
        return res


def validate_verify_command(command: str) -> str:
    """Validate a post-batch verification command against destructive shell patterns."""
    if not isinstance(command, str) or not command.strip():
        raise XingChiError(
            "Each verify_commands entry must be a non-empty string.",
            error_type="config_error",
            retryable=False,
        )
    cleaned = command.strip()
    for name, pattern in _DANGEROUS_CMD_PATTERNS:
        if pattern.search(cleaned):
            raise XingChiError(
                f"Verification command blocked by Security Gate (matched '{name}'): {cleaned}",
                error_type="security_error",
                retryable=False,
            )
    return cleaned


def _run_verify_cmd_once(command: str, workdir: Path, timeout: int) -> Dict[str, Any]:
    """Execute one local verification command in workdir and capture a compact tail."""
    started = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(workdir),
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        combined = "\n".join(p for p in ((proc.stdout or "").strip(), (proc.stderr or "").strip()) if p)
        tail = combined[-1500:] if len(combined) > 1500 else combined
        return {
            "command": command,
            "returncode": proc.returncode,
            "passed": proc.returncode == 0,
            "elapsed_s": round(time.monotonic() - started, 2),
            "output_tail": tail,
        }
    except subprocess.TimeoutExpired as exc:
        out_s = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", errors="replace")
        err_s = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", errors="replace")
        combined = "\n".join(p for p in (out_s.strip(), err_s.strip()) if p)
        tail = (combined[-1200:] + "\n[verification timed out]").strip()
        return {
            "command": command,
            "returncode": 124,
            "passed": False,
            "elapsed_s": round(time.monotonic() - started, 2),
            "output_tail": tail,
        }


def run_verify_commands(
    commands: List[str],
    *,
    workdir: Path,
    deadline_at: Optional[float] = None,
    clock_fn: Callable[[], float] = time.monotonic,
    cmd_runner_fn: Optional[Callable[[str, Path, int], Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Run validated post-batch verification commands sequentially and return compact results."""
    validated = [validate_verify_command(cmd) for cmd in commands]
    runner = cmd_runner_fn or _run_verify_cmd_once
    results: List[Dict[str, Any]] = []
    for cmd in validated:
        cmd_timeout = DEFAULT_VERIFY_CMD_TIMEOUT
        if deadline_at is not None:
            remaining = deadline_at - clock_fn()
            if remaining < 5:
                results.append(
                    {
                        "command": cmd,
                        "returncode": 124,
                        "passed": False,
                        "elapsed_s": 0.0,
                        "output_tail": "Skipped because overall_deadline was reached before verification.",
                    }
                )
                continue
            cmd_timeout = min(DEFAULT_VERIFY_CMD_TIMEOUT, max(5, int(remaining)))
        results.append(runner(cmd, workdir, cmd_timeout))
    return results


def _paths_overlap(p1: str, p2: str) -> bool:
    """Return True if two normalized relative paths are identical or parent/child."""
    return p1 == p2 or p1.startswith(p2 + "/") or p2.startswith(p1 + "/")


def validate_batch_tasks(
    tasks: List[Dict[str, Any]],
    *,
    default_workdir: Path,
    default_sandbox: str,
    api_key: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Validate batch task configs, security gates, and disjoint writable file ownership."""
    if not isinstance(tasks, list) or not tasks:
        raise XingChiError(
            "tasks must be a non-empty list of task objects.",
            error_type="config_error",
            retryable=False,
        )
    if len(tasks) > MAX_BATCH_TASKS:
        raise XingChiError(
            f"Too many batch tasks ({len(tasks)}). Maximum supported is {MAX_BATCH_TASKS}.",
            error_type="config_error",
            retryable=False,
        )

    seen_ids: set[str] = set()
    normalized_tasks: List[Dict[str, Any]] = []
    writable_by_workdir: Dict[Path, List[Tuple[str, List[str]]]] = {}

    for idx, raw in enumerate(tasks, start=1):
        if not isinstance(raw, dict):
            raise XingChiError(
                f"Batch task #{idx} must be an object.",
                error_type="config_error",
                retryable=False,
            )
        task_id = str(raw.get("id") or f"task-{idx}").strip() or f"task-{idx}"
        if task_id in seen_ids:
            raise XingChiError(
                f"Duplicate batch task id '{task_id}'.",
                error_type="config_error",
                retryable=False,
            )
        seen_ids.add(task_id)

        prompt = str(raw.get("prompt") or "").strip()
        if not prompt:
            raise XingChiError(
                f"Batch task '{task_id}' is missing a non-empty prompt.",
                error_type="config_error",
                retryable=False,
            )
        enforce_prompt_security(prompt, api_key=api_key)

        sandbox = str(raw.get("sandbox") or default_sandbox)
        if sandbox not in {"read-only", "workspace-write", "full-access"}:
            raise XingChiError(
                f"Batch task '{task_id}' has invalid sandbox '{sandbox}'.",
                error_type="config_error",
                retryable=False,
            )

        raw_wd = raw.get("workdir")
        target_dir = Path(str(raw_wd)).expanduser().resolve() if raw_wd else default_workdir
        if not target_dir.is_dir():
            raise XingChiError(
                f"Working directory for task '{task_id}' does not exist: {target_dir}",
                error_type="config_error",
                retryable=False,
            )
        validate_writable_workdir(target_dir, sandbox)

        raw_allowed = raw.get("allowed_files")
        allowed_files: Optional[List[str]] = None
        if raw_allowed is not None:
            if not isinstance(raw_allowed, list) or not all(
                isinstance(x, str) and x.strip() for x in raw_allowed
            ):
                raise XingChiError(
                    f"Batch task '{task_id}' allowed_files must be a list of non-empty strings.",
                    error_type="config_error",
                    retryable=False,
                )
            allowed_files = [x.strip() for x in raw_allowed]

        if sandbox in ("workspace-write", "full-access"):
            writable_by_workdir.setdefault(target_dir, []).append((task_id, allowed_files or []))

        normalized_tasks.append(
            {
                **raw,
                "id": task_id,
                "prompt": prompt,
                "sandbox": sandbox,
                "workdir": str(target_dir),
                "allowed_files": allowed_files,
            }
        )

    # Enforce strict disjoint file ownership when multiple writable workers share a workdir.
    for wd, entries in writable_by_workdir.items():
        if len(entries) <= 1:
            continue
        owned: List[Tuple[str, List[str]]] = []
        for task_id, raw_files in entries:
            if not raw_files:
                raise XingChiError(
                    f"Parallel writable task '{task_id}' in {wd} must declare non-empty allowed_files "
                    "to prevent concurrent file conflicts.",
                    error_type="config_error",
                    retryable=False,
                )
            norm_files = _normalize_allowed_entries(raw_files, wd)
            for other_id, other_files in owned:
                for p1 in norm_files:
                    for p2 in other_files:
                        if _paths_overlap(p1, p2):
                            raise XingChiError(
                                f"Parallel writable tasks '{other_id}' and '{task_id}' have overlapping "
                                f"allowed_files: '{p2}' vs '{p1}'. Split into disjoint file sets or run sequentially.",
                                error_type="config_error",
                                retryable=False,
                            )
            owned.append((task_id, norm_files))

    return normalized_tasks


def run_codex_batch(
    tasks: List[Dict[str, Any]],
    *,
    model: Optional[str] = None,
    workdir: Optional[str] = None,
    sandbox: str = "read-only",
    reasoning_effort: Optional[str] = None,
    response_mode: str = "text",
    max_concurrency: Optional[int] = None,
    overall_deadline: Optional[int] = None,
    max_output_chars: Optional[int] = None,
    max_retries: Optional[int] = None,
    verify_commands: Optional[List[str]] = None,
    stagger_delay: float = DEFAULT_BATCH_STAGGER,
    base_delay: Optional[float] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    ping_fn: Optional[Callable[[int], Tuple[bool, Optional[str], str]]] = None,
    runner_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    snapshot_fn: Optional[Callable[[Path], Optional[Dict[str, str]]]] = None,
    clock_fn: Callable[[], float] = time.monotonic,
    cmd_runner_fn: Optional[Callable[[str, Path, int], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run multiple independent XingChi tasks concurrently with safety & verification gates."""
    started = clock_fn()
    effective_concurrency = resolve_max_concurrency(max_concurrency)
    effective_deadline = resolve_overall_deadline(overall_deadline)
    effective_max_chars = resolve_max_output_chars(max_output_chars)
    default_mode = normalize_response_mode(response_mode, allowed=VALID_RESPONSE_MODES)

    validated_verify_cmds: List[str] = []
    if verify_commands:
        if not isinstance(verify_commands, list):
            raise XingChiError(
                "verify_commands must be a list of command strings.",
                error_type="config_error",
                retryable=False,
            )
        validated_verify_cmds = [validate_verify_command(c) for c in verify_commands]

    codex_home = ensure_codex_home()
    default_workdir = Path(workdir).expanduser().resolve() if workdir else (codex_home / "scratch_cwd")
    if not default_workdir.is_dir():
        raise XingChiError(
            f"Working directory does not exist: {default_workdir}",
            error_type="config_error",
            retryable=False,
        )

    api_key = get_api_key(required=False)
    validated_tasks = validate_batch_tasks(
        tasks,
        default_workdir=default_workdir,
        default_sandbox=sandbox,
        api_key=api_key,
    )

    # Track writable workdirs and capture pre-batch snapshots for global scope auditing.
    writable_workdirs: Dict[Path, List[str]] = {}
    writable_counts: Dict[Path, int] = {}
    for task in validated_tasks:
        if task["sandbox"] in ("workspace-write", "full-access"):
            wd = Path(task["workdir"])
            writable_counts[wd] = writable_counts.get(wd, 0) + 1
            writable_workdirs.setdefault(wd, []).extend(task.get("allowed_files") or [])

    do_snapshot = snapshot_fn or capture_workspace_snapshot
    batch_before_snapshots: Dict[Path, Optional[Dict[str, str]]] = {
        wd: do_snapshot(wd) for wd in writable_workdirs
    }
    deadline_at = (started + effective_deadline) if effective_deadline is not None else None
    worker_count = min(effective_concurrency, len(validated_tasks))
    per_task_char_cap = (
        max(1500, effective_max_chars // max(1, len(validated_tasks)))
        if effective_max_chars > 0
        else 0
    )

    def _run_one(idx: int, task: Dict[str, Any]) -> Dict[str, Any]:
        if stagger_delay > 0 and idx > 0:
            sleep_fn(min(2.0, idx * stagger_delay))
        remaining_deadline: Optional[int] = None
        if deadline_at is not None:
            remaining_deadline = max(10, int(deadline_at - clock_fn()))
        wd_path = Path(task["workdir"])
        is_multi_writer = writable_counts.get(wd_path, 0) > 1
        task_allowed = task.get("allowed_files")
        task_mode = task.get("response_mode") or default_mode
        try:
            res = run_codex_ask(
                task["prompt"],
                model=task.get("model") or model,
                workdir=task["workdir"],
                sandbox=task["sandbox"],
                reasoning_effort=task.get("reasoning_effort") or reasoning_effort,
                response_mode=task_mode,
                persist_session=bool(task.get("persist_session", False)),
                resume_session_id=task.get("resume_session_id"),
                allowed_files=task_allowed,
                watch_files=task_allowed if is_multi_writer else None,
                images=task.get("images"),
                web_search=bool(task.get("web_search", True)),
                timeout=task.get("timeout"),
                overall_deadline=remaining_deadline,
                max_output_chars=per_task_char_cap,
                max_retries=task.get("max_retries") if task.get("max_retries") is not None else max_retries,
                base_delay=base_delay,
                sleep_fn=sleep_fn,
                ping_fn=ping_fn,
                runner_fn=runner_fn,
                snapshot_fn=snapshot_fn,
                clock_fn=clock_fn,
            )
            history = res.get("attempt_history") or []
            last_elapsed = history[-1].get("elapsed_s") if history else None
            return {
                "id": task["id"],
                "ok": bool(res.get("ok")),
                "error_type": res.get("error_type"),
                "reason": res.get("reason"),
                "model": res.get("model"),
                "reasoning_effort": res.get("reasoning_effort"),
                "response_mode": res.get("response_mode"),
                "attempts": res.get("attempts", 1),
                "elapsed_s": last_elapsed,
                "output": res.get("output", ""),
                "output_truncated": bool(res.get("output_truncated")),
                "full_output_path": res.get("full_output_path"),
                "session_id": res.get("session_id"),
                "partial_writes_detected": bool(res.get("partial_writes_detected")),
                "partial_changed_files": res.get("partial_changed_files") or [],
                "deadline_exceeded": bool(res.get("deadline_exceeded")),
                "stop_reason": res.get("stop_reason"),
                "effort_fallbacks": res.get("effort_fallbacks") or [],
                "skipped": False,
            }
        except XingChiError as exc:
            return {
                "id": task["id"],
                "ok": False,
                "error_type": exc.error_type,
                "reason": str(exc),
                "model": task.get("model") or model or get_default_model(),
                "reasoning_effort": task.get("reasoning_effort") or reasoning_effort,
                "response_mode": task_mode,
                "attempts": exc.attempts,
                "elapsed_s": 0.0,
                "output": "",
                "output_truncated": False,
                "full_output_path": None,
                "session_id": None,
                "partial_writes_detected": False,
                "partial_changed_files": [],
                "deadline_exceeded": False,
                "stop_reason": None,
                "effort_fallbacks": [],
                "skipped": False,
            }

    # Ramp parallel waves (start at min(4, worker_count), double after clean wave; pause on rate_limit).
    ordered_results: List[Optional[Dict[str, Any]]] = [None] * len(validated_tasks)
    batch_stop_reason: Optional[str] = None
    wave_width = min(4, worker_count)
    cursor = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
        while cursor < len(validated_tasks):
            wave_slice = list(enumerate(validated_tasks[cursor : cursor + wave_width], start=cursor))
            future_map = {
                pool.submit(_run_one, idx - cursor, task): idx for idx, task in wave_slice
            }
            wave_results: List[Dict[str, Any]] = []
            for future in concurrent.futures.as_completed(future_map):
                idx = future_map[future]
                item = future.result()
                ordered_results[idx] = item
                wave_results.append(item)
            cursor += len(wave_slice)
            hit_rate_limit = any(r.get("stop_reason") == "rate_limit" for r in wave_results)
            if hit_rate_limit and cursor < len(validated_tasks):
                batch_stop_reason = "rate_limit"
                for rem_idx in range(cursor, len(validated_tasks)):
                    rem_task = validated_tasks[rem_idx]
                    ordered_results[rem_idx] = {
                        "id": rem_task["id"],
                        "ok": False,
                        "error_type": "transient_network_error",
                        "reason": "Skipped remaining wave after upstream rate_limit (HTTP 429).",
                        "model": rem_task.get("model") or model or get_default_model(),
                        "reasoning_effort": rem_task.get("reasoning_effort") or reasoning_effort,
                        "response_mode": rem_task.get("response_mode") or default_mode,
                        "attempts": 0,
                        "elapsed_s": 0.0,
                        "output": "",
                        "output_truncated": False,
                        "full_output_path": None,
                        "session_id": None,
                        "partial_writes_detected": False,
                        "partial_changed_files": [],
                        "deadline_exceeded": False,
                        "stop_reason": "rate_limit",
                        "effort_fallbacks": [],
                        "skipped": True,
                    }
                break
            wave_width = min(worker_count, wave_width * 2)

    final_results: List[Dict[str, Any]] = [r for r in ordered_results if r is not None]
    succeeded = sum(1 for r in final_results if r["ok"])
    skipped_count = sum(1 for r in final_results if r.get("skipped"))
    failed = len(final_results) - succeeded
    all_tasks_ok = failed == 0

    workspace_changes: Dict[str, Any] = {}
    all_out_of_scope: List[str] = []
    if writable_workdirs and (runner_fn is None or snapshot_fn is not None):
        for wd, union_allowed in writable_workdirs.items():
            summary = collect_git_change_summary(
                wd,
                before_snapshot=batch_before_snapshots.get(wd),
                allowed_files=union_allowed if union_allowed else None,
            )
            workspace_changes[str(wd)] = summary
            all_out_of_scope.extend(summary.get("out_of_scope_files") or [])

    verification_results: List[Dict[str, Any]] = []
    verification_skipped_reason: Optional[str] = None
    all_checks_passed = True
    if validated_verify_cmds:
        if all_tasks_ok:
            verification_results = run_verify_commands(
                validated_verify_cmds,
                workdir=default_workdir,
                deadline_at=deadline_at,
                clock_fn=clock_fn,
                cmd_runner_fn=cmd_runner_fn,
            )
            all_checks_passed = all(c["passed"] for c in verification_results)
        else:
            all_checks_passed = False
            verification_skipped_reason = (
                f"Skipped post-batch verification because {failed} task(s) failed."
            )

    overall_ok = all_tasks_ok and all_checks_passed and not all_out_of_scope
    return {
        "ok": overall_ok,
        "total_tasks": len(final_results),
        "succeeded_tasks": succeeded,
        "failed_tasks": failed,
        "skipped_tasks": skipped_count,
        "stop_reason": batch_stop_reason,
        "max_concurrency": worker_count,
        "elapsed_s": round(clock_fn() - started, 2),
        "all_checks_passed": all_checks_passed,
        "verification_skipped_reason": verification_skipped_reason,
        "verification_results": verification_results,
        "out_of_scope_files": sorted(set(all_out_of_scope)),
        "workspace_changes": workspace_changes,
        "results": final_results,
    }


def run_doctor() -> Dict[str, Any]:
    """Check local runtime prerequisites without leaking secrets."""
    key = get_api_key(required=False)
    codex_exe = None
    codex_err = None
    try:
        codex_exe = find_codex_exe()
    except Exception as exc:
        codex_err = str(exc)

    default_effort_err = None
    default_effort = None
    role_efforts: Dict[str, Optional[str]] = {}
    try:
        default_effort = get_default_effort()
        role_efforts = get_role_efforts()
    except XingChiError as exc:
        default_effort_err = str(exc)

    codex_home = ensure_codex_home()
    info: Dict[str, Any] = {
        "ok": bool(key and codex_exe and not default_effort_err),
        "base_url": get_base_url(),
        "default_model": get_default_model(),
        "default_effort": default_effort,
        "role_efforts": role_efforts,
        "default_effort_error": default_effort_err,
        "supported_reasoning_efforts": list(VALID_REASONING_EFFORTS),
        "supported_response_modes": list(VALID_RESPONSE_MODES),
        "api_key": mask_key(key),
        "codex_exe": codex_exe,
        "codex_error": codex_err,
        "codex_home": str(codex_home),
        "config_toml": str(codex_home / "config.toml"),
        "runs_dir": str(codex_home / "runs"),
        "default_max_retries": DEFAULT_MAX_RETRIES,
        "default_attempt_timeout": DEFAULT_ATTEMPT_TIMEOUT,
        "default_deep_attempt_timeout": resolve_attempt_timeout(None, "ultra"),
        "default_overall_deadline": resolve_overall_deadline(None),
        "default_max_output_chars": resolve_max_output_chars(None),
        "default_max_concurrency": resolve_max_concurrency(None),
        "max_allowed_concurrency": MAX_ALLOWED_CONCURRENCY,
        "timeout_fallback_effort_mode": os.environ.get("XINGCHI_TIMEOUT_FALLBACK_EFFORT", "auto").strip() or "auto",
    }
    if sys.platform == "win32":
        info["windows_sandbox_note"] = (
            "Windows native workspace-write requires Windows Sandbox ACLs; "
            "routine writable runs in /xingchi-orchestrator use full-access after passing the Security Gate."
        )
    return info


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _cmd_models(args: argparse.Namespace) -> int:
    items = fetch_models(search=args.search, max_retries=args.max_retries)
    if args.json:
        _print_json(items)
        return 0
    if not items:
        print("No models found.")
        return 0
    print(f"Found {len(items)} model(s):")
    for item in items:
        if isinstance(item, dict):
            mid = item.get("id", "<unknown>")
            display = item.get("display_name")
            owner = item.get("owned_by")
            meta = ", ".join(x for x in [display, owner] if x and x != mid)
            print(f"- {mid}" + (f" ({meta})" if meta else ""))
        else:
            print(f"- {item}")
    return 0


def _cmd_ask(args: argparse.Namespace) -> int:
    prompt = args.prompt
    if args.prompt_file:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    elif prompt == "-":
        prompt = sys.stdin.read()
    if not prompt or not prompt.strip():
        raise XingChiError(
            "Provide a non-empty prompt via --prompt or --prompt-file.",
            error_type="config_error",
        )

    workdir = args.workdir or os.getcwd()
    res = run_codex_ask(
        prompt,
        model=args.model,
        workdir=workdir,
        sandbox=args.sandbox,
        reasoning_effort=args.effort,
        response_mode=args.mode,
        persist_session=args.persist_session,
        resume_session_id=args.resume,
        allowed_files=args.allow_file,
        images=args.image,
        web_search=not args.no_search,
        timeout=args.timeout,
        overall_deadline=args.overall_deadline,
        max_output_chars=args.max_output_chars,
        max_retries=args.max_retries,
    )
    if args.json:
        _print_json(res)
    else:
        if res["ok"] and res["output"]:
            print(res["output"])
        else:
            err_msg = res.get("reason") or res.get("stderr") or res.get("output") or "Unknown error"
            sys.stderr.write(f"[{res.get('error_type')}] {err_msg}\n")
    return 0 if res["ok"] else (res["returncode"] or 1)


def _cmd_review(args: argparse.Namespace) -> int:
    workdir = args.workdir or os.getcwd()
    res = run_codex_review(
        workdir=workdir,
        prompt=args.prompt,
        model=args.model,
        reasoning_effort=args.effort,
        response_mode=args.mode,
        uncommitted=not (args.base or args.commit),
        base=args.base,
        commit=args.commit,
        timeout=args.timeout,
        overall_deadline=args.overall_deadline,
        max_output_chars=args.max_output_chars,
        max_retries=args.max_retries,
    )
    if args.json:
        _print_json(res)
    else:
        if res["ok"] and res["output"]:
            print(res["output"])
        else:
            err_msg = res.get("reason") or res.get("stderr") or res.get("output") or "Unknown error"
            sys.stderr.write(f"[{res.get('error_type')}] {err_msg}\n")
    return 0 if res["ok"] else (res["returncode"] or 1)


def _cmd_batch(args: argparse.Namespace) -> int:
    raw_tasks = args.tasks_json
    if args.tasks_file:
        raw_tasks = Path(args.tasks_file).read_text(encoding="utf-8")
    elif raw_tasks == "-":
        raw_tasks = sys.stdin.read()
    if not raw_tasks or not raw_tasks.strip():
        raise XingChiError(
            "Provide tasks JSON array via --tasks-file or --tasks-json.",
            error_type="config_error",
        )
    try:
        parsed_tasks = json.loads(raw_tasks)
    except ValueError as exc:
        raise XingChiError(
            f"Invalid tasks JSON: {exc}",
            error_type="config_error",
        ) from exc

    workdir = args.workdir or os.getcwd()
    res = run_codex_batch(
        parsed_tasks,
        model=args.model,
        workdir=workdir,
        sandbox=args.sandbox,
        reasoning_effort=args.effort,
        response_mode=args.mode,
        max_concurrency=args.max_concurrency,
        overall_deadline=args.overall_deadline,
        max_output_chars=args.max_output_chars,
        max_retries=args.max_retries,
        verify_commands=args.verify_cmd,
    )
    _print_json(res)
    return 0 if res["ok"] else 1


def _cmd_doctor(_args: argparse.Namespace) -> int:
    info = run_doctor()
    _print_json(info)
    return 0 if info["ok"] else 1


def _add_common_exec_args(parser: argparse.ArgumentParser) -> None:
    """Register shared --effort, --timeout, deadline, output cap, and retry flags."""
    parser.add_argument(
        "--effort",
        choices=list(VALID_REASONING_EFFORTS),
        help="Optional reasoning effort override (low, medium, high, xhigh, max, ultra)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help=(
            f"Per-attempt timeout seconds (default: {DEFAULT_ATTEMPT_TIMEOUT}, "
            f"or {DEFAULT_DEEP_ATTEMPT_TIMEOUT} for max/ultra)"
        ),
    )
    parser.add_argument(
        "--overall-deadline",
        type=int,
        default=None,
        help=f"Cumulative timeout seconds across retries (default: {DEFAULT_OVERALL_DEADLINE})",
    )
    parser.add_argument(
        "--max-output-chars",
        type=int,
        default=None,
        help=f"Archive full output and truncate above N chars (default: {DEFAULT_MAX_OUTPUT_CHARS}, 0 disables)",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=None,
        help=f"Max transient retries (default: {DEFAULT_MAX_RETRIES})",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="XingChi API helper (gpt-6.1-sol via official Codex CLI)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_models = sub.add_parser("models", help="List available XingChi models (GET /v1/models)")
    p_models.add_argument("--search", help="Case-insensitive filter")
    p_models.add_argument(
        "--max-retries",
        type=int,
        default=None,
        help=f"Max transient retries (default: {DEFAULT_MAX_RETRIES})",
    )
    p_models.add_argument("--json", action="store_true", help="Output JSON")
    p_models.set_defaults(func=_cmd_models)

    p_ask = sub.add_parser("ask", help="Send a prompt to gpt-6.1-sol via Codex CLI")
    p_ask.add_argument("--prompt", help="Prompt text (use '-' to read from stdin)")
    p_ask.add_argument("--prompt-file", help="Read prompt text from file")
    p_ask.add_argument("--model", default=None, help=f"Model ID (default: {DEFAULT_MODEL})")
    p_ask.add_argument("--workdir", help="Working directory for inspection or edits")
    p_ask.add_argument(
        "--sandbox",
        default="read-only",
        choices=["read-only", "workspace-write", "full-access"],
        help="Codex sandbox policy (default: read-only; full-access maps to danger-full-access)",
    )
    p_ask.add_argument(
        "--mode",
        default="text",
        choices=list(VALID_RESPONSE_MODES),
        help="Output mode/schema enforcement (default: text)",
    )
    p_ask.add_argument(
        "--persist-session",
        action="store_true",
        help="Persist Codex session so follow-up calls can pass --resume",
    )
    p_ask.add_argument("--resume", help="Resume a prior Codex session ID")
    p_ask.add_argument(
        "--allow-file",
        action="append",
        help="Allowed relative/repo file path for post-run scope auditing (repeatable)",
    )
    p_ask.add_argument("--image", action="append", help="Attach image file path (repeatable)")
    p_ask.add_argument("--no-search", action="store_true", help="Disable live web search")
    _add_common_exec_args(p_ask)
    p_ask.add_argument("--json", action="store_true", help="Output structured JSON")
    p_ask.set_defaults(func=_cmd_ask)

    p_rev = sub.add_parser("review", help="Review git changes with gpt-6.1-sol")
    p_rev.add_argument("--workdir", help="Git repository root (default: cwd)")
    p_rev.add_argument("--prompt", help="Optional custom review instructions")
    p_rev.add_argument("--model", default=None, help=f"Model ID (default: {DEFAULT_MODEL})")
    p_rev.add_argument("--base", help="Review diff against base branch")
    p_rev.add_argument("--commit", help="Review a specific commit SHA")
    p_rev.add_argument(
        "--mode",
        default="text",
        choices=["text", "review"],
        help="Output mode/schema enforcement (default: text)",
    )
    _add_common_exec_args(p_rev)
    p_rev.add_argument("--json", action="store_true", help="Output structured JSON")
    p_rev.set_defaults(func=_cmd_review)

    p_batch = sub.add_parser(
        "batch", help="Run multiple independent XingChi tasks in parallel with verification"
    )
    p_batch.add_argument("--tasks-file", help="Path to JSON file containing an array of task objects")
    p_batch.add_argument("--tasks-json", help="Inline JSON array of task objects (use '-' for stdin)")
    p_batch.add_argument("--workdir", help="Default working directory (default: cwd)")
    p_batch.add_argument("--model", default=None, help=f"Default model ID (default: {DEFAULT_MODEL})")
    p_batch.add_argument(
        "--sandbox",
        default="read-only",
        choices=["read-only", "workspace-write", "full-access"],
        help="Default sandbox policy for tasks (default: read-only)",
    )
    p_batch.add_argument(
        "--mode",
        default="text",
        choices=list(VALID_RESPONSE_MODES),
        help="Default response_mode schema for tasks (default: text)",
    )
    p_batch.add_argument(
        "--max-concurrency",
        type=int,
        default=None,
        help=f"Max parallel XingChi agents (1..{MAX_ALLOWED_CONCURRENCY}, default: {DEFAULT_MAX_CONCURRENCY})",
    )
    p_batch.add_argument(
        "--verify-cmd",
        action="append",
        help="Post-batch integration verification command to run after all tasks succeed (repeatable)",
    )
    _add_common_exec_args(p_batch)
    p_batch.add_argument("--json", action="store_true", help="Output structured JSON")
    p_batch.set_defaults(func=_cmd_batch)

    p_doc = sub.add_parser("doctor", help="Verify Codex CLI, CODEX_HOME, and XINGCHI_API_KEY")
    p_doc.set_defaults(func=_cmd_doctor)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except XingChiError as exc:
        if getattr(args, "json", False):
            _print_json(exc.to_dict())
        else:
            sys.stderr.write(f"[{exc.error_type}] {exc}\n")
        return 1
    except Exception as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
