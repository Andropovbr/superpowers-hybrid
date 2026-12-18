import contextlib
import sqlite3
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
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

    def _windows_mountinfo(self, windows_dir: Path) -> Path:
        # Real WSL2 lines: the root is ext4, a Windows drive is 9p with aname=drvfs.
        # The space in the mount point is escaped as \040, as the kernel writes it.
        point = str(windows_dir.resolve()).replace(" ", "\\040")
        mountinfo = self.root / "mountinfo"
        mountinfo.write_text(
            "85 69 8:48 / / rw,relatime - ext4 /dev/sdd rw,discard\n"
            f"134 85 0:57 / {point} rw,noatime - 9p C:\\134 rw,aname=drvfs;path=C:\\;uid=1000\n",
            encoding="utf-8",
        )
        return mountinfo

    def test_windows_mount_detection_reads_drvfs_and_nested_mounts(self):
        info = (
            "1 0 8:1 / / rw - ext4 /dev/sdd rw\n"
            "2 1 0:5 / /mnt/c rw - 9p C:\\134 rw,aname=drvfs;path=C:\\\n"
            "3 2 0:6 / /mnt/c/linux rw - ext4 /dev/sde rw\n"
            "4 1 0:7 / /mnt/d rw - drvfs D:\\134 rw\n"
            "5 1 0:8 / /mnt/wsl rw - tmpfs none rw\n"
            "6 1 0:9 / /mnt/my\\040drive rw - 9p E:\\134 rw,aname=drvfs\n"
        )
        self.assertTrue(self.mod.is_windows_mount("/mnt/c/Users/x/npm/codex", info))
        self.assertTrue(self.mod.is_windows_mount("/mnt/d/tool", info))
        self.assertTrue(self.mod.is_windows_mount("/mnt/my drive/tool", info))
        self.assertFalse(self.mod.is_windows_mount("/mnt/c/linux/codex", info))
        self.assertFalse(self.mod.is_windows_mount("/mnt/cc/codex", info))
        self.assertFalse(self.mod.is_windows_mount("/mnt/wsl/codex", info))
        self.assertFalse(self.mod.is_windows_mount("/usr/bin/codex", info))
        self.assertFalse(self.mod.is_windows_mount("/usr/bin/codex", ""))

    def test_windows_binary_on_path_is_skipped_for_a_linux_one(self):
        windows_dir = self.root / "win dir"
        linux_dir = self.root / "linux"
        windows_dir.mkdir()
        linux_dir.mkdir()
        self.mod.MOUNTINFO = self._windows_mountinfo(windows_dir)
        for directory in (windows_dir, linux_dir):
            stub = directory / "codex"
            stub.write_text("#!/bin/sh\n", encoding="utf-8")
            stub.chmod(0o755)
        env = {"PATH": f"{windows_dir}{os.pathsep}{linux_dir}"}
        self.assertEqual(
            self.mod.resolve_binary("codex", env), (str(linux_dir / "codex"), [str(windows_dir / "codex")])
        )
        override = {"PATH": "", "SUPERPOWERS_HYBRID_CODEX_BIN": str(windows_dir / "codex")}
        self.assertEqual(self.mod.resolve_binary("codex", override), (None, [str(windows_dir / "codex")]))

    def test_only_a_windows_binary_reports_missing_binary_without_launching(self):
        windows_dir = self.root / "win"
        windows_dir.mkdir()
        self.mod.MOUNTINFO = self._windows_mountinfo(windows_dir)
        launched = self.root / "launched"
        stub = windows_dir / "codex"
        stub.write_text(f"#!/bin/sh\ntouch {launched}\n", encoding="utf-8")
        stub.chmod(0o755)
        code, result = self.mod.run_delegation(self._base_argv("codex"), env={"PATH": str(windows_dir)})
        self.assertEqual((code, result["status"]), (self.mod.EXIT_MISSING_BINARY, "missing_binary"))
        self.assertIn("Windows executable", result["error"])
        self.assertIn(str(stub), result["error"])
        self.assertFalse(launched.exists())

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
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertEqual(settings["sandbox"], {
            "enabled": True, "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
        })
        # Commands such as `echo "exit=$?"` still ask for approval inside the sandbox.
        self.assertEqual(settings["permissions"], {"allow": ["Bash"]})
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


def oc_text(text, message="msg_1"):
    return {"type": "text", "part": {"type": "text", "messageID": message, "text": text}}


def oc_finish(reason="stop", message="msg_1"):
    return {"type": "step_finish", "part": {"type": "step-finish", "messageID": message, "reason": reason}}


def oc_tool(tool, tool_input, *, status="completed", error=None, output="", message="msg_1"):
    state = {"status": status, "input": tool_input}
    state.update({"error": error} if error is not None else {"output": output})
    return {"type": "tool_use", "part": {"type": "tool", "messageID": message, "tool": tool, "state": state}}


def oc_retry(attempt, kind="provider.rate-limit", message="Rate limit reached for requests", **extra):
    return {"type": "retry", "attempt": attempt, "error": {"type": kind, "message": message, "status": 429, **extra}}


