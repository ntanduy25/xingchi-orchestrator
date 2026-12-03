#!/usr/bin/env python3
"""Helper CLI and shared runtime for the XingChi Antigravity plugin.

Uses the official Codex CLI (`codex exec`) with an isolated CODEX_HOME so
requests to https://api.xingchiapi.com/v1 comply with the provider's Responses
API and client allowlist without modifying the user's primary ~/.codex setup.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_BASE_URL = "https://api.xingchiapi.com/v1"
DEFAULT_MODEL = "gpt-6.1-sol"
ACTOR_HEADER_VALUE = "local-image-extension"

DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_DELAY = 1.5
DEFAULT_MAX_DELAY = 20.0
DEFAULT_ATTEMPT_TIMEOUT = 120
DEFAULT_DEEP_ATTEMPT_TIMEOUT = 300
VALID_REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
DEEP_REASONING_EFFORTS = {"max", "ultra"}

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


def resolve_reasoning_effort(reasoning_effort: Optional[str]) -> Optional[str]:
    """Resolve explicit reasoning effort or fall back to XINGCHI_DEFAULT_EFFORT."""
    explicit = normalize_reasoning_effort(reasoning_effort)
    return explicit if explicit is not None else get_default_effort()


def resolve_attempt_timeout(timeout: Optional[int], reasoning_effort: Optional[str]) -> int:
    """Resolve per-attempt timeout, giving deep reasoning efforts a larger default."""
    if timeout is not None:
        return max(1, int(timeout))
    if reasoning_effort in DEEP_REASONING_EFFORTS:
        return DEFAULT_DEEP_ATTEMPT_TIMEOUT
    return DEFAULT_ATTEMPT_TIMEOUT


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
    """Ensure the isolated CODEX_HOME exists with a secret-free HTTPS config.toml."""
    codex_home = get_codex_home()
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / "scratch_cwd").mkdir(parents=True, exist_ok=True)

    base_url = get_base_url()
    default_model = get_default_model()
    config_text = (
        f'model_provider = "OpenAI"\n'
        f'model = "{default_model}"\n'
        f'review_model = "{default_model}"\n'
        f'web_search = "live"\n\n'
        f'[model_providers.OpenAI]\n'
        f'name = "OpenAI"\n'
        f'base_url = "{base_url}"\n'
        f'model_catalog_url = "{base_url}/models"\n'
        f'wire_api = "responses"\n'
        f'requires_openai_auth = false\n'
        f'env_key = "XINGCHI_API_KEY"\n'
        f'http_headers = {{ "x-openai-actor-authorization" = "{ACTOR_HEADER_VALUE}" }}\n'
    )
    cfg_path = codex_home / "config.toml"
    if not cfg_path.exists() or cfg_path.read_text(encoding="utf-8") != config_text:
        cfg_path.write_text(config_text, encoding="utf-8")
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


def _extract_reason(text: str, fallback: str) -> str:
    """Return the most informative error line from Codex stderr/stdout."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if any(tok in ln.lower() for tok in ("error", "failed", "timeout", "timed out", "http", "429", "50")):
            return ln[:400]
    return lines[-1][:400] if lines else fallback


def _build_codex_env(codex_home: Path, api_key: str) -> Dict[str, str]:
    """Create a fresh subprocess environment for isolated XingChi execution."""
    env = os.environ.copy()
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
            [codex_exe, *args],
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

    if not timed_out and returncode == 0 and not suspicious_missing_out and (has_out_file or output):
        return {
            "ok": True,
            "returncode": 0,
            "error_type": None,
            "retryable": False,
            "reason": None,
            "output": output,
            "stderr": stderr,
            "elapsed_s": elapsed,
        }

    error_type, reason = classify_codex_failure(
        returncode,
        stderr,
        output=output,
        has_out_file=has_out_file,
        timed_out=timed_out,
    )
    return {
        "ok": False,
        "returncode": returncode if returncode is not None else 124,
        "error_type": error_type,
        "retryable": error_type == "transient_network_error",
        "reason": reason,
        "output": output,
        "stderr": stderr,
        "elapsed_s": elapsed,
    }


