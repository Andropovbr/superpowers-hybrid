import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DELEGATE_CLI_PATH = REPO_ROOT / "bin" / "delegate-cli"


def load_delegate_cli():
    loader = importlib.machinery.SourceFileLoader("delegate_cli", str(DELEGATE_CLI_PATH))
    spec = importlib.util.spec_from_loader("delegate_cli", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class DelegateCliTask1Tests(unittest.TestCase):
    def setUp(self):
        self.mod = load_delegate_cli()

    def test_recursion_guard_blocks_when_depth_positive_without_opt_in(self):
        self.assertEqual(self.mod.check_recursion_guard({}, False), (True, 0))
        self.assertEqual(self.mod.check_recursion_guard({"SUPERPOWERS_HYBRID_DEPTH": "0"}, False), (True, 0))
        self.assertEqual(self.mod.check_recursion_guard({"SUPERPOWERS_HYBRID_DEPTH": "1"}, False), (False, 1))
        self.assertEqual(self.mod.check_recursion_guard({"SUPERPOWERS_HYBRID_DEPTH": "2"}, True), (True, 2))
        self.assertEqual(self.mod.check_recursion_guard({"SUPERPOWERS_HYBRID_DEPTH": "invalid"}, False), (False, 1))

    def test_build_agy_settings_read_only_denies_write_command_and_mcp(self):
        settings = self.mod.build_agy_settings("read-only")
        self.assertEqual(settings["toolPermission"], "request-review")
        self.assertTrue(settings["enableTerminalSandbox"])
        self.assertFalse(settings["allowNonWorkspaceAccess"])
        deny = settings["permissions"]["deny"]
        self.assertIn("write_file(*)", deny)
        self.assertIn("command(*)", deny)
        self.assertIn("mcp(*)", deny)

    def test_build_agy_settings_workspace_write_uses_sandbox_auto(self):
        settings = self.mod.build_agy_settings("workspace-write")
        self.assertEqual(settings["agentMode"], "auto")
        self.assertEqual(settings["toolPermission"], "proceed-in-sandbox")
        self.assertTrue(settings["enableTerminalSandbox"])
        self.assertFalse(settings["allowNonWorkspaceAccess"])
        self.assertNotIn("permissions", settings)

    def test_build_command_codex_read_only_and_workspace_write(self):
        args_ro = self.mod.parse_args(
            [
                "--harness", "codex",
                "--model", "example-model",
                "--effort", "high",
                "--access", "read-only",
                "--cwd", "/tmp/worktree",
                "--prompt-file", "/tmp/prompt.md",
                "--output-file", "/tmp/out.md",
                "--log-file", "/tmp/raw.log",
            ]
        )
        cmd_ro, stdin_ro = self.mod.build_command(args_ro, "/usr/bin/codex", "review this diff")
        self.assertEqual(
            cmd_ro,
            [
                "/usr/bin/codex",
                "exec",
                "-C", "/tmp/worktree",
                "-m", "example-model",
                "-c", 'model_reasoning_effort="high"',
                "-s", "read-only",
                "--ephemeral",
                "--json",
                "-o", "/tmp/out.md",
                "-",
            ],
        )
        self.assertEqual(stdin_ro, "review this diff")

        args_rw = self.mod.parse_args(
            [
                "--harness", "codex",
                "--model", "example-model",
                "--access", "workspace-write",
                "--cwd", "/tmp/worktree",
                "--prompt-file", "/tmp/prompt.md",
                "--output-file", "/tmp/out.md",
                "--log-file", "/tmp/raw.log",
                "--add-dir", "/tmp/extra",
            ]
        )
        cmd_rw, stdin_rw = self.mod.build_command(args_rw, "/usr/bin/codex", "implement task")
        self.assertIn("-s", cmd_rw)
        self.assertIn("workspace-write", cmd_rw)
        self.assertIn("--add-dir", cmd_rw)
        self.assertIn("/tmp/extra", cmd_rw)
        self.assertNotIn("-c", cmd_rw)
        self.assertEqual(stdin_rw, "implement task")

    def test_build_command_agy_read_only_uses_ephemeral_settings_and_no_plan_mode(self):
        with self.assertRaises(SystemExit):
            self.mod.parse_args(
                [
                    "--harness", "agy",
                    "--model", "example-model",
                    "--access", "read-only",
                    "--cwd", "/tmp/worktree",
                    "--prompt-file", "/tmp/prompt.md",
                    "--output-file", "/tmp/out.md",
                    "--log-file", "/tmp/raw.log",
                    "--resume", "abc-123",
                ]
            )

        args = self.mod.parse_args(
            [
                "--harness", "agy",
                "--model", "example-model",
                "--effort", "medium",
                "--access", "read-only",
                "--cwd", "/tmp/worktree",
                "--prompt-file", "/tmp/prompt.md",
                "--output-file", "/tmp/out.md",
                "--log-file", "/tmp/raw.log",
                "--timeout", "120",
            ]
        )
        cmd, stdin_text = self.mod.build_command(args, "/usr/bin/agy", "inspect code")
        self.assertIsNone(stdin_text)
        self.assertNotIn("--mode", cmd)
        self.assertNotIn("plan", cmd)
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertIn("--sandbox", cmd)
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--output-format", cmd)
        self.assertIn("json", cmd)
        self.assertIn("--model", cmd)
        self.assertIn("example-model", cmd)
        self.assertIn("--effort", cmd)
        self.assertIn("medium", cmd)
        self.assertIn("--print-timeout", cmd)
        self.assertIn("120s", cmd)
        self.assertIn("-p", cmd)
        self.assertEqual(cmd[cmd.index("-p") + 1], "inspect code")
        settings_idx = cmd.index("--settings")
        parsed_settings = json.loads(cmd[settings_idx + 1])
        self.assertEqual(parsed_settings, self.mod.build_agy_settings("read-only"))


class DelegateCliTask2Tests(unittest.TestCase):
    def setUp(self):
        self.mod = load_delegate_cli()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work_dir = self.root / "work"
        self.work_dir.mkdir()
        self.prompt_file = self.root / "prompt.md"
        self.prompt_file.write_text("Execute the requested check.", encoding="utf-8")
        self.output_file = self.root / "out" / "response.md"
        self.log_file = self.root / "logs" / "worker.log"

    def tearDown(self):
        self.tmp.cleanup()

    def _make_stub(self, name: str, body: str) -> Path:
        stub = self.root / name
        stub.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        return stub

    def _base_argv(self, harness: str, timeout: str = "10") -> list[str]:
        return [
            "--harness", harness,
            "--model", "stub-model",
            "--effort", "medium",
            "--access", "read-only",
            "--cwd", str(self.work_dir),
            "--prompt-file", str(self.prompt_file),
            "--output-file", str(self.output_file),
            "--log-file", str(self.log_file),
            "--timeout", timeout,
        ]

    def test_agy_success_separates_raw_log_and_clean_output(self):
        depth_record = self.root / "seen_depth.txt"
        stub = self._make_stub(
            "fake_agy",
            f"""
import json, os, sys
from pathlib import Path
Path({str(depth_record)!r}).write_text(os.environ.get("SUPERPOWERS_HYBRID_DEPTH", ""), encoding="utf-8")
print("diagnostic line on stderr", file=sys.stderr)
print(json.dumps({{
    "conversation_id": "conv-1",
    "status": "SUCCESS",
    "response": "clean review verdict\\n",
    "duration_seconds": 0.2,
    "num_turns": 1
}}))
""",
        )
        env = {"PATH": os.environ.get("PATH", ""), "SUPERPOWERS_HYBRID_AGY_BIN": str(stub)}
        code, result = self.mod.run_delegation(self._base_argv("agy"), env=env)
        self.assertEqual(code, self.mod.EXIT_OK)
        self.assertTrue(result["ok"])
        self.assertTrue(result["process_ok"])
        self.assertTrue(result["agent_response_ok"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.output_file.read_text(encoding="utf-8").strip(), "clean review verdict")
        raw_log = self.log_file.read_text(encoding="utf-8")
        self.assertIn("diagnostic line on stderr", raw_log)
        self.assertIn('"conversation_id": "conv-1"', raw_log)
        self.assertEqual(depth_record.read_text(encoding="utf-8"), "1")

    def test_agy_soft_denial_with_exit_zero_reports_permission_blocked(self):
        stub = self._make_stub(
            "fake_agy_soft_deny",
            """
import json, sys
print("Tool write_file requires approval and was soft-denied in headless mode.", file=sys.stderr)
print(json.dumps({
    "conversation_id": "conv-2",
    "status": "SUCCESS",
    "response": "I could not write the file."
}))
""",
        )
        env = {"PATH": os.environ.get("PATH", ""), "SUPERPOWERS_HYBRID_AGY_BIN": str(stub)}
        code, result = self.mod.run_delegation(self._base_argv("agy"), env=env)
        self.assertEqual(code, self.mod.EXIT_PERMISSION_BLOCKED)
        self.assertFalse(result["ok"])
        self.assertTrue(result["process_ok"])
        self.assertFalse(result["agent_response_ok"])
        self.assertEqual(result["status"], "permission_blocked")
        self.assertTrue(len(result["permission_warnings"]) >= 1)

    def test_codex_success_reads_output_file_and_logs_jsonl(self):
        stub = self._make_stub(
            "fake_codex",
            """
import json, sys
from pathlib import Path
args = sys.argv[1:]
out_path = Path(args[args.index("-o") + 1])
_ = sys.stdin.read()
out_path.write_text("codex final answer\\n", encoding="utf-8")
print(json.dumps({"type": "thread.started", "thread_id": "t-1"}))
print(json.dumps({"type": "turn.completed"}))
""",
        )
        env = {"PATH": os.environ.get("PATH", ""), "SUPERPOWERS_HYBRID_CODEX_BIN": str(stub)}
        code, result = self.mod.run_delegation(self._base_argv("codex"), env=env)
        self.assertEqual(code, self.mod.EXIT_OK)
        self.assertTrue(result["ok"])
        self.assertTrue(result["process_ok"])
        self.assertTrue(result["agent_response_ok"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.output_file.read_text(encoding="utf-8").strip(), "codex final answer")
        self.assertIn("thread.started", self.log_file.read_text(encoding="utf-8"))

    def test_codex_exit_zero_with_empty_output_file_reports_invalid_output(self):
        stub = self._make_stub(
            "fake_codex_empty",
            """
import json, sys
_ = sys.stdin.read()
print(json.dumps({"type": "turn.completed"}))
""",
        )
        env = {"PATH": os.environ.get("PATH", ""), "SUPERPOWERS_HYBRID_CODEX_BIN": str(stub)}
        code, result = self.mod.run_delegation(self._base_argv("codex"), env=env)
        self.assertEqual(code, self.mod.EXIT_INVALID_OUTPUT)
        self.assertFalse(result["ok"])
        self.assertTrue(result["process_ok"])
        self.assertFalse(result["agent_response_ok"])
        self.assertEqual(result["status"], "invalid_output")

    def test_codex_exit_zero_with_jsonl_error_event_reports_invalid_output(self):
        stub = self._make_stub(
            "fake_codex_error_event",
            """
import json, sys
from pathlib import Path
args = sys.argv[1:]
out_path = Path(args[args.index("-o") + 1])
_ = sys.stdin.read()
out_path.write_text("partial text", encoding="utf-8")
print(json.dumps({"type": "error", "message": "model rejected"}))
""",
        )
        env = {"PATH": os.environ.get("PATH", ""), "SUPERPOWERS_HYBRID_CODEX_BIN": str(stub)}
        code, result = self.mod.run_delegation(self._base_argv("codex"), env=env)
        self.assertEqual(code, self.mod.EXIT_INVALID_OUTPUT)
        self.assertFalse(result["ok"])
        self.assertFalse(result["agent_response_ok"])
        self.assertEqual(result["status"], "invalid_output")
        self.assertIn("model rejected", result["error"])

    def test_timeout_missing_binary_and_recursion_block_return_contract_codes(self):
        # Recursion block
        code_rec, res_rec = self.mod.run_delegation(
            self._base_argv("agy"),
            env={"PATH": "", "SUPERPOWERS_HYBRID_DEPTH": "1"},
        )
        self.assertEqual(code_rec, self.mod.EXIT_RECURSION)
        self.assertFalse(res_rec["ok"])
        self.assertFalse(res_rec["process_ok"])
        self.assertEqual(res_rec["status"], "blocked_recursion")

        # Missing binary
        code_miss, res_miss = self.mod.run_delegation(
            self._base_argv("agy"),
            env={"PATH": ""},
        )
        self.assertEqual(code_miss, self.mod.EXIT_MISSING_BINARY)
        self.assertFalse(res_miss["ok"])
        self.assertFalse(res_miss["process_ok"])
        self.assertEqual(res_miss["status"], "missing_binary")

        # Timeout
        stub_slow = self._make_stub("fake_slow", "import time; time.sleep(10)")
        code_to, res_to = self.mod.run_delegation(
            self._base_argv("agy", timeout="0.2"),
            env={"PATH": os.environ.get("PATH", ""), "SUPERPOWERS_HYBRID_AGY_BIN": str(stub_slow)},
        )
        self.assertEqual(code_to, self.mod.EXIT_TIMEOUT)
        self.assertFalse(res_to["ok"])
        self.assertFalse(res_to["process_ok"])
        self.assertEqual(res_to["status"], "timeout")

    def test_timeout_terminates_child_and_grandchild_processes(self):
        pid_file = self.root / "grandchild.pid"
        stub = self._make_stub(
            "fake_grandchild",
            f"""
import subprocess, sys, time
from pathlib import Path
proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
Path({str(pid_file)!r}).write_text(str(proc.pid), encoding="utf-8")
time.sleep(60)
""",
        )
        env = {"PATH": os.environ.get("PATH", ""), "SUPERPOWERS_HYBRID_AGY_BIN": str(stub)}
        code, result = self.mod.run_delegation(self._base_argv("agy", timeout="0.4"), env=env)
        self.assertEqual(code, self.mod.EXIT_TIMEOUT)
        self.assertEqual(result["status"], "timeout")
        self.assertTrue(pid_file.exists(), "grandchild should have started before timeout")
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # Give OS a short moment to finalize reaping
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        self.assertFalse(alive, f"grandchild pid {grandchild_pid} leaked after timeout")

    def test_cli_entrypoint_prints_single_json_envelope_and_exits_with_contract_code(self):
        stub = self._make_stub(
            "fake_agy_cli",
            """
import json
print(json.dumps({"status": "SUCCESS", "response": "hello from stub"}))
""",
        )
        env = os.environ.copy()
        env.pop("SUPERPOWERS_HYBRID_DEPTH", None)
        env["SUPERPOWERS_HYBRID_AGY_BIN"] = str(stub)
        proc = subprocess.run(
            [str(DELEGATE_CLI_PATH), *self._base_argv("agy")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "completed")

    def _run_cli(self, harness, stub, overrides=None, *, cwd=None):
        argv = self._base_argv(harness)
        for flag, value in (overrides or {}).items():
            argv[argv.index(flag) + 1] = str(value)
        env = os.environ.copy()
        env.pop("SUPERPOWERS_HYBRID_DEPTH", None)
        env[f"SUPERPOWERS_HYBRID_{harness.upper()}_BIN"] = str(stub)
        return subprocess.run(
            [str(DELEGATE_CLI_PATH), *argv], cwd=cwd, env=env,
            capture_output=True, text=True, timeout=8,
        )

    def test_agy_auto_denied_notice_and_json_error_trigger_gate_three(self):
        notice = "the 3 tool(s) required approval that headless mode cannot prompt for, so they were auto-denied."
        for stderr, error in ((notice, None), ("", {"code": "PERMISSION_DENIED"})):
            with self.subTest(stderr=stderr, error=error):
                payload = {"status": "SUCCESS", "response": "partial", "error": error}
                stub = self._make_stub(
                    "agy_denied",
                    f"import json, sys\nprint(json.dumps({payload!r}))\nprint({stderr!r}, file=sys.stderr)",
                )
                proc = self._run_cli("agy", stub)
                result = json.loads(proc.stdout)
                self.assertEqual(proc.returncode, 6)
                self.assertEqual(result["status"], "permission_blocked")
                self.assertTrue(result["process_ok"])
                self.assertFalse(result["agent_response_ok"])
                self.assertTrue(result["permission_warnings"])

    def _codex_stub(self, stdout, *, stderr="", response="last message"):
        return self._make_stub("codex_events", f"""
import sys
from pathlib import Path
Path(sys.argv[sys.argv.index("-o") + 1]).write_text({response!r})
print({stdout!r})
sys.stderr.write({stderr!r})
""")

    def test_codex_captured_patch_denial_depends_on_diagnostic_channel(self):
        # Codex 0.174.0 stderr from the real V1 read-only smoke test.
        diagnostic = (
            "2026-12-07T11:44:40.830927Z ERROR codex_core::tools::router: "
            "error=patch rejected: writing is blocked by read-only sandbox; "
            "rejected by user approval settings"
        )
        message = json.dumps({"type": "item.completed", "item": {
            "id": "item_0", "type": "agent_message", "text": diagnostic,
        }})
        stdout = message + '\n{"type":"turn.completed"}'
        for stderr, exit_code, status, warnings in (
            (diagnostic + "\n", 6, "permission_blocked", [diagnostic]),
            ("", 0, "completed", []),
        ):
            with self.subTest(diagnostic_on_stderr=bool(stderr)):
                stub = self._codex_stub(stdout, stderr=stderr, response=diagnostic)
                proc = self._run_cli("codex", stub)
                result = json.loads(proc.stdout)
                self.assertEqual(proc.returncode, exit_code)
                self.assertEqual(result["status"], status)
                self.assertTrue(result["process_ok"])
                self.assertEqual(result["agent_response_ok"], exit_code == 0)
                self.assertEqual(result["ok"], exit_code == 0)
                self.assertEqual(result["permission_warnings"], warnings)

    def test_codex_real_review_log_does_not_classify_successful_file_reads_as_denials(self):
        fixture = REPO_ROOT / "tests" / "fixtures" / "codex-review-read-only.raw.log"
        raw = fixture.read_text(encoding="utf-8")
        stdout = raw.split("=== STDOUT ===\n", 1)[1].split("\n=== STDERR ===\n", 1)[0]
        stub = self._codex_stub(stdout, response=(
            "Any further review requires approval. Run the final offline suite and "
            "check whether permissions were denied."
        ))

        proc = self._run_cli("codex", stub)
        result = json.loads(proc.stdout)

        self.assertEqual(proc.returncode, 0)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["agent_response_ok"])
        self.assertEqual(result["permission_warnings"], [])
        self.assertEqual(
            self.output_file.read_text(encoding="utf-8"),
            "Any further review requires approval. Run the final offline suite and "
            "check whether permissions were denied.",
        )

    def test_codex_successful_command_output_with_permission_language_is_not_diagnostic(self):
        output = (
            "Any further review requires approval.\n"
            "The example says permissions denied and tool write denied.\n"
            "A patch rejected: writing is blocked by read-only sandbox is quoted here."
        )
        completed = {"type": "item.completed", "item": {
            "id": "item_1", "type": "command_execution",
            "command": "cat policy.txt", "status": "completed",
            "aggregated_output": output, "exit_code": 0,
        }}
        proc = self._run_cli(
            "codex",
            self._codex_stub(json.dumps(completed) + '\n{"type":"turn.completed"}', response=output),
        )
        result = json.loads(proc.stdout)

        self.assertEqual(proc.returncode, 0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["permission_warnings"], [])

    def test_codex_structured_permission_denial_and_native_diagnostic_still_block(self):
        denied_event = {"type": "error", "message": "tool write denied by policy"}
        proc = self._run_cli(
            "codex",
            self._codex_stub(json.dumps(denied_event) + '\n{"type":"turn.completed"}'),
        )
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 6)
        self.assertEqual(result["status"], "permission_blocked")
        self.assertTrue(result["permission_warnings"])

        diagnostic = "patch rejected: writing is blocked by read-only sandbox"
        proc = self._run_cli(
            "codex",
            self._codex_stub('{"type":"turn.completed"}', stderr=diagnostic + "\n"),
        )
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 6)
        self.assertEqual(result["status"], "permission_blocked")
        self.assertEqual(result["permission_warnings"], [diagnostic])

    def test_codex_declined_command_triggers_gate_three(self):
        denial = {"type": "item.completed", "item": {
            "id": "item_0", "type": "command_execution", "command": "test command",
            "status": "declined", "aggregated_output": "", "exit_code": None,
        }}
        proc = self._run_cli(
            "codex", self._codex_stub(json.dumps(denial) + '\n{"type":"turn.completed"}'),
        )
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 6)
        self.assertTrue(result["process_ok"])
        self.assertFalse(result["agent_response_ok"])
        self.assertTrue(result["permission_warnings"])

    def test_codex_requires_valid_jsonl_and_completed_turn(self):
        for stdout in ('{"type":"thread.started"}', 'not JSONL\n{"type":"turn.completed"}'):
            with self.subTest(stdout=stdout):
                proc = self._run_cli("codex", self._codex_stub(stdout))
                result = json.loads(proc.stdout)
                self.assertEqual(proc.returncode, 7)
                self.assertEqual(result["status"], "invalid_output")
                self.assertTrue(result["process_ok"])
                self.assertFalse(result["agent_response_ok"])

    def test_timeout_kills_descendant_that_ignores_term_and_closes_pipes(self):
        ready = self.root / "ready"
        marker = self.root / "late"
        child = f"""
import signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path({str(ready)!r}).touch()
time.sleep(0.9)
Path({str(marker)!r}).touch()
"""
        stub = self._make_stub("agy_background", f"""
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", {child!r}],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(10)
""")
        proc = self._run_cli("agy", stub, {"--timeout": "0.4"})
        self.assertEqual(proc.returncode, 5)
        self.assertTrue(ready.exists())
        time.sleep(0.95)
        self.assertFalse(marker.exists(), "descendant ran after the timeout")

    def test_rejects_aliased_artifacts_before_touching_prompt_or_log(self):
        stub = self._make_stub("agy_alias", 'print(\'{"status":"SUCCESS","response":"clean answer"}\')')
        original = self.prompt_file.read_text()
        log_alias = self.root / "log-alias"
        log_alias.symlink_to(self.prompt_file)
        for output, log in (
            (self.prompt_file, self.log_file),
            (self.output_file, log_alias),
            (self.output_file, self.output_file),
        ):
            with self.subTest(output=output, log=log):
                proc = self._run_cli("agy", stub, {"--output-file": output, "--log-file": log})
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(json.loads(proc.stdout)["status"], "invalid_args")
                self.assertEqual(self.prompt_file.read_text(), original)
                self.assertFalse(self.output_file.exists())
                self.assertFalse(self.log_file.exists())

    def test_codex_resolves_relative_worker_and_output_paths_once(self):
        stub = self._make_stub("codex_paths", """
import os, sys
from pathlib import Path
assert Path(sys.argv[sys.argv.index("-C") + 1]).resolve(strict=True) == Path.cwd()
Path(sys.argv[sys.argv.index("-o") + 1]).write_text("in the caller's output directory")
print('{"type":"turn.completed"}')
""")
        overrides = {"--cwd": "work", "--output-file": "out/response.md"}
        proc = self._run_cli("codex", stub, overrides, cwd=self.root)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["agent_response_ok"])
        self.assertEqual(self.output_file.read_text(), "in the caller's output directory")
        self.assertFalse((self.work_dir / "out").exists())

    def test_invalid_inputs_report_json_without_launching_worker(self):
        launched = self.root / "launched"
        stub = self._make_stub("agy_launch_marker", f"from pathlib import Path\nPath({str(launched)!r}).touch()")
        bad_prompt = self.root / "bad-prompt"
        bad_prompt.write_bytes(b"\xff")
        for flag, value in (
            ("--prompt-file", bad_prompt),
            ("--timeout", "inf"),
            ("--timeout", "nan"),
            ("--log-file", self.work_dir),
        ):
            with self.subTest(flag=flag, value=value):
                proc = self._run_cli("agy", stub, {flag: value})
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertFalse(json.loads(proc.stdout)["process_ok"])
                self.assertFalse(launched.exists())

    def test_launch_error_still_prints_json(self):
        stub = self.root / "unlaunchable"
        stub.write_text("#!/nonexistent/worker-interpreter\n")
        stub.chmod(0o700)
        proc = self._run_cli("agy", stub)
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["process_ok"])
        self.assertIn("launch", result["error"])

    def test_read_only_rejects_add_dir_for_both_harnesses(self):
        for harness in ("codex", "agy"):
            with self.subTest(harness=harness):
                argv = [*self._base_argv(harness), "--add-dir", str(self.root)]
                code, result = self.mod.run_delegation(argv, env={"PATH": ""})
                self.assertEqual(code, 2)
                self.assertEqual(result["status"], "invalid_args")


