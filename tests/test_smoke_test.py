import importlib.util
import json
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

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
log_file.write_text("raw stderr: blocked by deny rule", encoding="utf-8")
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
log_file.write_text("=== STDOUT ===\\nraw trace\\n", encoding="utf-8")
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


if __name__ == "__main__":
    unittest.main()
