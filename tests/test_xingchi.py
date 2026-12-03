#!/usr/bin/env python3
"""Unit tests for XingChi runtime, security gates, schemas, and MCP server."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "xingchi-api" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import xingchi  # noqa: E402
import xingchi_mcp  # noqa: E402


class XingChiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env_backup = os.environ.copy()
        self._tmp = tempfile.TemporaryDirectory(prefix="xingchi_test_")
        self.tmp_path = Path(self._tmp.name)
        os.environ["XINGCHI_CODEX_HOME"] = str(self.tmp_path / "codex_home")
        os.environ["XINGCHI_API_KEY"] = "sk-test-unit-placeholder-000000000000000000"
        for k in (
            "XINGCHI_DEFAULT_EFFORT",
            "XINGCHI_PLAN_EFFORT",
            "XINGCHI_EXEC_EFFORT",
            "XINGCHI_REVIEW_EFFORT",
            "XINGCHI_OVERALL_DEADLINE",
            "XINGCHI_MAX_OUTPUT_CHARS",
        ):
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._env_backup)
        self._tmp.cleanup()

    def test_role_based_effort_and_timeout_resolution(self) -> None:
        os.environ["XINGCHI_DEFAULT_EFFORT"] = "high"
        os.environ["XINGCHI_PLAN_EFFORT"] = "ultra"
        os.environ["XINGCHI_REVIEW_EFFORT"] = "xhigh"

        self.assertEqual(xingchi.resolve_reasoning_effort(None, role="plan"), "ultra")
        self.assertEqual(xingchi.resolve_reasoning_effort(None, role="execute"), "high")
        self.assertEqual(xingchi.resolve_reasoning_effort(None, role="review"), "xhigh")
        self.assertEqual(xingchi.resolve_reasoning_effort("low", role="plan"), "low")

        self.assertEqual(xingchi.resolve_attempt_timeout(None, "high"), 120)
        self.assertEqual(xingchi.resolve_attempt_timeout(None, "max"), 300)
        self.assertEqual(xingchi.resolve_attempt_timeout(None, "ultra"), 300)
        self.assertEqual(xingchi.resolve_attempt_timeout(90, "ultra"), 90)

        with self.assertRaises(xingchi.XingChiError) as ctx:
            xingchi.normalize_reasoning_effort("invalid")
        self.assertEqual(ctx.exception.error_type, "config_error")

    def test_strict_response_schemas(self) -> None:
        def assert_strict_object(node: dict) -> None:
            if node.get("type") == "object":
                self.assertIs(node.get("additionalProperties"), False)
                props = set(node.get("properties", {}).keys())
                self.assertEqual(set(node.get("required", [])), props)
                for child in node.get("properties", {}).values():
                    assert_strict_object(child)
            elif node.get("type") == "array" and isinstance(node.get("items"), dict):
                assert_strict_object(node["items"])

        for mode in ("plan", "execute", "review"):
            self.assertIn(mode, xingchi._RESPONSE_SCHEMAS)
            assert_strict_object(xingchi._RESPONSE_SCHEMAS[mode])

    def test_secret_scanner_and_prompt_security_gate(self) -> None:
        clean_prompt = "Refactor auth.py to validate token expiry and return 401 on expired JWT."
        self.assertEqual(xingchi.scan_prompt_for_secrets(clean_prompt), [])
        xingchi.enforce_prompt_security(clean_prompt)

        fake_sk = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
        fake_gh = "ghp_abcdefghijklmnopqrstuvwxyz123456"
        fake_pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIE..."
        for label, bad_prompt, expected_rule in (
            ("sk", f"Here is key {fake_sk}", "sk_api_key"),
            ("gh", f"Token: {fake_gh}", "github_token"),
            ("pem", bad_pem := fake_pem, "pem_private_key"),
            ("active", f"Use {os.environ['XINGCHI_API_KEY']}", "active_xingchi_api_key"),
        ):
            with self.subTest(label=label):
                with self.assertRaises(xingchi.XingChiError) as ctx:
                    xingchi.enforce_prompt_security(
                        bad_prompt, api_key=os.environ["XINGCHI_API_KEY"]
                    )
                self.assertEqual(ctx.exception.error_type, "security_error")
                self.assertIn(expected_rule, str(ctx.exception))
                self.assertNotIn(fake_sk, str(ctx.exception))
                self.assertNotIn(fake_gh, str(ctx.exception))
                self.assertNotIn(os.environ["XINGCHI_API_KEY"], str(ctx.exception))

    def test_writable_workdir_boundary_guard(self) -> None:
        home = Path.home().resolve()
        ssh_dir = home / ".ssh"
        root = Path(self.tmp_path.anchor)

        for bad_dir in (root, home, ssh_dir):
            # read-only is allowed to inspect; writable must be blocked
            xingchi.validate_writable_workdir(bad_dir, "read-only")
            with self.assertRaises(xingchi.XingChiError) as ctx:
                xingchi.validate_writable_workdir(bad_dir, "full-access")
            self.assertEqual(ctx.exception.error_type, "security_error")

        if sys.platform == "win32":
            win_sys = Path(os.environ.get("SystemRoot", r"C:\Windows"))
            with self.assertRaises(xingchi.XingChiError) as ctx:
                xingchi.validate_writable_workdir(win_sys, "workspace-write")
            self.assertEqual(ctx.exception.error_type, "security_error")
        else:
            with self.assertRaises(xingchi.XingChiError) as ctx:
                xingchi.validate_writable_workdir(Path("/etc"), "workspace-write")
            self.assertEqual(ctx.exception.error_type, "security_error")

        safe_dir = self.tmp_path / "repo"
        safe_dir.mkdir()
        xingchi.validate_writable_workdir(safe_dir, "full-access")

    def test_dirty_workspace_stops_retry_while_clean_retries(self) -> None:
        workdir = self.tmp_path / "repo"
        workdir.mkdir()
        out_file = self.tmp_path / "out.txt"

        # Dirty delta during writable attempt -> must stop immediately at attempt 1
        snapshots = iter(
            [
                {"a.py": "M |hash1"},
                {"a.py": "M |hash2_changed"},
            ]
        )
        calls = {"n": 0}

        def failing_runner(*_args, **_kwargs):
            calls["n"] += 1
            return {
                "ok": False,
                "returncode": 1,
                "error_type": "transient_network_error",
                "retryable": True,
                "reason": "stream disconnected",
                "output": "",
                "stderr": "session id: 11111111-2222-3333-4444-555555555555",
                "session_id": "11111111-2222-3333-4444-555555555555",
                "elapsed_s": 1.0,
            }

        with patch.object(xingchi, "find_codex_exe", return_value="codex"):
            res = xingchi._run_codex_command(
                ["exec"],
                prompt="hi",
                workdir=workdir,
                out_file=out_file,
                timeout=60,
                writable=True,
                max_retries=3,
                base_delay=0.0,
                sleep_fn=lambda _d: None,
                ping_fn=lambda _t: (True, None, "ok"),
                runner_fn=failing_runner,
                snapshot_fn=lambda _wd: next(snapshots),
            )
        self.assertFalse(res["ok"])
        self.assertEqual(calls["n"], 1)
        self.assertTrue(res["partial_writes_detected"])
        self.assertEqual(res["partial_changed_files"], ["a.py"])
        self.assertFalse(res["retryable"])

        # Clean snapshot delta -> retries and succeeds on attempt 2
        clean_calls = {"n": 0}

        def flaky_runner(*_args, **_kwargs):
            clean_calls["n"] += 1
            if clean_calls["n"] == 1:
                return {
                    "ok": False,
                    "returncode": 1,
                    "error_type": "transient_network_error",
                    "retryable": True,
                    "reason": "timeout",
                    "output": "",
                    "stderr": "",
                    "session_id": None,
                    "elapsed_s": 1.0,
                }
            return {
                "ok": True,
                "returncode": 0,
                "error_type": None,
                "retryable": False,
                "reason": None,
                "output": "recovered",
                "stderr": "",
                "session_id": "22222222-2222-3333-4444-555555555555",
                "elapsed_s": 0.5,
            }

        with patch.object(xingchi, "find_codex_exe", return_value="codex"):
            res_ok = xingchi._run_codex_command(
                ["exec"],
                prompt="hi",
                workdir=workdir,
                out_file=out_file,
                timeout=60,
                writable=True,
                max_retries=3,
                base_delay=0.0,
                sleep_fn=lambda _d: None,
                ping_fn=lambda _t: (True, None, "ok"),
                runner_fn=flaky_runner,
                snapshot_fn=lambda _wd: {"a.py": "M |hash1"},
            )
        self.assertTrue(res_ok["ok"])
        self.assertEqual(clean_calls["n"], 2)
        self.assertEqual(res_ok["output"], "recovered")

    def test_overall_deadline_cutoff(self) -> None:
        workdir = self.tmp_path / "repo"
        workdir.mkdir()
        out_file = self.tmp_path / "out.txt"
        now = {"t": 100.0}

        def fake_clock() -> float:
            return now["t"]

        def slow_runner(*_args, **_kwargs):
            now["t"] += 26.0
            return {
                "ok": False,
                "returncode": 124,
                "error_type": "transient_network_error",
                "retryable": True,
                "reason": "timed out",
                "output": "",
                "stderr": "",
                "session_id": None,
                "elapsed_s": 26.0,
            }

        with patch.object(xingchi, "find_codex_exe", return_value="codex"):
            res = xingchi._run_codex_command(
                ["exec"],
                prompt="hi",
                workdir=workdir,
                out_file=out_file,
                timeout=30,
                overall_deadline=30,
                max_retries=3,
                base_delay=2.0,
                sleep_fn=lambda _d: None,
                ping_fn=lambda _t: (True, None, "ok"),
                runner_fn=slow_runner,
                clock_fn=fake_clock,
            )
        self.assertFalse(res["ok"])
        self.assertTrue(res["deadline_exceeded"])
        self.assertTrue(res["retries_exhausted"])
        self.assertEqual(res["attempts"], 1)

    def test_output_truncation_and_archive(self) -> None:
        codex_home = xingchi.ensure_codex_home()
        long_text = ("A" * 1500) + "\nMIDDLE\n" + ("Z" * 1500)
        compact, truncated, archive_path = xingchi.truncate_and_archive_output(
            long_text, codex_home=codex_home, max_chars=800
        )
        self.assertTrue(truncated)
        self.assertIsNotNone(archive_path)
        self.assertTrue(Path(archive_path).is_file())
        self.assertEqual(Path(archive_path).read_text(encoding="utf-8"), long_text)
        self.assertIn("saved full output to:", compact)
        self.assertLess(len(compact), len(long_text))

    def test_session_extraction_and_resume_flags(self) -> None:
        banner = "OpenAI Codex v0.169.0\nsession id: 01a23b91-d325-7db1-851b-f86f08b7cc53\n"
        self.assertEqual(
            xingchi.extract_session_id(banner), "01a23b91-d325-7db1-851b-f86f08b7cc53"
        )

        workdir = self.tmp_path / "repo"
        workdir.mkdir()
        captured_args = []

        def mock_runner(args, **_kwargs):
            captured_args.append(list(args))
            return {
                "ok": True,
                "returncode": 0,
                "error_type": None,
                "retryable": False,
                "reason": None,
                "output": "done",
                "stderr": banner,
                "session_id": "01a23b91-d325-7db1-851b-f86f08b7cc53",
                "elapsed_s": 0.2,
            }

        with patch.object(xingchi, "find_codex_exe", return_value="codex"):
            res1 = xingchi.run_codex_ask(
                "step 1",
                workdir=str(workdir),
                sandbox="full-access",
                persist_session=True,
                runner_fn=mock_runner,
            )
            self.assertNotIn("--ephemeral", captured_args[-1])
            self.assertEqual(res1["session_id"], "01a23b91-d325-7db1-851b-f86f08b7cc53")

            xingchi.run_codex_ask(
                "step 2",
                workdir=str(workdir),
                sandbox="full-access",
                persist_session=True,
                resume_session_id=res1["session_id"],
                runner_fn=mock_runner,
            )
            resume_args = captured_args[-1]
            self.assertEqual(resume_args[:2], ["exec", "resume"])
            self.assertIn('sandbox_mode="danger-full-access"', resume_args)
            self.assertNotIn("-s", resume_args)
            self.assertNotIn("-C", resume_args)
            self.assertNotIn("--color", resume_args)
            self.assertEqual(resume_args[-2:], ["01a23b91-d325-7db1-851b-f86f08b7cc53", "-"])

        with self.assertRaises(xingchi.XingChiError) as ctx:
            xingchi.run_codex_ask("bad", workdir=str(workdir), resume_session_id="--last")
        self.assertEqual(ctx.exception.error_type, "config_error")

    def test_git_snapshot_and_out_of_scope_detection(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git not installed")
        repo = self.tmp_path / "git_repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        (repo / "keep.py").write_text("v1\n", encoding="utf-8")
        (repo / "other.py").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        before = xingchi.capture_workspace_snapshot(repo)
        (repo / "keep.py").write_text("v2\n", encoding="utf-8")
        (repo / "other.py").write_text("v2\n", encoding="utf-8")

        summary = xingchi.collect_git_change_summary(
            repo, before_snapshot=before, allowed_files=["keep.py"]
        )
        self.assertTrue(summary["is_git_repo"])
        self.assertEqual(summary["changed_files"], ["keep.py", "other.py"])
        self.assertEqual(summary["out_of_scope_files"], ["other.py"])
        self.assertIn("keep.py", summary["git_diff_stat"])

    def test_mcp_schema_validation_and_meta_formatting(self) -> None:
        list_resp = xingchi_mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {t["name"]: t for t in list_resp["result"]["tools"]}
        ask_props = tools["xingchi_ask"]["inputSchema"]["properties"]
        rev_props = tools["xingchi_review"]["inputSchema"]["properties"]
        for prop in ("response_mode", "persist_session", "resume_session_id", "allowed_files", "overall_deadline", "max_output_chars"):
            self.assertIn(prop, ask_props)
        self.assertEqual(rev_props["response_mode"]["enum"], ["text", "review"])

        # Real security_error from run_codex_ask secret scanner through MCP
        sec_resp = xingchi_mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "xingchi_ask",
                    "arguments": {"prompt": "Use sk-proj-abcdefghijklmnopqrstuvwxyz123456"},
                },
            }
        )
        self.assertTrue(sec_resp["result"]["isError"])
        sec_payload = json.loads(sec_resp["result"]["content"][0]["text"])
        self.assertEqual(sec_payload["error_type"], "security_error")

        # JSON response_mode embeds _meta inside JSON; text mode appends [xingchi_meta]
        mock_res = {
            "ok": True,
            "output": json.dumps({"status": "completed", "changed_files": [], "checks": [], "security_flags": [], "blockers": []}),
            "session_id": "33333333-2222-3333-4444-555555555555",
            "workspace_changes": {
                "changed_files": ["a.py"],
                "out_of_scope_files": ["b.py"],
                "git_diff_stat": "a.py | 2 +-",
            },
            "output_truncated": False,
            "full_output_path": None,
        }
        with patch.object(xingchi, "run_codex_ask", return_value=mock_res):
            json_resp = xingchi_mcp.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "xingchi_ask",
                        "arguments": {
                            "prompt": "edit a.py",
                            "sandbox": "full-access",
                            "response_mode": "execute",
                            "persist_session": True,
                        },
                    },
                }
            )
            self.assertFalse(json_resp["result"]["isError"])
            parsed = json.loads(json_resp["result"]["content"][0]["text"])
            self.assertEqual(parsed["_meta"]["session_id"], "33333333-2222-3333-4444-555555555555")
            self.assertEqual(parsed["_meta"]["out_of_scope_files"], ["b.py"])

        text_res = {**mock_res, "output": "Plain text output"}
        with patch.object(xingchi, "run_codex_ask", return_value=text_res):
            txt_resp = xingchi_mcp.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "xingchi_ask",
                        "arguments": {"prompt": "edit a.py", "sandbox": "full-access"},
                    },
                }
            )
            self.assertIn("[xingchi_meta]", txt_resp["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