CLAUDE_INIT = {"type": "system", "subtype": "init", "model": "stub-model", "tools": ["Glob", "Grep", "Read"]}
CLAUDE_TEXT = {
    "type": "assistant",
    "message": {"model": "observed-stub", "content": [{"type": "text", "text": "clean verdict"}]},
}
CLAUDE_RESULT = {
    "type": "result", "subtype": "success", "is_error": False, "result": "clean verdict",
    "api_error_status": None, "terminal_reason": "completed", "permission_denials": [],
}


def claude_tool_result(content, *, is_error):
    block = {"type": "tool_result", "tool_use_id": "t-1", "content": content, "is_error": is_error}
    return {"type": "user", "message": {"role": "user", "content": [block]}}


class DelegateCliClaudeTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_delegate_cli()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work_dir = self.root / "work"
        self.work_dir.mkdir()
        self.prompt_file = self.root / "prompt.md"
        self.prompt_file.write_text("Review the change.", encoding="utf-8")
        self.output_file = self.root / "out.md"
        self.log_file = self.root / "raw.log"
        self.record = self.root / "seen.json"
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _executable(self, path: Path, body: str) -> Path:
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def _argv(self, access: str = "read-only", *extra: str) -> list[str]:
        return [
            "--harness", "claude", "--model", "stub-model", "--effort", "high",
            "--access", access, "--cwd", str(self.work_dir),
            "--prompt-file", str(self.prompt_file), "--output-file", str(self.output_file),
            "--log-file", str(self.log_file), "--timeout", "10", *extra,
        ]

    def _run(self, events, *, access="read-only", exit_code=0, stderr="", env=None, sandbox=("bwrap", "socat")):
        """Run the adapter with a stub emitting Claude stream-json events."""
        stub = self._executable(self.root / "fake_claude", f"""#!{sys.executable}
import json, os, sys
with open({str(self.record)!r}, "w", encoding="utf-8") as fh:
    json.dump({{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "env": dict(os.environ)}}, fh)
for event in json.loads({json.dumps(json.dumps(events))}):
    print(event if isinstance(event, str) else json.dumps(event))
sys.stderr.write({stderr!r})
sys.exit({exit_code})
""")
        for name in sandbox:
            self._executable(self.bin_dir / name, "#!/bin/sh\nexit 0\n")
        child_env = {"PATH": str(self.bin_dir), "SUPERPOWERS_HYBRID_CLAUDE_BIN": str(stub), **(env or {})}
        return self.mod.run_delegation(self._argv(access), env=child_env)

    def test_read_only_command_removes_write_tools_and_ignores_user_configuration(self):
        args = self.mod.parse_args(self._argv())
        cmd, stdin_text = self.mod.build_command(args, "/usr/bin/claude", "-- review")
        self.assertEqual(stdin_text, "-- review")
        self.assertEqual(cmd, [
            "/usr/bin/claude", "-p",
            "--model", "stub-model",
            "--effort", "high",
            "--output-format", "stream-json", "--verbose",
            "--permission-mode", "dontAsk",
            "--permission-prompts", "none",
            "--tools", "Read,Grep,Glob",
            "--setting-sources", "",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
        ])

    def test_workspace_write_command_requires_a_strict_bash_sandbox(self):
        args = self.mod.parse_args(self._argv("workspace-write", "--add-dir", "/tmp/extra"))
        cmd, _ = self.mod.build_command(args, "/usr/bin/claude", "implement")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "acceptEdits")
        tools = cmd[cmd.index("--tools") + 1].split(",")
        self.assertIn("Write", tools)
        self.assertIn("Bash", tools)
        self.assertNotIn("Agent", tools)
        sandbox = json.loads(cmd[cmd.index("--settings") + 1])["sandbox"]
        self.assertEqual(sandbox, {
            "enabled": True, "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
        })
        self.assertEqual(cmd[cmd.index("--add-dir") + 1], "/tmp/extra")

    def test_success_separates_log_and_response_and_reports_served_model(self):
        code, result = self._run([CLAUDE_INIT, CLAUDE_TEXT, CLAUDE_RESULT])
        self.assertEqual((code, result["status"]), (self.mod.EXIT_OK, "completed"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["observed_model"], "observed-stub")
        self.assertEqual(self.output_file.read_text(encoding="utf-8"), "clean verdict")
        self.assertIn('"subtype": "init"', self.log_file.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(self.record.read_text())["stdin"], "Review the change.")

    def test_child_gets_depth_guard_and_no_overriding_claude_environment(self):
        self._run([CLAUDE_INIT, CLAUDE_TEXT, CLAUDE_RESULT], env={
            "CLAUDE_CODE_EFFORT_LEVEL": "low", "CLAUDE_CODE_RETRY_WATCHDOG": "1",
        })
        seen = json.loads(self.record.read_text())["env"]
        self.assertEqual(seen["SUPERPOWERS_HYBRID_DEPTH"], "1")
        self.assertNotIn("CLAUDE_CODE_EFFORT_LEVEL", seen)
        self.assertNotIn("CLAUDE_CODE_RETRY_WATCHDOG", seen)

    def test_recursion_guard_blocks_claude_before_launch(self):
        code, result = self._run([CLAUDE_RESULT], env={"SUPERPOWERS_HYBRID_DEPTH": "1"})
        self.assertEqual((code, result["status"]), (self.mod.EXIT_RECURSION, "blocked_recursion"))
        self.assertFalse(self.record.exists())

    def test_structured_permission_denial_with_exit_zero_blocks(self):
        denial = {"tool_name": "Write", "tool_use_id": "t-1", "tool_input": {"file_path": "/outside/w.txt"}}
        code, result = self._run([CLAUDE_INIT, CLAUDE_TEXT, {**CLAUDE_RESULT, "permission_denials": [denial]}])
        self.assertEqual((code, result["status"]), (self.mod.EXIT_PERMISSION_BLOCKED, "permission_blocked"))
        self.assertTrue(result["process_ok"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["permission_warnings"], ["Claude denied Write (/outside/w.txt)."])
        self.assertEqual(self.output_file.read_text(encoding="utf-8"), "clean verdict")

    def test_unavailable_tool_and_runtime_sandbox_failure_block(self):
        for content in (
            "<tool_use_error>Error: No such tool available: Bash. Bash is disabled for this session.</tool_use_error>",
            "Sandbox is required but failed to initialize: Failed to create bridge sockets after 5 attempts.",
        ):
            for shaped in (content, [{"type": "text", "text": content}]):
                with self.subTest(content=shaped):
                    code, result = self._run([CLAUDE_INIT, claude_tool_result(shaped, is_error=True), CLAUDE_RESULT])
                    self.assertEqual(code, self.mod.EXIT_PERMISSION_BLOCKED)
                    self.assertEqual(len(result["permission_warnings"]), 1)

    def test_denial_wording_in_file_contents_or_command_output_is_not_a_denial(self):
        text = "permission denied\nSandbox is required but failed to initialize\nNo such tool available: Bash"
        events = [
            CLAUDE_INIT,
            claude_tool_result(f"1\t{text}", is_error=False),
            claude_tool_result("Sandbox is required but failed to initialize", is_error=False),
            claude_tool_result(f"Exit code 1\n{text}", is_error=True),
            CLAUDE_TEXT, CLAUDE_RESULT,
        ]
        code, result = self._run(events, stderr="auto-denied is only a word in this hint\n")
        self.assertEqual((code, result["status"]), (self.mod.EXIT_OK, "completed"))
        self.assertEqual(result["permission_warnings"], [])

    def test_workspace_write_refuses_to_launch_without_sandbox_dependencies(self):
        for present, missing in ((("bwrap",), "socat"), (("socat",), "bwrap"), ((), "bwrap, socat")):
            with self.subTest(missing=missing):
                for old in self.bin_dir.iterdir():
                    old.unlink()
                self.output_file.write_text("earlier response", encoding="utf-8")
                code, result = self._run([CLAUDE_RESULT], access="workspace-write", sandbox=present)
                self.assertEqual((code, result["status"]), (self.mod.EXIT_MISSING_BINARY, "missing_binary"))
                self.assertIn(f"missing: {missing}.", result["error"])
                self.assertIn("sandbox", result["error"])
                self.assertFalse(self.record.exists())
                self.assertEqual(self.output_file.read_text(encoding="utf-8"), "earlier response")

    def test_read_only_does_not_need_sandbox_dependencies(self):
        code, _ = self._run([CLAUDE_INIT, CLAUDE_TEXT, CLAUDE_RESULT], sandbox=())
        self.assertEqual(code, self.mod.EXIT_OK)

    def test_startup_refusal_reports_the_result_error_instead_of_the_last_stderr_line(self):
        refusal = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                   "errors": ["sandbox required but unavailable"], "permission_denials": []}
        code, result = self._run([refusal], exit_code=1, stderr="Error: details\n  unrelated hint\n")
        self.assertEqual((code, result["status"]), (self.mod.EXIT_FAILED, "failed"))
        self.assertEqual(result["error"], "sandbox required but unavailable")

    def test_error_result_is_never_success_even_with_success_subtype(self):
        failed = {**CLAUDE_RESULT, "is_error": True, "result": "API Error: overloaded"}
        for exit_code, status in ((1, "failed"), (0, "invalid_output")):
            with self.subTest(exit_code=exit_code):
                _, result = self._run([CLAUDE_INIT, failed], exit_code=exit_code)
                self.assertEqual(result["status"], status)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], "API Error: overloaded")
                self.assertFalse(self.output_file.exists())

    def test_malformed_missing_or_empty_result_is_invalid_output(self):
        cases = {
            "malformed": [CLAUDE_INIT, "{broken", CLAUDE_RESULT],
            "missing": [CLAUDE_INIT, CLAUDE_TEXT],
            "empty": [CLAUDE_INIT, {**CLAUDE_RESULT, "result": "  "}],
            "silent": [],
        }
        for name, events in cases.items():
            with self.subTest(case=name):
                code, result = self._run(events)
                self.assertEqual((code, result["status"]), (self.mod.EXIT_INVALID_OUTPUT, "invalid_output"))
                self.assertTrue(result["error"])


if __name__ == "__main__":
    unittest.main()
