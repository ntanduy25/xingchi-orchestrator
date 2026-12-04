#!/usr/bin/env python3
"""Unit tests for XingChi runtime, security gates, schemas, and MCP server."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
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
            "XINGCHI_MAX_CONCURRENCY",
            "XINGCHI_DEEP_ATTEMPT_TIMEOUT",
            "XINGCHI_ATTEMPT_TIMEOUT",
            "XINGCHI_TIMEOUT_FALLBACK_EFFORT",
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
        self.assertEqual(xingchi.resolve_attempt_timeout(None, "max"), 900)
        self.assertEqual(xingchi.resolve_attempt_timeout(None, "ultra"), 900)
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

    def test_max_concurrency_and_verify_command_security(self) -> None:
        self.assertEqual(xingchi.resolve_max_concurrency(None), xingchi.DEFAULT_MAX_CONCURRENCY)
        os.environ["XINGCHI_MAX_CONCURRENCY"] = "8"
        self.assertEqual(xingchi.resolve_max_concurrency(None), 8)
        os.environ["XINGCHI_MAX_CONCURRENCY"] = "99"
        self.assertEqual(xingchi.resolve_max_concurrency(None), xingchi.MAX_ALLOWED_CONCURRENCY)
        self.assertEqual(xingchi.resolve_max_concurrency(6), 6)

        for bad in (0, 9, True):
            with self.assertRaises(xingchi.XingChiError) as ctx:
                xingchi.resolve_max_concurrency(bad)
            self.assertEqual(ctx.exception.error_type, "config_error")

        self.assertEqual(
            xingchi.validate_verify_command("python -m unittest discover -s tests -v"),
            "python -m unittest discover -s tests -v",
        )
        for dangerous in (
            "rm -rf /tmp/foo",
            "Remove-Item -Path . -Recurse -Force",
            "git reset --hard HEAD~1",
            "git push origin main",
        ):
            with self.subTest(cmd=dangerous):
                with self.assertRaises(xingchi.XingChiError) as ctx:
                    xingchi.validate_verify_command(dangerous)
                self.assertEqual(ctx.exception.error_type, "security_error")

    def test_batch_disjoint_writable_ownership_validation(self) -> None:
        repo = self.tmp_path / "repo"
        repo.mkdir()

        # Parallel read-only tasks without allowed_files -> allowed
        ro_tasks = xingchi.validate_batch_tasks(
            [{"prompt": "inspect A"}, {"prompt": "inspect B"}],
            default_workdir=repo,
            default_sandbox="read-only",
        )
        self.assertEqual([t["id"] for t in ro_tasks], ["task-1", "task-2"])

        # Parallel writable tasks missing allowed_files -> rejected
        with self.assertRaises(xingchi.XingChiError) as ctx:
            xingchi.validate_batch_tasks(
                [{"id": "w1", "prompt": "edit a"}, {"id": "w2", "prompt": "edit b", "allowed_files": ["b.py"]}],
                default_workdir=repo,
                default_sandbox="full-access",
            )
        self.assertEqual(ctx.exception.error_type, "config_error")

        # Parallel writable tasks overlapping exact file or parent/child dir -> rejected
        for overlap_pair in (
            (["src/a.py"], ["src/a.py"]),
            (["src"], ["src/a.py"]),
            (["src/a.py"], ["src"]),
        ):
            with self.assertRaises(xingchi.XingChiError) as ctx:
                xingchi.validate_batch_tasks(
                    [
                        {"id": "w1", "prompt": "edit 1", "allowed_files": overlap_pair[0]},
                        {"id": "w2", "prompt": "edit 2", "allowed_files": overlap_pair[1]},
                    ],
                    default_workdir=repo,
                    default_sandbox="full-access",
                )
            self.assertEqual(ctx.exception.error_type, "config_error")

        # Disjoint allowed_files -> allowed
        ok_tasks = xingchi.validate_batch_tasks(
            [
                {"id": "w1", "prompt": "edit 1", "allowed_files": ["src/a.py"]},
                {"id": "w2", "prompt": "edit 2", "allowed_files": ["src/b.py"]},
            ],
            default_workdir=repo,
            default_sandbox="full-access",
        )
        self.assertEqual(len(ok_tasks), 2)

    def test_scoped_watch_files_prevents_sibling_dirty_abort(self) -> None:
        workdir = self.tmp_path / "repo"
        workdir.mkdir()
        out_file = self.tmp_path / "out.txt"

        # Sibling changes a.py while this worker watches only b.py -> must retry and succeed
        snaps = iter([{}, {"a.py": "M |sibling_edit"}, {"a.py": "M |sibling_edit"}])
        calls = {"n": 0}

        def flaky_runner(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "ok": False,
                    "returncode": 1,
                    "error_type": "transient_network_error",
                    "retryable": True,
                    "reason": "timeout",
                    "output": "",
                    "stderr": "",
                    "session_id": None,
                    "elapsed_s": 0.1,
                }
            return {
                "ok": True,
                "returncode": 0,
                "error_type": None,
                "retryable": False,
                "reason": None,
                "output": "ok-after-retry",
                "stderr": "",
                "session_id": None,
                "elapsed_s": 0.1,
            }

        with patch.object(xingchi, "find_codex_exe", return_value="codex"):
            res = xingchi._run_codex_command(
                ["exec"],
                prompt="edit b.py",
                workdir=workdir,
                out_file=out_file,
                timeout=30,
                writable=True,
                watch_files=["b.py"],
                max_retries=2,
                base_delay=0.0,
                sleep_fn=lambda _d: None,
                ping_fn=lambda _t: (True, None, "ok"),
                runner_fn=flaky_runner,
                snapshot_fn=lambda _wd: next(snaps),
            )
        self.assertTrue(res["ok"])
        self.assertEqual(calls["n"], 2)

    def test_run_codex_batch_parallel_execution_and_verify_gate(self) -> None:
        repo = self.tmp_path / "repo"
        repo.mkdir()
        barrier = threading.Barrier(3, timeout=3.0)
        lock = threading.Lock()
        active_peak = {"cur": 0, "max": 0}

        def parallel_runner(args, *, prompt, **_kwargs):
            with lock:
                active_peak["cur"] += 1
                active_peak["max"] = max(active_peak["max"], active_peak["cur"])
            barrier.wait()
            time.sleep(0.05)
            with lock:
                active_peak["cur"] -= 1
            return {
                "ok": True,
                "returncode": 0,
                "error_type": None,
                "retryable": False,
                "reason": None,
                "output": json.dumps({"objective": prompt, "out_of_scope": [], "target_files": [], "steps": ["s1"], "security_flags": [], "verification_commands": [], "open_questions": []}),
                "stderr": "",
                "session_id": None,
                "elapsed_s": 0.05,
            }

        verify_calls = []

        def fake_verify(cmd, wd, timeout):
            verify_calls.append(cmd)
            return {"command": cmd, "returncode": 0, "passed": True, "elapsed_s": 0.01, "output_tail": "OK"}

        with patch.object(xingchi, "find_codex_exe", return_value="codex"):
            res = xingchi.run_codex_batch(
                [
                    {"id": "mod-a", "prompt": "explore A"},
                    {"id": "mod-b", "prompt": "explore B"},
                    {"id": "mod-c", "prompt": "explore C"},
                ],
                workdir=str(repo),
                sandbox="read-only",
                response_mode="plan",
                max_concurrency=4,
                stagger_delay=0.0,
                verify_commands=["python -m unittest"],
                runner_fn=parallel_runner,
                cmd_runner_fn=fake_verify,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(active_peak["max"], 3)
        self.assertEqual([r["id"] for r in res["results"]], ["mod-a", "mod-b", "mod-c"])
        self.assertTrue(res["all_checks_passed"])
        self.assertEqual(verify_calls, ["python -m unittest"])

        # Failing verify_command must mark overall batch ok=False
        def fail_verify(cmd, wd, timeout):
            return {"command": cmd, "returncode": 1, "passed": False, "elapsed_s": 0.01, "output_tail": "FAIL"}

        with patch.object(xingchi, "find_codex_exe", return_value="codex"):
            res_fail = xingchi.run_codex_batch(
                [{"id": "t1", "prompt": "check"}],
                workdir=str(repo),
                sandbox="read-only",
                stagger_delay=0.0,
                verify_commands=["pytest -q"],
                runner_fn=lambda *_a, **_k: {
                    "ok": True, "returncode": 0, "error_type": None, "retryable": False,
                    "reason": None, "output": "done", "stderr": "", "session_id": None, "elapsed_s": 0.01,
                },
                cmd_runner_fn=fail_verify,
            )
        self.assertFalse(res_fail["ok"])
        self.assertFalse(res_fail["all_checks_passed"])
        self.assertEqual(res_fail["succeeded_tasks"], 1)

    def test_mcp_xingchi_batch_and_cli_parser(self) -> None:
        list_resp = xingchi_mcp.handle_request({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
        tools = {t["name"]: t for t in list_resp["result"]["tools"]}
        self.assertIn("xingchi_batch", tools)
        batch_props = tools["xingchi_batch"]["inputSchema"]["properties"]
        self.assertEqual(batch_props["max_concurrency"]["maximum"], xingchi.MAX_ALLOWED_CONCURRENCY)
        self.assertIn("verify_commands", batch_props)

        # Invalid max_concurrency -> config_error
        bad_conc = xingchi_mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "xingchi_batch",
                    "arguments": {"tasks": [{"prompt": "hi"}], "max_concurrency": 99},
                },
            }
        )
        self.assertTrue(bad_conc["result"]["isError"])
        self.assertEqual(json.loads(bad_conc["result"]["content"][0]["text"])["error_type"], "config_error")

        # Dangerous verify_commands -> security_error
        bad_verify = xingchi_mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "xingchi_batch",
                    "arguments": {
                        "tasks": [{"prompt": "hi"}],
                        "verify_commands": ["rm -rf /tmp/x"],
                    },
                },
            }
        )
        self.assertTrue(bad_verify["result"]["isError"])
        self.assertEqual(json.loads(bad_verify["result"]["content"][0]["text"])["error_type"], "security_error")

        # CLI batch parser check
        parser = xingchi.build_parser()
        parsed = parser.parse_args(
            [
                "batch",
                "--tasks-json",
                '[{"prompt":"hi"}]',
                "--max-concurrency",
                "6",
                "--effort",
                "ultra",
                "--mode",
                "plan",
                "--verify-cmd",
                "python -m unittest",
            ]
        )
        self.assertEqual(parsed.command, "batch")
        self.assertEqual(parsed.max_concurrency, 6)
        self.assertEqual(parsed.effort, "ultra")
        self.assertEqual(parsed.verify_cmd, ["python -m unittest"])

    def test_timeout_effort_fallback_and_futile_retry_guard(self) -> None:
        # 1. Default fallback chain & env overrides
        self.assertEqual(xingchi.resolve_timeout_fallback_effort("ultra"), "max")
        self.assertEqual(xingchi.resolve_timeout_fallback_effort("max"), "xhigh")
        self.assertIsNone(xingchi.resolve_timeout_fallback_effort("high"))
        os.environ["XINGCHI_TIMEOUT_FALLBACK_EFFORT"] = "none"
        self.assertIsNone(xingchi.resolve_timeout_fallback_effort("ultra"))
        os.environ["XINGCHI_TIMEOUT_FALLBACK_EFFORT"] = "xhigh"
        self.assertEqual(xingchi.resolve_timeout_fallback_effort("ultra"), "xhigh")
        self.assertIsNone(xingchi.resolve_timeout_fallback_effort("xhigh"))
        os.environ.pop("XINGCHI_TIMEOUT_FALLBACK_EFFORT", None)

        # 2. Genuine timeout on ultra -> steps down to max when gateway ping is healthy
        workdir = self.tmp_path / "repo"
        workdir.mkdir()
        out_file = self.tmp_path / "out.txt"
        seen_args = []
        now = {"t": 1000.0}

        def timeout_then_ok(args, **_kwargs):
            seen_args.append(list(args))
            if len(seen_args) == 1:
                now["t"] += 900.0
                return {
                    "ok": False,
                    "returncode": 124,
                    "error_type": "transient_network_error",
                    "retryable": True,
                    "timed_out": True,
                    "reason": "Codex request timed out waiting for XingChi response.",
                    "output": "",
                    "stderr": "",
                    "session_id": None,
                    "elapsed_s": 900.0,
                }
            return {
                "ok": True,
                "returncode": 0,
                "error_type": None,
                "retryable": False,
                "timed_out": False,
                "reason": None,
                "output": "succeeded-on-max",
                "stderr": "",
                "session_id": None,
                "elapsed_s": 45.0,
            }

        with patch.object(xingchi, "find_codex_exe", return_value="codex"):
            res = xingchi._run_codex_command(
                ["exec", "-c", 'model_reasoning_effort="ultra"', "-"],
                prompt="solve",
                workdir=workdir,
                out_file=out_file,
                timeout=900,
                current_effort="ultra",
                overall_deadline=1680,
                max_retries=2,
                base_delay=0.0,
                sleep_fn=lambda _d: None,
                ping_fn=lambda _t: (True, None, "ok"),
                runner_fn=timeout_then_ok,
                clock_fn=lambda: now["t"],
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["attempts"], 2)
        self.assertEqual(res["final_reasoning_effort"], "max")
        self.assertEqual(res["effort_fallbacks"], ["ultra->max"])
        self.assertIn('model_reasoning_effort="max"', seen_args[1])

        # 3. Futile shorter-window retry guard when fallback is disabled
        os.environ["XINGCHI_TIMEOUT_FALLBACK_EFFORT"] = "none"
        now2 = {"t": 2000.0}
        calls = {"n": 0}

        def always_timeout(_args, **_kwargs):
            calls["n"] += 1
            now2["t"] += 300.0
            return {
                "ok": False,
                "returncode": 124,
                "error_type": "transient_network_error",
                "retryable": True,
                "timed_out": True,
                "reason": "Codex request timed out waiting for XingChi response.",
                "output": "",
                "stderr": "",
                "session_id": None,
                "elapsed_s": 300.0,
            }

        with patch.object(xingchi, "find_codex_exe", return_value="codex"):
            res_skip = xingchi._run_codex_command(
                ["exec", "-c", 'model_reasoning_effort="ultra"', "-"],
                prompt="solve",
                workdir=workdir,
                out_file=out_file,
                timeout=300,
                current_effort="ultra",
                overall_deadline=540,
                max_retries=3,
                base_delay=0.0,
                sleep_fn=lambda _d: None,
                ping_fn=lambda _t: (True, None, "ok"),
                runner_fn=always_timeout,
                clock_fn=lambda: now2["t"],
            )
        self.assertFalse(res_skip["ok"])
        self.assertEqual(calls["n"], 1)
        self.assertTrue(res_skip["deadline_exceeded"])
        self.assertTrue(res_skip["retries_exhausted"])
        self.assertIn("skipping futile retry", res_skip["reason"])

        # 4. MCP config & tool schema bounds match raised 1800s ceiling
        mcp_cfg = json.loads((PLUGIN_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(mcp_cfg["mcpServers"]["gpt"]["timeoutSeconds"], 1800)
        list_resp = xingchi_mcp.handle_request({"jsonrpc": "2.0", "id": 20, "method": "tools/list"})
        tools = {t["name"]: t for t in list_resp["result"]["tools"]}
        ask_props = tools["xingchi_ask"]["inputSchema"]["properties"]
        self.assertEqual(ask_props["timeout"]["maximum"], 1500)
        self.assertEqual(ask_props["overall_deadline"]["maximum"], 1740)

    def test_semantic_acceptance_checks_and_gitignored_binary_evidence(self) -> None:
        codex_home = xingchi.ensure_codex_home()

        def make_exec(paths=(), **overrides):
            return {
                "status": "completed",
                "blockers": [],
                "changed_files": [{"path": p, "summary": "Updated."} for p in paths],
                "security_flags": [],
                "checks": [{"command": "python -m unittest", "passed": True, "summary": "5 passed"}],
                **overrides,
            }

        # Incomplete/invalid execute reports must be rejected
        for bad_override in (
            {"status": "partial"},
            {"blockers": ["Missing fixture"]},
            {"checks": []},
            {"checks": [{"command": "pytest", "passed": False, "summary": "1 failed"}]},
            {"checks": [{"command": " ", "passed": True, "summary": "ok"}]},
            {"checks": [{"command": "pytest", "passed": True, "summary": ""}]},
        ):
            res = {
                "ok": True,
                "returncode": 0,
                "output": json.dumps(make_exec(["a.py"], **bad_override)),
                "workspace_changes": {"is_git_repo": True, "changed_files": ["a.py"], "out_of_scope_files": []},
            }
            xingchi._apply_output_cap(res, codex_home=codex_home, max_chars=12000, mode="execute")
            self.assertFalse(res["ok"], f"Expected failure for {bad_override}")

        # Reported vs observed mismatch rejected; exact match accepted
        res_mismatch = {
            "ok": True,
            "returncode": 0,
            "output": json.dumps(make_exec(["a.py"])),
            "workspace_changes": {"is_git_repo": True, "changed_files": ["b.py"], "out_of_scope_files": []},
        }
        xingchi._apply_output_cap(res_mismatch, codex_home=codex_home, max_chars=12000, mode="execute")
        self.assertFalse(res_mismatch["ok"])
        self.assertIn("differ from observed", res_mismatch["reason"])

        # Contradictory review verdict vs findings rejected
        finding = {"severity": "high", "location": "a.py:1", "issue": "Bug", "fix": "Fix"}
        for verdict, findings, expected in (
            ("pass", [finding], False),
            ("issues_found", [], False),
            ("pass", [], True),
            ("issues_found", [finding], True),
        ):
            res_rev = {
                "ok": True,
                "returncode": 0,
                "output": json.dumps({"verdict": verdict, "findings": findings, "summary": "Done."}),
            }
            xingchi._apply_output_cap(res_rev, codex_home=codex_home, max_chars=12000, mode="review")
            self.assertEqual(res_rev["ok"], expected)

        # Gitignored/binary deliverable verified via scoped_file_hashes
        repo = self.tmp_path / "bin_repo"
        repo.mkdir()
        artifact = repo / "report.xlsx"
        artifact.write_bytes(b"v1-bytes")
        with patch.object(xingchi, "find_codex_exe", return_value="codex"):
            def write_artifact(*_a, **_k):
                artifact.write_bytes(b"v2-bytes")
                return {
                    "ok": True, "returncode": 0, "error_type": None, "retryable": False,
                    "timed_out": False, "stop_reason": None, "reason": None,
                    "output": json.dumps(make_exec(["report.xlsx"])), "stderr": "",
                    "session_id": None, "elapsed_s": 0.1,
                }
            res_bin = xingchi.run_codex_ask(
                "Update report.xlsx",
                workdir=str(repo),
                sandbox="full-access",
                response_mode="execute",
                allowed_files=["report.xlsx"],
                runner_fn=write_artifact,
                snapshot_fn=xingchi.capture_workspace_snapshot,
            )
        self.assertTrue(res_bin["ok"], res_bin.get("reason"))
        self.assertEqual(res_bin["workspace_changes"]["changed_files"], ["report.xlsx"])

    def test_hardened_env_output_redaction_and_readonly_plan_review_policy(self) -> None:
        # Subprocess env strips unrelated host secrets
        os.environ["OPENAI_API_KEY"] = "sk-unrelated-host-secret-000000000000000"
        os.environ["AWS_SECRET_ACCESS_KEY"] = "aws-secret-value"
        env = xingchi._build_codex_env(self.tmp_path / "ch", "sk-active-key-00000000000000000")
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
        self.assertEqual(env["XINGCHI_API_KEY"], "sk-active-key-00000000000000000")

        # Redaction strips keys
        redacted = xingchi.redact_secrets("Leaked ghp_abcdefghijklmnopqrstuvwxyz123456 here")
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz123456", redacted)
        self.assertIn("[redacted]", redacted)

        # ensure_codex_home refuses primary ~/.codex
        os.environ["XINGCHI_CODEX_HOME"] = str(Path.home() / ".codex")
        with self.assertRaises(xingchi.XingChiError) as ctx:
            xingchi.ensure_codex_home()
        self.assertEqual(ctx.exception.error_type, "security_error")
        os.environ["XINGCHI_CODEX_HOME"] = str(self.tmp_path / "codex_home")

        # plan / review enforce fresh read-only workers
        repo = self.tmp_path / "repo_ro"
        repo.mkdir()
        for bad_kwargs in (
            {"response_mode": "plan", "sandbox": "full-access"},
            {"response_mode": "review", "persist_session": True},
            {"response_mode": "plan", "resume_session_id": "11111111-2222-3333-4444-555555555555"},
        ):
            with self.assertRaises(xingchi.XingChiError) as ctx:
                xingchi.run_codex_ask("check", workdir=str(repo), **bad_kwargs)
            self.assertEqual(ctx.exception.error_type, "security_error")

    def test_batch_wave_ramp_and_stop_on_rate_limit(self) -> None:
        repo = self.tmp_path / "repo_wave"
        repo.mkdir()
        called_prompts = []

        def wave_runner(_args, *, prompt, **_kwargs):
            called_prompts.append(prompt)
            if prompt == "task-3":
                return {
                    "ok": False,
                    "returncode": 1,
                    "error_type": "transient_network_error",
                    "retryable": True,
                    "timed_out": False,
                    "stop_reason": "rate_limit",
                    "reason": "HTTP 429 Too Many Requests",
                    "output": "",
                    "stderr": "429 Too Many Requests",
                    "session_id": None,
                    "elapsed_s": 0.05,
                }
            return {
                "ok": True,
                "returncode": 0,
                "error_type": None,
                "retryable": False,
                "timed_out": False,
                "stop_reason": None,
                "reason": None,
                "output": f"done:{prompt}",
                "stderr": "",
                "session_id": None,
                "elapsed_s": 0.05,
            }

        tasks = [{"id": f"t{i}", "prompt": f"task-{i}"} for i in range(1, 7)]
        with patch.object(xingchi, "find_codex_exe", return_value="codex"):
            res = xingchi.run_codex_batch(
                tasks,
                workdir=str(repo),
                sandbox="read-only",
                max_concurrency=8,
                max_retries=0,
                stagger_delay=0.0,
                runner_fn=wave_runner,
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["stop_reason"], "rate_limit")
        self.assertEqual(res["skipped_tasks"], 2)
        self.assertEqual(len(called_prompts), 4)
        self.assertTrue(res["results"][4]["skipped"])
        self.assertTrue(res["results"][5]["skipped"])


if __name__ == "__main__":
    unittest.main()