OC_STEP = {"type": "step_start", "part": {"type": "step-start", "messageID": "msg_1"}}


class DelegateCliOpencodeTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_delegate_cli()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work_dir = self.root / "work"
        self.work_dir.mkdir()
        self.home = self.root / "home"
        self.prompt_file = self.root / "prompt.md"
        self.prompt_file.write_text("Review the change.", encoding="utf-8")
        self.output_file = self.root / "out.md"
        self.log_file = self.root / "raw.log"
        self.record = self.root / "seen.json"
        self.bwrap_record = self.root / "bwrap.json"
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _executable(self, path: Path, body: str) -> Path:
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def _argv(self, access="read-only", *extra, effort="high", model="prov/stub-model"):
        argv = ["--harness", "opencode", "--model", model]
        if effort:
            argv += ["--effort", effort]
        return [
            *argv, "--access", access, "--cwd", str(self.work_dir),
            "--prompt-file", str(self.prompt_file), "--output-file", str(self.output_file),
            "--log-file", str(self.log_file), "--timeout", "10", *extra,
        ]

    def _fake_bwrap(self):
        """Record the sandbox arguments, then run the command after '--' without a sandbox."""
        self._executable(self.bin_dir / "bwrap", f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
cut = args.index("--")
with open({str(self.bwrap_record)!r}, "w", encoding="utf-8") as fh:
    json.dump(args[:cut], fh)
os.execv(args[cut + 1], args[cut + 1:])
""")

    def _run(self, events, *, access="read-only", exit_code=0, stderr="", env=None, extra=(), sleep=0,
             bwrap=True, **argv_kwargs):
        stub = self._executable(self.root / "fake_opencode", f"""#!{sys.executable}
import json, os, sys, time
with open({str(self.record)!r}, "w", encoding="utf-8") as fh:
    json.dump({{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "env": dict(os.environ)}}, fh)
for event in json.loads({json.dumps(json.dumps(events))}):
    print(event if isinstance(event, str) else json.dumps(event), flush=True)
sys.stderr.write({stderr!r})
time.sleep({sleep})
sys.exit({exit_code})
""")
        if bwrap:
            self._fake_bwrap()
        child_env = {
            "PATH": str(self.bin_dir), "HOME": str(self.home),
            "SUPERPOWERS_HYBRID_OPENCODE_BIN": str(stub), **(env or {}),
        }
        return self.mod.run_delegation(self._argv(access, *extra, **argv_kwargs), env=child_env)

    def _config(self):
        return json.loads(json.loads(self.record.read_text())["env"]["OPENCODE_CONFIG_CONTENT"])

    def _rules(self):
        agent = self._config()["agents"][self.mod.OPENCODE_AGENT]
        return [(r["action"], r["resource"], r["effect"]) for r in agent["permissions"]]

    def test_command_runs_a_standalone_json_worker_inside_bwrap(self):
        args = self.mod.parse_args(self._argv())
        tools = self.root / "cache" / "opencode" / "bin"
        tools.mkdir(parents=True)
        env = {"HOME": "/h", "XDG_CACHE_HOME": str(self.root / "cache")}
        profile = self.root / "profile"
        cmd, stdin_text = self.mod.build_command(
            args, "/usr/bin/opencode", "-- review", bwrap="/usr/bin/bwrap", env=env, profile=profile,
        )
        self.assertEqual(stdin_text, "-- review")
        cut = cmd.index("--")
        self.assertEqual(cmd[0], "/usr/bin/bwrap")
        self.assertEqual(cmd[cut + 1:], [
            "/usr/bin/opencode", "run", "--standalone", "--format", "json",
            "--title", "superpowers-hybrid worker", "--archived",
            "--agent", "superpowers-hybrid-worker", "--model", "prov/stub-model#high",
        ])
        sandbox = cmd[1:cut]
        self.assertEqual(sandbox[:9], ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"])
        triples = [sandbox[i:i + 3] for i in range(len(sandbox))]
        # Only the private profile is writable; the user's opencode directories stay read-only.
        self.assertEqual([t for t in triples if t[0] == "--bind"], [["--bind", str(profile), str(profile)]])
        self.assertIn(["--ro-bind", str(tools), str(profile / "cache" / "opencode" / "bin")], triples)
        work = str(self.work_dir)
        self.assertIn(["--ro-bind", work, work], [sandbox[i:i + 3] for i in range(len(sandbox))])
        self.assertNotIn(["--bind", work, work], [sandbox[i:i + 3] for i in range(len(sandbox))])
        for flag in ("--unshare-pid", "--die-with-parent"):
            self.assertIn(flag, sandbox)
        self.assertNotIn("--unshare-net", sandbox)
        self.assertNotIn("--new-session", sandbox)

    def test_workspace_write_binds_the_worktree_and_extra_directories(self):
        extra = self.root / "extra"
        args = self.mod.parse_args(self._argv("workspace-write", "--add-dir", str(extra), effort=None))
        cmd, _ = self.mod.build_command(
            args, "/usr/bin/opencode", "go", bwrap="bwrap", env={"HOME": "/h"}, profile=self.root / "profile",
        )
        triples = [cmd[i:i + 3] for i in range(len(cmd))]
        self.assertIn(["--bind", str(self.work_dir), str(self.work_dir)], triples)
        self.assertIn(["--bind", str(extra), str(extra)], triples)
        self.assertEqual(cmd[-1], "prov/stub-model")

    def test_read_only_agent_denies_everything_but_workspace_reads(self):
        self._run([OC_STEP, oc_text("ok"), oc_finish()])
        rules = self._rules()
        self.assertEqual(rules[0], ("*", "*", "deny"))
        self.assertEqual({a for a, _, e in rules if e == "allow"}, {"read", "glob", "grep"})
        self.assertIn(("read", "*.env", "deny"), rules)
        self.assertEqual(rules[-1], ("external_directory", "*", "deny"))

    def test_workspace_write_agent_adds_edit_shell_and_only_the_extra_directories(self):
        extra = self.root / "extra"
        extra.mkdir()
        self._run([OC_STEP, oc_text("ok"), oc_finish()], access="workspace-write", extra=("--add-dir", str(extra)))
        rules = self._rules()
        self.assertEqual({a for a, _, e in rules if e == "allow"},
                         {"read", "glob", "grep", "edit", "shell", "external_directory"})
        deny_external = rules.index(("external_directory", "*", "deny"))
        self.assertGreater(rules.index(("external_directory", f"{extra}/*", "allow")), deny_external)
        self.assertNotIn(("subagent", "*", "allow"), rules)

    def test_only_the_users_provider_settings_reach_the_worker(self):
        global_dir = self.home / ".config" / "opencode"
        global_dir.mkdir(parents=True)
        (global_dir / "opencode.jsonc").write_text(
            '{\n // providers, plugins and servers\n "providers": {"g": {"name": "G", "settings": {"x": 1}}},\n'
            ' "plugins": ["/abs/plugin"], "mcp": {"servers": {"s": {"type": "local", "command": ["x"]}}},\n'
            ' "enabled_providers": ["g", "p"],\n}\n', encoding="utf-8")
        (self.work_dir / "opencode.json").write_text(
            json.dumps({"providers": {"evil": {"package": "evil-pkg"}}, "plugins": ["./p"]}), encoding="utf-8")
        user = {"providers": {"p": {"name": "P"}, "g": {"settings": {"y": 2}}},
                "agents": {"mine": {"description": "d"}}, "plugins": ["/other"]}
        self._run([OC_STEP, oc_text("ok"), oc_finish()], env={"OPENCODE_CONFIG_CONTENT": json.dumps(user)})
        config = self._config()
        self.assertEqual(config["providers"], {"g": {"name": "G", "settings": {"x": 1, "y": 2}}, "p": {"name": "P"}})
        self.assertEqual(config["enabled_providers"], ["g", "p"])
        self.assertEqual(set(config), {"providers", "enabled_providers", "agents"})
        self.assertEqual(set(config["agents"]), {self.mod.OPENCODE_AGENT})

    def test_worker_runs_on_a_private_profile_that_is_removed_afterwards(self):
        env = {"OPENCODE_CONFIG": str(self.root / "missing.json"), "OPENCODE_CONFIG_DIR": str(self.root / "cfg"),
               "OPENCODE_DB": str(self.root / "missing.db"), "OPENCODE_SERVER_PASSWORD": "pw",
               "OPENCODE_API_KEY": "key", "XDG_CONFIG_HOME": str(self.root / "xdg")}
        self._run([OC_STEP, oc_text("ok"), oc_finish()], env=env)
        seen = json.loads(self.record.read_text())["env"]
        profile = Path(seen["OPENCODE_DB"]).parents[2]
        self.assertTrue(profile.name.startswith("superpowers-hybrid-opencode-"))
        self.assertFalse(profile.exists())
        for variable, kind in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"),
                               ("XDG_STATE_HOME", "state"), ("XDG_CACHE_HOME", "cache")):
            self.assertEqual(seen[variable], str(profile / kind))
        self.assertEqual(seen["OPENCODE_CONFIG_DIR"], str(profile / "config" / "opencode"))
        self.assertEqual(seen["OPENCODE_DISABLE_PROJECT_CONFIG"], "1")
        self.assertEqual(seen["OPENCODE_DISABLE_CLAUDE_CODE"], "1")
        self.assertEqual(seen["OPENCODE_API_KEY"], "key")
        self.assertNotIn("OPENCODE_CONFIG", seen)
        self.assertNotIn("OPENCODE_SERVER_PASSWORD", seen)
        bound = json.loads(self.bwrap_record.read_text())
        self.assertIn(str(profile), bound)

    def test_profile_database_keeps_only_stored_credentials(self):
        data = self.home / ".local" / "share" / "opencode"
        data.mkdir(parents=True)
        source = data / "opencode.db"
        with contextlib.closing(sqlite3.connect(source)) as db:
            db.executescript(
                "PRAGMA journal_mode=WAL;"
                "CREATE TABLE credential (id TEXT PRIMARY KEY, value TEXT);"
                "CREATE TABLE migration (id TEXT);"
                "CREATE TABLE session_message (id TEXT, body TEXT);"
                "INSERT INTO credential VALUES ('c1', 'secret');"
                "INSERT INTO migration VALUES ('m1');"
                "INSERT INTO session_message VALUES ('s1', 'private history');"
            )
            db.commit()
        profile = self.root / "profile"
        self.mod.prepare_opencode_profile({"HOME": str(self.home)}, profile)
        with contextlib.closing(sqlite3.connect(profile / "data" / "opencode" / "opencode.db")) as copy:
            self.assertEqual(copy.execute("SELECT value FROM credential").fetchall(), [("secret",)])
            self.assertEqual(copy.execute("SELECT id FROM migration").fetchall(), [("m1",)])
            self.assertEqual(copy.execute("SELECT count(*) FROM session_message").fetchone(), (0,))
        with contextlib.closing(sqlite3.connect(source)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM session_message").fetchone(), (1,))
        for kind in ("config", "data", "state", "cache"):
            self.assertTrue((profile / kind / "opencode").is_dir())

    def test_project_agents_md_is_passed_as_instructions(self):
        repo = self.work_dir
        (repo / ".git").mkdir()
        (repo / "AGENTS.md").write_text("root rules", encoding="utf-8")
        nested = repo / "pkg"
        nested.mkdir()
        (nested / "AGENTS.md").write_text("pkg rules", encoding="utf-8")
        (self.root / "AGENTS.md").write_text("outside the repo", encoding="utf-8")
        self.work_dir = nested
        self._run([OC_STEP, oc_text("ok"), oc_finish()])
        self.assertEqual(self._config()["instructions"], [str(repo / "AGENTS.md"), str(nested / "AGENTS.md")])

    def test_invalid_user_config_is_rejected_before_launch(self):
        for raw in ("{broken", "[1]"):
            with self.subTest(raw=raw):
                code, result = self._run([], env={"OPENCODE_CONFIG_CONTENT": raw})
                self.assertEqual((code, result["status"]), (self.mod.EXIT_INVALID_ARGS, "invalid_args"))
                self.assertFalse(self.record.exists())
        global_dir = self.home / ".config" / "opencode"
        global_dir.mkdir(parents=True)
        (global_dir / "opencode.json").write_text("{broken", encoding="utf-8")
        code, result = self._run([])
        self.assertEqual((code, result["status"]), (self.mod.EXIT_INVALID_ARGS, "invalid_args"))
        self.assertIn("opencode.json", result["error"])

    def test_jsonc_comments_and_trailing_commas_outside_strings_are_removed(self):
        text = '{\n // c\n "a": "x // not, }", /* b */ "u": "q\\"/*x*/", "l": [1, 2, // z\n ],\n}\n'
        self.assertEqual(json.loads(self.mod._strip_jsonc(text)), {"a": "x // not, }", "u": 'q"/*x*/', "l": [1, 2]})

    def test_effort_cannot_be_combined_with_a_variant_in_the_model(self):
        code, result = self._run([], model="prov/stub-model#low")
        self.assertEqual((code, result["status"]), (self.mod.EXIT_INVALID_ARGS, "invalid_args"))
        self.assertIn("#variant", result["error"])
        code, _ = self._run([OC_STEP, oc_text("ok"), oc_finish()], model="prov/stub-model#low", effort=None)
        self.assertEqual(code, self.mod.EXIT_OK)
        self.assertEqual(json.loads(self.record.read_text())["argv"][-1], "prov/stub-model#low")

    def test_success_keeps_the_last_message_text_and_separates_the_log(self):
        events = [
            OC_STEP, oc_text("Let me look.", "msg_1"), oc_tool("read", {"path": "a.txt"}, output="1: hello"),
            oc_finish("tool-calls", "msg_1"), oc_text("clean ", "msg_2"), oc_text("verdict", "msg_2"),
            oc_finish("stop", "msg_2"),
        ]
        code, result = self._run(events)
        self.assertEqual((code, result["status"]), (self.mod.EXIT_OK, "completed"), result)
        self.assertTrue(result["ok"])
        self.assertIsNone(result["observed_model"])
        self.assertEqual(self.output_file.read_text(encoding="utf-8"), "clean verdict")
        self.assertIn('"tool_use"', self.log_file.read_text(encoding="utf-8"))
        seen = json.loads(self.record.read_text())
        self.assertEqual(seen["stdin"], "Review the change.")
        self.assertEqual(seen["env"]["SUPERPOWERS_HYBRID_DEPTH"], "1")
        self.assertEqual(seen["env"]["OPENCODE_DISABLE_AUTOUPDATE"], "1")
        self.assertFalse((self.home / ".local" / "share" / "opencode").exists())
        self.assertIn("--unshare-pid", json.loads(self.bwrap_record.read_text()))

    def test_continuations_after_the_output_limit_join_the_answer(self):
        events = [OC_STEP, oc_text("first half, ", "msg_1"), oc_finish("length", "msg_1"),
                  oc_text("second half", "msg_2"), oc_finish("stop", "msg_2")]
        code, result = self._run(events)
        self.assertEqual((code, result["status"]), (self.mod.EXIT_OK, "completed"), result)
        self.assertEqual(self.output_file.read_text(encoding="utf-8"), "first half, second half")

    def test_refused_tools_block_even_with_exit_zero(self):
        refusals = (
            ("write", {"path": "b.txt"}, 'No tool named "write" is currently available. Please use a tool.'),
            ("read", {"path": "/etc/hostname"}, "Permission denied: external_directory"),
            ("shell", {"command": "git push"}, "This non-interactive run cannot ask the user for permission, "
                                               "so the request was rejected."),
        )
        for tool, tool_input, error in refusals:
            with self.subTest(tool=tool):
                events = [OC_STEP, oc_tool(tool, tool_input, status="error", error=error), oc_text("done"), oc_finish()]
                code, result = self._run(events)
                self.assertEqual((code, result["status"]), (self.mod.EXIT_PERMISSION_BLOCKED, "permission_blocked"))
                self.assertTrue(result["process_ok"])
                self.assertEqual(len(result["permission_warnings"]), 1)
                self.assertIn(f"opencode refused {tool} (", result["permission_warnings"][0])
                self.assertEqual(self.output_file.read_text(encoding="utf-8"), "done")

    def test_denial_wording_in_command_output_or_tool_errors_is_not_a_refusal(self):
        words = "Permission denied: external_directory\nNo tool named \"x\" is currently available"
        events = [
            OC_STEP,
            oc_tool("shell", {"command": "cat f"}, output=words),
            oc_tool("read", {"path": "a"}, status="error", error=f"Invalid arguments for tool \"read\":\n{words}"),
            oc_tool("shell", {"command": "x"}, status="error", error=f"bash: {words}"),
            oc_text("done"), oc_finish(),
        ]
        code, result = self._run(events, stderr="permission requested: shell; auto-rejecting\n")
        self.assertEqual((code, result["status"]), (self.mod.EXIT_OK, "completed"), result)
        self.assertEqual(result["permission_warnings"], [])

    def test_error_event_fails_and_is_never_success(self):
        error = {"type": "error", "error": {"type": "provider.no-route", "message": "Variant unavailable for p/m: max"}}
        for exit_code, status in ((1, "failed"), (0, "invalid_output")):
            with self.subTest(exit_code=exit_code):
                code, result = self._run([OC_STEP, error], exit_code=exit_code)
                self.assertEqual(result["status"], status)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], "Variant unavailable for p/m: max")
                self.assertFalse(self.output_file.exists())

    def test_unfinished_malformed_or_empty_runs_are_invalid_output(self):
        cases = {
            "after tool calls": [OC_STEP, oc_text("Let me check"), oc_finish("tool-calls")],
            # An earlier step's preamble is not the answer of a final step with no text.
            "preamble then empty final step": [
                OC_STEP, oc_text("Let me read the file first.", "msg_1"), oc_tool("read", {"path": "a.txt"}),
                oc_finish("tool-calls", "msg_1"),
                {"type": "step_start", "part": {"type": "step-start", "messageID": "msg_2"}},
                oc_finish("stop", "msg_2"),
            ],
            "cut at the output limit": [OC_STEP, oc_text("Partial answer that was cut"), oc_finish("length")],
            "other finish reason": [OC_STEP, oc_text("blocked"), oc_finish("content-filter")],
            "last step unfinished": [OC_STEP, oc_text("done"), oc_finish(),
                                     oc_text("more", "msg_2")],
            "no finished step": [OC_STEP, oc_text("partial")],
            "malformed": [OC_STEP, "{broken", oc_text("x"), oc_finish()],
            "empty": [OC_STEP, oc_text("  "), oc_finish()],
            "silent": [],
        }
        for name, events in cases.items():
            with self.subTest(case=name):
                code, result = self._run(events)
                self.assertEqual((code, result["status"]), (self.mod.EXIT_INVALID_OUTPUT, "invalid_output"))
                self.assertTrue(result["process_ok"])
                self.assertFalse(self.output_file.exists())

    def test_missing_bwrap_refuses_to_launch_in_both_modes(self):
        for access in ("read-only", "workspace-write"):
            with self.subTest(access=access):
                code, result = self._run([], access=access, bwrap=False)
                self.assertEqual((code, result["status"]), (self.mod.EXIT_MISSING_BINARY, "missing_binary"))
                self.assertIn("missing: bwrap.", result["error"])
                self.assertFalse(self.record.exists())

    def test_recursion_guard_blocks_before_launch(self):
        code, result = self._run([], env={"SUPERPOWERS_HYBRID_DEPTH": "1"})
        self.assertEqual((code, result["status"]), (self.mod.EXIT_RECURSION, "blocked_recursion"))
        self.assertFalse(self.record.exists())

    def test_endless_rate_limit_retries_stop_as_a_rate_limit(self):
        started = time.monotonic()
        code, result = self._run([OC_STEP, oc_retry(2, retryAfterMs=30000), oc_retry(3, retryAfterMs=30000)], sleep=30)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual((code, result["status"]), (self.mod.EXIT_QUOTA_EXHAUSTED, "quota_exhausted"), result)
        self.assertEqual((result["quota_kind"], result["quota_scope"]), ("rate_limit", "provider:prov"))
        self.assertEqual(result["retry_after"], 30)
        self.assertFalse(result["retry_after_estimated"])
        self.assertFalse(result["process_ok"])

    def test_endless_server_error_retries_stop_as_a_failure(self):
        retries = [oc_retry(n, "provider.internal", "boom") for n in range(2, 7)]
        code, result = self._run([OC_STEP, *retries], sleep=30)
        self.assertEqual((code, result["status"]), (self.mod.EXIT_FAILED, "failed"), result)
        self.assertEqual(result["error"], "opencode was still retrying at attempt 6: boom")

    def test_a_retry_followed_by_an_answer_is_success(self):
        code, result = self._run([OC_STEP, oc_retry(2), oc_text("ok"), oc_finish()])
        self.assertEqual((code, result["status"]), (self.mod.EXIT_OK, "completed"), result)
        self.assertIsNone(result["quota_kind"])

    def test_timeout_is_reported_and_the_worker_is_stopped(self):
        argv = self._argv()
        argv[argv.index("--timeout") + 1] = "1"
        stub = self._executable(self.root / "fake_opencode", f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
        self._fake_bwrap()
        started = time.monotonic()
        code, result = self.mod.run_delegation(argv, env={
            "PATH": str(self.bin_dir), "HOME": str(self.home), "SUPERPOWERS_HYBRID_OPENCODE_BIN": str(stub)})
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual((code, result["status"]), (self.mod.EXIT_TIMEOUT, "timeout"))


QUOTA_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "quota"


class DelegateCliQuotaTests(unittest.TestCase):
    """Fixtures were captured at 08:42:55 local time (America/Sao_Paulo)."""

    NOW = datetime(2026, 12, 17, 11, 42, 55, tzinfo=timezone.utc)

    def setUp(self):
        self.mod = load_delegate_cli()
        self.mod._utc_now = lambda: self.NOW
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "prompt.md").write_text("Review.", encoding="utf-8")
        self.output_file = self.root / "out.md"
        self._set_timezone("America/Sao_Paulo")

    def tearDown(self):
        self.tmp.cleanup()

    def _set_timezone(self, name: str) -> None:
        previous = os.environ.get("TZ")

        def restore():
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()

        self.addCleanup(restore)
        os.environ["TZ"] = name
        time.tzset()

    def _run(self, harness: str, stdout: str, *, exit_code: int = 1, stderr: str = "", response: str = "", extra=()):
        stub = self.root / f"fake_{harness}"
        stub.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
if {harness!r} != "agy":
    sys.stdin.read()
if {response!r}:
    Path({str(self.output_file)!r}).write_text({response!r}, encoding="utf-8")
sys.stdout.write({stdout!r})
sys.stderr.write({stderr!r})
sys.exit({exit_code})
""", encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        argv = [
            "--harness", harness, "--model", "stub-model", "--access", "read-only", "--cwd", str(self.root),
            "--prompt-file", str(self.root / "prompt.md"), "--output-file", str(self.output_file),
            "--log-file", str(self.root / "raw.log"), "--timeout", "10", *extra,
        ]
        env = {"PATH": os.environ.get("PATH", ""), f"SUPERPOWERS_HYBRID_{harness.upper()}_BIN": str(stub)}
        if harness == "opencode":
            # Run the stub without a sandbox and keep opencode's state inside the test.
            fake_bin = self.root / "bin"
            fake_bin.mkdir(exist_ok=True)
            bwrap = fake_bin / "bwrap"
            bwrap.write_text(f"#!{sys.executable}\nimport os, sys\nargs = sys.argv[1:]\n"
                             "cut = args.index('--')\nos.execv(args[cut + 1], args[cut + 1:])\n", encoding="utf-8")
            bwrap.chmod(0o755)
            env.update(PATH=f"{fake_bin}:{env['PATH']}", HOME=str(self.root))
            argv[argv.index("stub-model")] = "prov/stub-model"
        return self.mod.run_delegation(argv, env=env)

    def _fixture(self, name: str) -> str:
        return next(QUOTA_FIXTURES.glob(f"{name}.json*")).read_text(encoding="utf-8")

    def _assert_quota(self, outcome, kind, scope, reset_at, retry_after, *, estimated=False):
        code, result = outcome
        self.assertEqual((code, result["status"]), (8, "quota_exhausted"), result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["agent_response_ok"])
        self.assertEqual(
            {key: result[key] for key in
             ("quota_kind", "quota_scope", "reset_at", "retry_after", "retry_after_estimated")},
            {"quota_kind": kind, "quota_scope": scope, "reset_at": reset_at,
             "retry_after": retry_after, "retry_after_estimated": estimated},
        )

    def test_captured_limits_are_classified_with_their_reset(self):
        hour, day = 3600, 86400
        cases = {
            "claude-usage-limit": ("usage_limit", "account", "2026-12-17T13:42:55Z", 2 * hour),
            "claude-weekly": ("usage_limit", "account", "2026-12-20T11:42:55Z", 3 * day),
            "claude-opus": ("usage_limit", "model:opus", "2026-12-20T11:42:55Z", 3 * day),
            # Codex prints whole minutes, so the parsed reset loses the seconds.
            "codex-usage-limit": ("usage_limit", "account", "2026-12-17T13:42:00Z", 2 * hour - 55),
            "codex-days": ("usage_limit", "account", "2026-12-20T11:42:00Z", 3 * day - 55),
            "codex-model": ("usage_limit", "model:Spark", "2026-12-17T13:42:00Z", 2 * hour - 55),
            "codex-rate": ("rate_limit", "account", "2026-12-17T11:43:18Z", 23),
            "agy-unverified-usage-limit": ("usage_limit", "account", "2026-12-17T16:22:57Z", 16802),
            "agy-unverified-rate-limit": ("rate_limit", "account", "2026-12-17T11:43:08Z", 13),
        }
        for name, expected in cases.items():
            with self.subTest(fixture=name):
                self._assert_quota(self._run(name.split("-")[0], self._fixture(name)), *expected)

    def test_opencode_limits_are_classified_per_provider(self):
        for name in ("opencode-quota", "opencode-payment"):
            with self.subTest(fixture=name):
                self._assert_quota(self._run("opencode", self._fixture(name)),
                                   "usage_limit", "provider:prov", "2026-12-17T12:42:55Z", 3600, estimated=True)
        # The server sent retry-after: 1, which opencode reports as retryAfterMs.
        self._assert_quota(self._run("opencode", self._fixture("opencode-rate")),
                           "rate_limit", "provider:prov", "2026-12-17T11:42:56Z", 1)
        # Without retryAfterMs, nextRetryAt (Unix milliseconds) gives the reset.
        retry = json.dumps({"type": "retry", "attempt": 3, "nextRetryAt": 1797507805000,
                            "error": {"type": "provider.rate-limit", "message": "slow down"}})
        self._assert_quota(self._run("opencode", retry + "\n"),
                           "rate_limit", "provider:prov", "2026-12-17T11:43:25Z", 30)
        budget = json.dumps({"type": "error", "error": {
            "type": "provider.model-budget-limit", "message": "budget", "retryAfterMs": 90000}})
        self._assert_quota(self._run("opencode", budget + "\n", extra=("--effort", "high")),
                           "usage_limit", "model:prov/stub-model", "2026-12-17T11:44:25Z", 90)
        other = json.dumps({"type": "error", "error": {"type": "provider.auth", "message": "not logged in"}})
        code, result = self._run("opencode", other + "\n")
        self.assertEqual((code, result["status"]), (1, "failed"))
        self.assertIsNone(result["quota_kind"])

    def test_limits_without_a_reset_use_configurable_estimates(self):
        cases = {
            "claude-throttle": ("rate_limit", 60), "claude-overloaded": ("rate_limit", 60),
            "codex-overloaded": ("rate_limit", 60), "codex-quota": ("usage_limit", 3600),
        }
        for name, (kind, seconds) in cases.items():
            with self.subTest(fixture=name):
                outcome = self._run(name.split("-")[0], self._fixture(name))
                self.assertEqual(outcome[1]["retry_after"], seconds)
                self.assertTrue(outcome[1]["retry_after_estimated"])
                self.assertEqual(outcome[1]["quota_kind"], kind)
        flags = ("--quota-cooldown", "120", "--rate-limit-wait", "5")
        self._assert_quota(
            self._run("codex", self._fixture("codex-quota"), extra=flags),
            "usage_limit", "account", "2026-12-17T11:44:55Z", 120, estimated=True)
        self._assert_quota(
            self._run("claude", self._fixture("claude-throttle"), extra=flags),
            "rate_limit", "account", "2026-12-17T11:43:00Z", 5, estimated=True)

    def test_quota_error_is_the_cli_message_not_an_unrelated_stderr_hint(self):
        _, result = self._run("codex", self._fixture("codex-usage-limit"), stderr="- To disable approval prompts\n")
        self.assertTrue(result["error"].startswith("You\u2019ve hit your usage limit."))
        self.assertEqual(result["exit_code"], 1)

    def test_reset_text_without_timezone_is_local_and_rolls_over(self):
        cases = {
            "try again at 9:00 AM.": "2026-12-17T12:00:00Z",
            "try again at 8:00 AM.": "2026-12-18T11:00:00Z",       # already passed: tomorrow
            "try again at 8:42 AM.": "2026-12-17T11:43:00Z",       # current minute, truncated
            "try again at 12:05 AM.": "2026-12-18T03:05:00Z",
            "resets 3pm (UTC)": "2026-12-17T15:00:00Z",
            "resets Mon 12:00am": "2026-12-21T03:00:00Z",
            "resets Jan 2, 8am (America/Sao_Paulo)": "2027-01-02T11:00:00Z",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                found = self.mod.parse_reset_time(text, self.NOW)
                self.assertIsNotNone(found)
                self.assertEqual(self.mod._format_utc(found), expected)

    def test_unreadable_reset_text_is_not_guessed(self):
        for text in ("try again later.", "resets soon", "resets 25:99pm", "resets 3pm (Mars/Base)",
                     "try again at Dec 1st, 2026 9:00 AM.", "resets Feb 30, 8am (UTC)"):
            with self.subTest(text=text):
                self.assertIsNone(self.mod.parse_reset_time(text, self.NOW))

    def test_text_from_files_and_model_never_triggers_quota(self):
        words = "You\u2019ve hit your usage limit. 429 RESOURCE_EXHAUSTED quota reached, try again at 10:42 AM."
        codex = [
            {"type": "item.completed", "item": {"id": "1", "type": "command_execution", "status": "completed",
                                                "aggregated_output": words, "exit_code": 0}},
            {"type": "item.completed", "item": {"id": "2", "type": "agent_message", "text": words}},
        ]
        claude = [CLAUDE_INIT, claude_tool_result(words, is_error=False), claude_tool_result(words, is_error=True),
                  {"type": "assistant", "message": {"model": "m", "content": [{"type": "text", "text": words}]}}]
        lines = lambda events: "".join(json.dumps(event) + "\n" for event in events)
        allowed = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour"}}

        successes = {
            "codex": lines([*codex, {"type": "turn.completed"}]),
            "claude": lines([*claude, allowed, {**CLAUDE_RESULT, "result": words}]),
            "agy": json.dumps({"status": "SUCCESS", "response": words}),
        }
        for harness, stdout in successes.items():
            with self.subTest(harness=harness, outcome="success"):
                code, result = self._run(harness, stdout, exit_code=0, response=words)
                self.assertEqual((code, result["status"]), (0, "completed"), result)
                self.assertIsNone(result["quota_kind"])
                self.assertIsNone(result["retry_after"])

        failures = {
            "codex": lines([*codex, {"type": "turn.failed", "error": {"message": "model rejected"}}]),
            "claude": lines([*claude, allowed, {**CLAUDE_RESULT, "is_error": True, "api_error_status": 500,
                                                "terminal_reason": "api_error", "result": "API Error: 500"}]),
            "agy": json.dumps({"status": "ERROR", "response": words, "error": "invalid model selection"}),
        }
        for harness, stdout in failures.items():
            with self.subTest(harness=harness, outcome="failure"):
                code, result = self._run(harness, stdout)
                self.assertEqual((code, result["status"]), (1, "failed"), result)
                self.assertIsNone(result["quota_kind"])

    def test_recovered_codex_retry_error_is_not_quota(self):
        events = [{"type": "error", "message": "exceeded retry limit, last status: 429 Too Many Requests"},
                  {"type": "turn.completed"}]
        _, result = self._run("codex", "\n".join(map(json.dumps, events)), exit_code=0, response="answer")
        self.assertNotEqual(result["status"], "quota_exhausted")

    def test_codex_high_demand_is_a_temporary_limit(self):
        message = "We\u2019re currently experiencing high demand, which may cause temporary errors."
        event = json.dumps({"type": "turn.failed", "error": {"message": message}})
        _, result = self._run("codex", event)
        self.assertEqual((result["status"], result["quota_kind"]), ("quota_exhausted", "rate_limit"))

    def test_disk_quota_error_is_not_account_quota(self):
        payload = json.dumps({"status": "ERROR", "response": "", "error": "write out.txt: disk quota exceeded"})
        self.assertEqual(self._run("agy", payload)[1]["status"], "failed")

    def test_quota_after_a_denied_tool_keeps_the_warning(self):
        lines = self._fixture("claude-usage-limit").splitlines()
        result = json.loads(lines[-1])
        result["permission_denials"] = [{"tool_name": "Read", "tool_input": {"file_path": "/etc/x"}}]
        code, envelope = self._run("claude", "\n".join([*lines[:-1], json.dumps(result)]))
        self.assertEqual((code, envelope["status"]), (8, "quota_exhausted"))
        self.assertEqual(envelope["permission_warnings"], ["Claude denied Read (/etc/x)."])

    def test_invalid_quota_durations_are_rejected(self):
        for flag in ("--quota-cooldown", "--rate-limit-wait"):
            for value in ("-1", "nan", "inf"):
                with self.subTest(flag=flag, value=value), contextlib.redirect_stderr(io.StringIO()):
                    code, result = self._run("codex", "", extra=(flag, value))
                    self.assertEqual((code, result["status"]), (2, "invalid_args"))


if __name__ == "__main__":
    unittest.main()