def _run_codex_command(
    args: List[str],
    *,
    prompt: Optional[str],
    workdir: Path,
    out_file: Path,
    timeout: int,
    max_retries: Optional[int] = None,
    base_delay: Optional[float] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    ping_fn: Optional[Callable[[int], Tuple[bool, Optional[str], str]]] = None,
    runner_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Execute a codex subcommand with transient retry, jitter backoff, and ping."""
    api_key = get_api_key(required=True) or ""
    codex_home = ensure_codex_home()
    codex_exe = find_codex_exe()

    retries = _get_int_env("XINGCHI_MAX_RETRIES", DEFAULT_MAX_RETRIES) if max_retries is None else max(0, max_retries)
    delay_base = _get_float_env("XINGCHI_RETRY_BASE_DELAY", DEFAULT_BASE_DELAY) if base_delay is None else max(0.0, base_delay)
    run_once = runner_fn or _run_codex_once
    do_ping = ping_fn or ping_endpoint

    attempt_history: List[Dict[str, Any]] = []
    last_res: Dict[str, Any] = {}

    for attempt_idx in range(retries + 1):
        res = run_once(
            args,
            prompt=prompt,
            workdir=workdir,
            out_file=out_file,
            timeout=timeout,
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
        }
        attempt_history.append(attempt_entry)

        if res.get("ok"):
            return {
                "ok": True,
                "returncode": 0,
                "error_type": None,
                "retryable": False,
                "retries_exhausted": False,
                "attempts": attempt_idx + 1,
                "attempt_history": attempt_history,
                "output": res.get("output", ""),
                "stderr": res.get("stderr", ""),
                "workdir": str(workdir),
            }

        is_retryable = bool(res.get("retryable")) and res.get("error_type") == "transient_network_error"
        if not is_retryable or attempt_idx >= retries:
            return {
                "ok": False,
                "returncode": res.get("returncode", 1),
                "error_type": res.get("error_type", "execution_error"),
                "retryable": is_retryable,
                "retries_exhausted": is_retryable and attempt_idx >= retries,
                "attempts": attempt_idx + 1,
                "attempt_history": attempt_history,
                "reason": res.get("reason"),
                "output": res.get("output", ""),
                "stderr": res.get("stderr", ""),
                "workdir": str(workdir),
            }

        delay = compute_backoff_delay(attempt_idx, base_delay=delay_base)
        sys.stderr.write(
            f"[xingchi] Attempt {attempt_idx + 1}/{retries + 1} failed with "
            f"{res.get('error_type')}: {res.get('reason')}. "
            f"Waiting {delay:.2f}s before clean reconnect...\n"
        )
        sleep_fn(delay)

        # Re-verify HTTPS connectivity cleanly before spawning a fresh codex session.
        ensure_codex_home()
        ping_ok, ping_err_type, ping_msg = do_ping(min(10, timeout))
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
                    "attempts": attempt_idx + 1,
                    "attempt_history": attempt_history,
                    "reason": ping_msg,
                    "output": res.get("output", ""),
                    "stderr": res.get("stderr", ""),
                    "workdir": str(workdir),
                }

    return {
        "ok": False,
        "returncode": last_res.get("returncode", 1),
        "error_type": last_res.get("error_type", "execution_error"),
        "retryable": False,
        "retries_exhausted": True,
        "attempts": len(attempt_history),
        "attempt_history": attempt_history,
        "reason": last_res.get("reason"),
        "output": last_res.get("output", ""),
        "stderr": last_res.get("stderr", ""),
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


def run_codex_ask(
    prompt: str,
    *,
    model: Optional[str] = None,
    workdir: Optional[str] = None,
    sandbox: str = "read-only",
    reasoning_effort: Optional[str] = None,
    images: Optional[List[str]] = None,
    web_search: bool = True,
    timeout: Optional[int] = None,
    max_retries: Optional[int] = None,
    base_delay: Optional[float] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    ping_fn: Optional[Callable[[int], Tuple[bool, Optional[str], str]]] = None,
    runner_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run a non-interactive Codex prompt against the XingChi Responses endpoint."""
    chosen_model = (model or get_default_model()).strip()
    effective_effort = resolve_reasoning_effort(reasoning_effort)
    effective_timeout = resolve_attempt_timeout(timeout, effective_effort)
    codex_home = ensure_codex_home()
    target_dir = Path(workdir).expanduser().resolve() if workdir else (codex_home / "scratch_cwd")
    if not target_dir.is_dir():
        raise XingChiError(
            f"Working directory does not exist: {target_dir}",
            error_type="config_error",
            retryable=False,
        )

    with tempfile.TemporaryDirectory(prefix="xingchi_out_") as tmp_dir:
        out_file = Path(tmp_dir) / "last_message.txt"
        args: List[str] = [
            "exec",
            "--ephemeral",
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
        for img in images or []:
            img_path = Path(img).expanduser().resolve()
            if not img_path.is_file():
                raise XingChiError(
                    f"Image file not found: {img_path}",
                    error_type="config_error",
                    retryable=False,
                )
            args.extend(["-i", str(img_path)])
        args.append("-")

        res = _run_codex_command(
            args,
            prompt=prompt,
            workdir=target_dir,
            out_file=out_file,
            timeout=effective_timeout,
            max_retries=max_retries,
            base_delay=base_delay,
            sleep_fn=sleep_fn,
            ping_fn=ping_fn,
            runner_fn=runner_fn,
        )
        res["model"] = chosen_model
        res["reasoning_effort"] = effective_effort
        return res


def run_codex_review(
    *,
    workdir: str,
    prompt: Optional[str] = None,
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    uncommitted: bool = True,
    base: Optional[str] = None,
    commit: Optional[str] = None,
    timeout: Optional[int] = None,
    max_retries: Optional[int] = None,
    base_delay: Optional[float] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    ping_fn: Optional[Callable[[int], Tuple[bool, Optional[str], str]]] = None,
    runner_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run a non-interactive Git review using Codex CLI and XingChi."""
    chosen_model = (model or get_default_model()).strip()
    effective_effort = resolve_reasoning_effort(reasoning_effort)
    effective_timeout = resolve_attempt_timeout(timeout, effective_effort)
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
            max_retries=max_retries,
            base_delay=base_delay,
            sleep_fn=sleep_fn,
            ping_fn=ping_fn,
            runner_fn=runner_fn,
        )
        res["model"] = chosen_model
        res["reasoning_effort"] = effective_effort
        return res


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
    try:
        default_effort = get_default_effort()
    except XingChiError as exc:
        default_effort_err = str(exc)

    codex_home = ensure_codex_home()
    return {
        "ok": bool(key and codex_exe and not default_effort_err),
        "base_url": get_base_url(),
        "default_model": get_default_model(),
        "default_effort": default_effort,
        "default_effort_error": default_effort_err,
        "supported_reasoning_efforts": list(VALID_REASONING_EFFORTS),
        "api_key": mask_key(key),
        "codex_exe": codex_exe,
        "codex_error": codex_err,
        "codex_home": str(codex_home),
        "config_toml": str(codex_home / "config.toml"),
        "default_max_retries": DEFAULT_MAX_RETRIES,
        "default_attempt_timeout": DEFAULT_ATTEMPT_TIMEOUT,
        "default_deep_attempt_timeout": DEFAULT_DEEP_ATTEMPT_TIMEOUT,
    }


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
        images=args.image,
        web_search=not args.no_search,
        timeout=args.timeout,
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
        uncommitted=not (args.base or args.commit),
        base=args.base,
        commit=args.commit,
        timeout=args.timeout,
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


def _cmd_doctor(_args: argparse.Namespace) -> int:
    info = run_doctor()
    _print_json(info)
    return 0 if info["ok"] else 1


def _add_effort_and_timeout_args(parser: argparse.ArgumentParser) -> None:
    """Register shared --effort and --timeout flags on Codex execution commands."""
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
    p_ask.add_argument("--image", action="append", help="Attach image file path (repeatable)")
    p_ask.add_argument("--no-search", action="store_true", help="Disable live web search")
    _add_effort_and_timeout_args(p_ask)
    p_ask.add_argument(
        "--max-retries",
        type=int,
        default=None,
        help=f"Max transient retries (default: {DEFAULT_MAX_RETRIES})",
    )
    p_ask.add_argument("--json", action="store_true", help="Output structured JSON")
    p_ask.set_defaults(func=_cmd_ask)

    p_rev = sub.add_parser("review", help="Review git changes with gpt-6.1-sol")
    p_rev.add_argument("--workdir", help="Git repository root (default: cwd)")
    p_rev.add_argument("--prompt", help="Optional custom review instructions")
    p_rev.add_argument("--model", default=None, help=f"Model ID (default: {DEFAULT_MODEL})")
    p_rev.add_argument("--base", help="Review diff against base branch")
    p_rev.add_argument("--commit", help="Review a specific commit SHA")
    _add_effort_and_timeout_args(p_rev)
    p_rev.add_argument(
        "--max-retries",
        type=int,
        default=None,
        help=f"Max transient retries (default: {DEFAULT_MAX_RETRIES})",
    )
    p_rev.add_argument("--json", action="store_true", help="Output structured JSON")
    p_rev.set_defaults(func=_cmd_review)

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
