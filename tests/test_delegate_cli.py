import importlib.machinery
import importlib.util
import json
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


if __name__ == "__main__":
    unittest.main()
