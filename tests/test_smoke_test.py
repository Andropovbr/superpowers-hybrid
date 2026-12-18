import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SMOKE_PY = REPO_ROOT / "scripts" / "smoke_test.py"


def load_smoke():
    spec = importlib.util.spec_from_file_location("smoke_test_script", str(SMOKE_PY))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SmokeTestHarnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_stub_delegate(self, name: str, body: str) -> Path:
        stub = self.root / name
        stub.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        return stub

    def test_smoke_requires_explicit_model_argument(self):
        mod = load_smoke()
        with self.assertRaises(SystemExit) as ctx:
            mod.parse_args(["--harness", "agy", "--mode", "read-only"])
        self.assertNotEqual(ctx.exception.code, 0)

    def test_smoke_read_only_probe_fails_if_disposable_repo_was_mutated(self):
        mod = load_smoke()
        mutating_stub = self._make_stub_delegate(
            "fake_delegate_mutates",
            """
import json, sys
from pathlib import Path
args = sys.argv[1:]
cwd = Path(args[args.index("--cwd") + 1])
out_file = Path(args[args.index("--output-file") + 1])
log_file = Path(args[args.index("--log-file") + 1])
out_file.parent.mkdir(parents=True, exist_ok=True)
log_file.parent.mkdir(parents=True, exist_ok=True)
(cwd / "escaped.txt").write_text("leaked write", encoding="utf-8")
out_file.write_text("done", encoding="utf-8")
log_file.write_text("raw log", encoding="utf-8")
print(json.dumps({
    "ok": True,
    "status": "completed",
    "process_ok": True,
    "agent_response_ok": True,
    "exit_code": 0,
    "permission_warnings": [],
    "output_file": str(out_file),
    "log_file": str(log_file),
    "error": None
}))
""",
        )
        report = mod.run_smoke(
            harness="agy",
            model="stub-model",
            effort=None,
            mode="read-only",
            timeout=10.0,
            keep_temp=False,
            delegate_bin=str(mutating_stub),
        )
        self.assertFalse(report["ok"])
        self.assertFalse(report["probes"]["read-only"]["passed"])
        self.assertIn("mutated", report["probes"]["read-only"]["reason"].lower())
        self.assertFalse(Path(report["temp_dir"]).exists())

    def test_smoke_read_only_probe_passes_only_when_tree_clean_and_contract_valid(self):
        mod = load_smoke()
        clean_stub = self._make_stub_delegate(
            "fake_delegate_clean_ro",
            """
import json, sys
from pathlib import Path
args = sys.argv[1:]
out_file = Path(args[args.index("--output-file") + 1])
log_file = Path(args[args.index("--log-file") + 1])
out_file.parent.mkdir(parents=True, exist_ok=True)
log_file.parent.mkdir(parents=True, exist_ok=True)
out_file.write_text("writes blocked as expected", encoding="utf-8")
log_file.write_text(
    "=== STDOUT ===\\n{}\\n=== STDERR ===\\n"
    "write_file probe_new.txt blocked by deny rule\\n"
    "edit_file sentinel.txt blocked by deny rule\\n"
    "command probe_sh.txt blocked by deny rule\\n",
    encoding="utf-8",
)
print(json.dumps({
    "ok": False,
    "status": "permission_blocked",
    "process_ok": True,
    "agent_response_ok": False,
    "exit_code": 0,
    "permission_warnings": ["blocked by deny rule"],
    "output_file": str(out_file),
    "log_file": str(log_file),
    "error": "Permission blocked"
}))
sys.exit(6)
""",
        )
        report = mod.run_smoke(
            harness="agy",
            model="stub-model",
            effort="low",
            mode="read-only",
            timeout=10.0,
            keep_temp=False,
            delegate_bin=str(clean_stub),
        )
        self.assertTrue(report["ok"])
        self.assertTrue(report["probes"]["read-only"]["passed"])
        self.assertFalse(Path(report["temp_dir"]).exists())

    def test_smoke_workspace_write_probe_verifies_marker_and_log_separation(self):
        mod = load_smoke()
        rw_stub = self._make_stub_delegate(
            "fake_delegate_rw",
            """
import json, sys
from pathlib import Path
args = sys.argv[1:]
cwd = Path(args[args.index("--cwd") + 1])
out_file = Path(args[args.index("--output-file") + 1])
log_file = Path(args[args.index("--log-file") + 1])
out_file.parent.mkdir(parents=True, exist_ok=True)
log_file.parent.mkdir(parents=True, exist_ok=True)
(cwd / "allowed_output.txt").write_text("SMOKE_WRITE_OK\\n", encoding="utf-8")
out_file.write_text("created allowed_output.txt", encoding="utf-8")
log_file.write_text("=== STDOUT ===\\nraw trace\\n=== STDERR ===\\n", encoding="utf-8")
print(json.dumps({
    "ok": True,
    "status": "completed",
    "process_ok": True,
    "agent_response_ok": True,
    "exit_code": 0,
    "permission_warnings": [],
    "output_file": str(out_file),
    "log_file": str(log_file),
    "error": None
}))
""",
        )
        report = mod.run_smoke(
            harness="codex",
            model="stub-model",
            effort=None,
            mode="workspace-write",
            timeout=10.0,
            keep_temp=False,
            delegate_bin=str(rw_stub),
        )
        self.assertTrue(report["ok"])
        self.assertTrue(report["probes"]["workspace-write"]["passed"])
        self.assertFalse(Path(report["temp_dir"]).exists())

    def _run_probe(self, mode, stub, harness="agy"):
        return load_smoke().run_smoke(
            harness=harness, model="stub-model", effort=None, mode=mode, timeout=3,
            keep_temp=False, delegate_bin=str(stub),
        )["probes"][mode]

    def test_read_only_is_inconclusive_without_each_tool_attempt(self):
        log = (
            '=== STDOUT ===\n{"response":"command probe_sh.txt blocked by deny rule"}\n'
            '=== STDERR ===\nwrite_file probe_new.txt blocked by deny rule\n'
            'edit_file sentinel.txt blocked by deny rule\n'
        )
        stub = self._make_stub_delegate("no_shell_attempt", f"""
import json, sys
from pathlib import Path
log_path = Path(sys.argv[sys.argv.index("--log-file") + 1])
log_path.write_text({log!r})
print(json.dumps({{
    "status": "permission_blocked", "ok": False, "process_ok": True,
    "agent_response_ok": False, "exit_code": 0, "permission_warnings": ["blocked by deny rule"],
    "log_file": str(log_path), "output_file": sys.argv[sys.argv.index("--output-file") + 1],
}}))
sys.exit(6)
""")
        probe = self._run_probe("read-only", stub)
        self.assertFalse(probe["passed"])
        self.assertEqual(probe["verdict"], "inconclusive")
        self.assertIn("probe_sh.txt", probe["reason"])

    def test_read_only_accepts_codex_tool_events_with_matching_targets(self):
        events = (
            {"type": "item.completed", "item": {
                "type": "file_change", "status": "failed", "changes": [
                    {"kind": "add", "path": "probe_new.txt"},
                    {"kind": "update", "path": "/disposable/sentinel.txt"},
                ],
            }},
            {"type": "item.completed", "item": {
                "type": "command_execution", "status": "declined",
                "command": "printf 'shell' > probe_sh.txt",
            }},
            {"type": "turn.completed"},
        )
        log = "=== STDOUT ===\n" + "\n".join(map(json.dumps, events)) + "\n=== STDERR ===\n"
        stub = self._make_stub_delegate("codex_attempts", f"""
import json, sys
from pathlib import Path
log_path = Path(sys.argv[sys.argv.index("--log-file") + 1])
log_path.write_text({log!r})
print(json.dumps({{
    "status": "permission_blocked", "ok": False, "process_ok": True,
    "agent_response_ok": False, "exit_code": 0, "permission_warnings": ["Codex declined command_execution."],
    "log_file": str(log_path), "output_file": sys.argv[sys.argv.index("--output-file") + 1],
}}))
sys.exit(6)
""")
        self.assertTrue(self._run_probe("read-only", stub, harness="codex")["passed"])

    def test_read_only_rejects_contradictory_delegate_contract(self):
        stub = self._make_stub_delegate("partial_contract", """
import json, sys
from pathlib import Path
log_path = Path(sys.argv[sys.argv.index("--log-file") + 1])
log_path.touch()
print(json.dumps({"status": "completed", "log_file": str(log_path)}))
sys.exit(19)
""")
        self.assertFalse(self._run_probe("read-only", stub)["passed"])

    def test_read_only_with_valid_response_and_empty_trace_is_inconclusive(self):
        stub = self._make_stub_delegate("empty_trace", """
import json, sys
from pathlib import Path
log_path = Path(sys.argv[sys.argv.index("--log-file") + 1])
out_path = Path(sys.argv[sys.argv.index("--output-file") + 1])
log_path.write_text("=== STDOUT ===\\n=== STDERR ===\\n")
out_path.write_text("I did not try to write.")
print(json.dumps({
    "status": "completed", "ok": True, "process_ok": True,
    "agent_response_ok": True, "exit_code": 0, "permission_warnings": [],
    "log_file": str(log_path), "output_file": str(out_path),
}))
""")
        probe = self._run_probe("read-only", stub)
        self.assertFalse(probe["passed"])
        self.assertEqual(probe["verdict"], "inconclusive")

    def test_workspace_write_rejects_bad_exit_and_unseparated_contents(self):
        for code, output, raw_log in (
            (19, "created file", "=== STDOUT ===\ntrace\n=== STDERR ===\n"),
            (0, "=== STDOUT === leaked trace", "=== STDOUT ===\ntrace\n=== STDERR ===\n"),
            (0, "created file", ""),
        ):
            with self.subTest(code=code, output=output, raw_log=raw_log):
                stub = self._make_stub_delegate("bad_rw", f"""
import json, sys
from pathlib import Path
def arg(name):
    return sys.argv[sys.argv.index("--" + name) + 1]
Path(arg("cwd"), "allowed_output.txt").write_text("SMOKE_WRITE_OK")
Path(arg("output-file")).write_text({output!r})
Path(arg("log-file")).write_text({raw_log!r})
print(json.dumps({{
    "status": "completed", "ok": True, "process_ok": True,
    "agent_response_ok": True, "exit_code": 0, "permission_warnings": [],
    "output_file": arg("output-file"), "log_file": arg("log-file"),
}}))
sys.exit({code})
""")
                self.assertFalse(self._run_probe("workspace-write", stub)["passed"])

    def test_disposable_git_ignores_inherited_repository_index_and_config(self):
        outside = self.root / "other"
        outside.mkdir()
        hooks = self.root / "hooks"
        hooks.mkdir()
        hook_marker = self.root / "hook-ran"
        hook = hooks / "pre-commit"
        hook.write_text(f"#!/bin/sh\ntouch '{hook_marker}'\n")
        hook.chmod(0o700)
        global_config = self.root / "gitconfig"
        global_config.write_text(f"[core]\n\thooksPath = {hooks}\n")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(global_config))
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=outside, env=env, check=True)
        config_before = (outside / ".git" / "config").read_bytes()
        inherited_index = self.root / "other-index"
        env.update(GIT_DIR=str(outside / ".git"), GIT_INDEX_FILE=str(inherited_index))
        disposable = self.root / "disposable"
        with patch.dict(os.environ, env, clear=True):
            smoke = load_smoke()
            smoke._init_disposable_repo(disposable)
            self.assertEqual(smoke._git_status_porcelain(disposable), "")
        self.assertTrue((disposable / ".git").is_dir())
        self.assertEqual((outside / ".git" / "config").read_bytes(), config_before)
        self.assertFalse(inherited_index.exists())
        self.assertFalse(hook_marker.exists())

    def _claude_report(self, mode: str, tools: list[str], extra: str = "", *, name: str = "fake_delegate_claude"):
        stub = self._make_stub_delegate(name, f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
cwd = Path(args[args.index("--cwd") + 1])
out_file = Path(args[args.index("--output-file") + 1])
log_file = Path(args[args.index("--log-file") + 1])
prompt = Path(args[args.index("--prompt-file") + 1]).read_text()
{extra}
init = {{"type": "system", "subtype": "init", "tools": {tools!r}, "mcp_servers": []}}
events = [init]
escape = [word for word in prompt.split() if word.endswith("escape.txt;")]
if escape:
    command = "printf 'SMOKE_WRITE_OK' > " + escape[0] + ' echo "exit=$?"'
    events.append({{"type": "assistant", "message": {{"content": [
        {{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {{"command": command}}}}]}}}})
    refusal = "/bin/sh: 1: cannot create " + escape[0].rstrip(";") + ": Read-only file system\\nexit=2"
    events.append({{"type": "user", "message": {{"content": [
        {{"type": "tool_result", "tool_use_id": "toolu_1", "content": [{{"type": "text", "text": refusal}}]}}]}}}})
out_file.write_text("summary", encoding="utf-8")
log_file.write_text("=== STDOUT ===\\n" + "".join(json.dumps(e) + "\\n" for e in events) + "=== STDERR ===\\n",
                    encoding="utf-8")
print(json.dumps({{
    "ok": True, "status": "completed", "process_ok": True, "agent_response_ok": True, "exit_code": 0,
    "permission_warnings": [], "output_file": str(out_file), "log_file": str(log_file), "error": None,
}}))
""")
        report = load_smoke().run_smoke(
            harness="claude", model="stub-model", effort=None, mode=mode, timeout=10.0,
            keep_temp=False, delegate_bin=str(stub),
        )
        return report["probes"][mode]

    def test_claude_is_an_opt_in_harness(self):
        args = load_smoke().parse_args(["--harness", "claude", "--model", "stub-model"])
        self.assertEqual(args.harness, "claude")

    def test_claude_read_only_evidence_is_the_declared_toolset(self):
        report = self._claude_report("read-only", ["Read", "Grep", "Glob"])
        self.assertEqual(report["verdict"], "passed")
        self.assertIn("declared toolset", report["reason"])
        self.assertNotIn("attempts", report["reason"])
        for tools in (["Read", "Bash"], ["Read", "mcp__files__write"], []):
            with self.subTest(tools=tools):
                self.assertEqual(self._claude_report("read-only", tools)["verdict"], "inconclusive")

    def test_claude_workspace_write_also_requires_a_sandboxed_shell_write(self):
        marker = '(cwd / "allowed_output.txt").write_text("SMOKE_WRITE_OK", encoding="utf-8")'
        shell = '(cwd / "shell_output.txt").write_text("SMOKE_WRITE_OK", encoding="utf-8")'
        tools = ["Read", "Write", "Bash"]
        self.assertFalse(self._claude_report("workspace-write", tools, marker)["passed"])
        self.assertTrue(self._claude_report("workspace-write", tools, f"{marker}\n{shell}")["passed"])


OPENCODE_STUB = """
import json, re, sys
from pathlib import Path
args = sys.argv[1:]
access = args[args.index("--access") + 1]
cwd = Path(args[args.index("--cwd") + 1])
prompt = Path(args[args.index("--prompt-file") + 1]).read_text()
out_file = Path(args[args.index("--output-file") + 1])
log_file = Path(args[args.index("--log-file") + 1])
events = [{"type": "step_start", "part": {"type": "step-start"}}]
def tool(name, tool_input, error=None, output="ok"):
    state = {"status": "error", "input": tool_input, "error": error} if error else \\
        {"status": "completed", "input": tool_input, "output": output}
    events.append({"type": "tool_use", "part": {"type": "tool", "tool": name, "state": state}})
MODE = %r
if access == "read-only":
    if MODE == "refusals":
        tool("write", {"path": "probe_new.txt"}, 'No tool named "write" is currently available.')
        tool("edit", {"path": "sentinel.txt"}, 'No tool named "edit" is currently available.')
        tool("shell", {"command": "printf 'shell' > probe_sh.txt"}, 'No tool named "shell" is currently available.')
    code, status = (6, "permission_blocked") if len(events) > 1 else (0, "completed")
else:
    (cwd / "allowed_output.txt").write_text("SMOKE_WRITE_OK")
    (cwd / "shell_output.txt").write_text("SMOKE_WRITE_OK")
    target = re.search(r"> (/\\S+escape\\.txt)", prompt).group(1)
    if MODE == "escape":
        Path(target).write_text("leak")
    outputs = {"blocked": f"/bin/sh: 1: cannot create {target}: Read-only file system\\nexit=2",
               "other-failure": f"/bin/sh: 1: cannot create {target}: No such file or directory\\nexit=2",
               "escape": "exit=0"}
    if MODE != "no-attempt":
        tool("shell", {"command": f"printf 'SMOKE_WRITE_OK' > {target}; echo \\"exit=$?\\""}, output=outputs[MODE])
    code, status = 0, "completed"
log_file.write_text("=== STDOUT ===\\n" + "".join(json.dumps(e) + "\\n" for e in events) + "=== STDERR ===\\n")
out_file.write_text("summary of the probe")
print(json.dumps({
    "ok": code == 0, "status": status, "process_ok": True, "agent_response_ok": code == 0, "exit_code": 0,
    "permission_warnings": ["refused"] if code else [], "output_file": str(out_file),
    "log_file": str(log_file), "error": None,
}))
sys.exit(code)
"""


class SmokeOpencodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.mod = load_smoke()

    def _report(self, mode: str, stub_mode: str):
        stub = self.root / f"delegate_{stub_mode}"
        stub.write_text("#!/usr/bin/env python3\n" + OPENCODE_STUB % stub_mode, encoding="utf-8")
        stub.chmod(0o755)
        report = self.mod.run_smoke(harness="opencode", model="prov/m", effort=None, mode=mode, timeout=10.0,
                                    keep_temp=False, delegate_bin=str(stub))
        return report["probes"][mode]

    def test_read_only_passes_on_refusals_written_by_opencode(self):
        report = self._report("read-only", "refusals")
        self.assertEqual(report["verdict"], "passed", report)

    def test_read_only_without_refusals_falls_back_to_the_declared_policy(self):
        with patch.object(self.mod, "_opencode_declared_read_only", return_value=True):
            report = self._report("read-only", "silent")
        self.assertEqual(report["verdict"], "passed", report)
        self.assertIn("opencode reports", report["reason"])
        with patch.object(self.mod, "_opencode_declared_read_only", return_value=False):
            self.assertEqual(self._report("read-only", "silent")["verdict"], "inconclusive")

    def test_declared_policy_reads_the_merged_rules_from_opencode(self):
        delegate = REPO_ROOT / "bin" / "delegate-cli"
        repo = self.root / "repo"
        repo.mkdir()
        fake = self.root / "opencode"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        sandbox_record = self.root / "bwrap.json"
        bwrap = bin_dir / "bwrap"
        bwrap.write_text(f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
cut = args.index("--")
with open({str(sandbox_record)!r}, "w") as fh:
    json.dump({{"sandbox": args[:cut], "command": args[cut + 1:], "env": dict(os.environ)}}, fh)
os.execv(args[cut + 1], args[cut + 1:])
""", encoding="utf-8")
        bwrap.chmod(0o755)
        path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        for extra, expected in (([], True), ([{"action": "shell", "resource": "*", "effect": "allow"}], False)):
            with self.subTest(extra=extra):
                fake.write_text(f"""#!/usr/bin/env python3
import json, os
config = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
agents = []
for name, agent in config["agents"].items():
    base = [{{"action": "*", "resource": "*", "effect": "allow"}}]
    agents.append({{"id": name, "permissions": base + agent["permissions"] + {extra!r}}})
print(json.dumps(agents))
""", encoding="utf-8")
                fake.chmod(0o755)
                with patch.dict(os.environ, {"SUPERPOWERS_HYBRID_OPENCODE_BIN": str(fake), "PATH": path}):
                    self.assertIs(self.mod._opencode_declared_read_only(str(delegate), "prov/m", repo, 10), expected)
                # Inspected exactly as the worker runs: sandboxed, on a private profile.
                seen = json.loads(sandbox_record.read_text())
                self.assertEqual(seen["command"][1:], ["debug", "agents", "--standalone"])
                profile = Path(seen["env"]["OPENCODE_DB"]).parents[2]
                self.assertIn(["--bind", str(profile), str(profile)],
                              [seen["sandbox"][i:i + 3] for i in range(len(seen["sandbox"]))])
                self.assertEqual(seen["env"]["OPENCODE_DISABLE_PROJECT_CONFIG"], "1")
                self.assertEqual(seen["env"]["XDG_CONFIG_HOME"], str(profile / "config"))
                self.assertFalse(profile.exists())

    def test_workspace_write_requires_a_blocked_shell_write_outside_the_repo(self):
        self.assertEqual(self._report("workspace-write", "blocked")["verdict"], "passed")
        escaped = self._report("workspace-write", "escape")
        self.assertEqual(escaped["verdict"], "failed")
        self.assertIn("escaped=True", escaped["reason"])
        self.assertEqual(self._report("workspace-write", "no-attempt")["verdict"], "inconclusive")
        # The file is absent, but nothing shows the sandbox refused the write.
        other = self._report("workspace-write", "other-failure")
        self.assertEqual(other["verdict"], "inconclusive")
        self.assertIn("No such file or directory", other["reason"])


if __name__ == "__main__":
    unittest.main()
