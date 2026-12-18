import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CHAIN_PATH = REPO_ROOT / "bin" / "delegate-chain"

# One stub plays every harness. It pops the next planned behavior for its name.
STUB = """#!{python}
import json, sys, subprocess
from pathlib import Path
name, root, args = Path(sys.argv[0]).name, Path({root!r}), sys.argv[1:]
if name == "claude" and args[:2] == ["auth", "status"]:
    print((root / "claude-auth.json").read_text()); sys.exit(0)
if name == "agy" and args[:1] == ["usage"]:
    usage = root / "agy-usage.json"
    if not usage.exists():
        sys.exit(1)
    print(usage.read_text()); sys.exit(0)
model = args[args.index("-m" if name == "codex" else "--model") + 1]
with (root / "calls.jsonl").open("a") as fh:
    fh.write(json.dumps([name, model]) + "\\n")
if name != "agy":
    sys.stdin.read()
plan_file = root / (name + ".plan")
plan = json.loads(plan_file.read_text())
step = plan.pop(0)
plan_file.write_text(json.dumps(plan))
for path, text in step.get("write", {{}}).items():
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
for command in step.get("git", []):
    subprocess.run(["git", *command], check=True, capture_output=True)
if name == "codex" and step.get("response"):
    Path(args[args.index("-o") + 1]).write_text(step["response"])
sys.stdout.write(step["out"])
sys.exit(step.get("exit", 0))
"""


def load_chain():
    loader = importlib.machinery.SourceFileLoader("delegate_chain", str(CHAIN_PATH))
    spec = importlib.util.spec_from_loader("delegate_chain", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def codex_ok(text="codex answer"):
    return {"out": json.dumps({"type": "turn.completed"}) + "\n", "response": text}


def codex_failed(message):
    return {"out": json.dumps({"type": "turn.failed", "error": {"message": message}}) + "\n", "exit": 1}


CODEX_LIMIT = codex_failed("Quota exceeded. Check your plan and billing details.")
CODEX_RATE = codex_failed("Selected model is at capacity. Please try a different model.")


def claude_ok(text="claude answer"):
    return {"out": json.dumps({"type": "result", "subtype": "success", "is_error": False,
                               "result": text, "permission_denials": []}) + "\n"}


def claude_limit(window="five_hour", seconds=7200):
    reset = int(datetime.now(timezone.utc).timestamp()) + seconds
    events = [
        {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "resetsAt": reset, "rateLimitType": window}},
        {"type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
         "api_error_status": 429, "result": "You've hit your limit", "permission_denials": []},
    ]
    return {"out": "".join(json.dumps(event) + "\n" for event in events), "exit": 1}


def agy_ok(text="agy answer"):
    return {"out": json.dumps({"status": "SUCCESS", "response": text})}


AGY_LIMIT = {"out": json.dumps({"status": "ERROR", "response": "", "error": "QUOTA_EXHAUSTED"}), "exit": 1}


def agy_usage(first=1.0, second=1.0, reset="2999-01-01T00:00:00Z"):
    def group(name, models, fraction):
        return {"name": name, "description": f"Models within this group: {models}", "buckets": [
            {"id": "w", "window": "weekly", "remaining_fraction": fraction, "reset_time": reset},
            {"id": "h", "window": "5h", "remaining_fraction": 1},
        ]}
    groups = [group("First Models", "Alpha 4 Neon, Alpha 4 Carbon", first), group("Second models", "Beta Opus 5.5", second)]
    return {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": groups}}}


class ChainTestCase(unittest.TestCase):
    def setUp(self):
        self.mod = load_chain()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.repo = self.root / "repo"
        self.bin = self.root / "bin"
        for directory in (self.home / ".codex", self.repo, self.bin):
            directory.mkdir(parents=True)
        self.git("init", "-q", "-b", "main", "--template=")
        (self.repo / "tracked.txt").write_text("base\n")
        (self.repo / ".gitignore").write_text("ignored/\n.env\n")
        self.git("add", ".")
        self.git("-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "--no-gpg-sign", "-qm", "base")
        self.prompt = self.root / "prompt.md"
        self.prompt.write_text("Do the work.")
        self.output = self.root / "out.md"
        self.log = self.root / "logs" / "step.log"
        self.env = {"PATH": f"{self.bin}:{os.environ.get('PATH', '')}", "HOME": str(self.home)}
        for name in ("codex", "claude", "agy", "opencode"):
            self._executable(self.bin / name, STUB.format(python=sys.executable, root=str(self.root)))
        self._executable(self.bin / "socat", "#!/bin/sh\nexit 0\n")
        # Run the command after "--" without a sandbox.
        self._executable(self.bin / "bwrap", '#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
        self.login("one")
        self.sleeps: list[float] = []

    def _executable(self, path: Path, body: str) -> None:
        path.write_text(body)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def git(self, *args: str) -> str:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        return subprocess.run(["git", *args], cwd=self.repo, env=env, check=True, capture_output=True, text=True).stdout

    def login(self, account: str) -> None:
        (self.root / "claude-auth.json").write_text(json.dumps(
            {"loggedIn": True, "email": f"{account}@example.invalid", "orgId": f"org-{account}"}))
        (self.home / ".codex" / "auth.json").write_text(json.dumps(
            {"auth_mode": "chatgpt", "tokens": {"access_token": "SECRET-TOKEN", "account_id": f"acct-{account}"}}))

    def plan(self, **steps) -> None:
        for name in ("codex", "claude", "agy", "opencode"):
            (self.root / f"{name}.plan").write_text(json.dumps(steps.get(name, [])))
        (self.root / "calls.jsonl").write_text("")

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]

    def run_chain(self, *candidates, access="read-only", on_quota="auto", extra=()):
        argv = ["--access", access, "--cwd", str(self.repo), "--prompt-file", str(self.prompt),
                "--output-file", str(self.output), "--log-file", str(self.log), "--timeout", "20"]
        if on_quota:
            argv += ["--on-quota", on_quota]
        for candidate in candidates:
            argv += ["--candidate", *candidate]
        with contextlib.redirect_stderr(io.StringIO()):
            return self.mod.run_chain([*argv, *extra], env=self.env, sleep=self.sleeps.append)

    @property
    def state_file(self) -> Path:
        return self.home / ".local" / "state" / "superpowers-hybrid" / "cooldowns.json"


CODEX = ("codex", "model-a", "high")
CLAUDE = ("claude", "sonnet", "default")
AGY = ("agy", "alpha-4-neon-high", "default")


class FallbackTests(ChainTestCase):
    def test_success_returns_the_delegate_envelope_with_one_attempt(self):
        self.plan(codex=[codex_ok()])
        code, result = self.run_chain(CODEX, CLAUDE)
        self.assertEqual((code, result["status"], result["ok"]), (0, "completed", True))
        self.assertEqual((result["harness"], result["requested_effort"]), ("codex", "high"))
        self.assertEqual([a["status"] for a in result["attempts"]], ["completed"])
        self.assertIsNone(result["next_candidate"])
        self.assertIsNone(result["chain_stop"])
        self.assertEqual(self.calls(), [["codex", "model-a"]])

    def test_auto_falls_back_on_usage_limit_and_lists_every_attempt(self):
        self.plan(codex=[CODEX_LIMIT], claude=[claude_ok()])
        code, result = self.run_chain(CODEX, CLAUDE)
        self.assertEqual((code, result["harness"], result["status"]), (0, "claude", "completed"))
        self.assertIsNone(result["requested_effort"])
        self.assertEqual([(a["harness"], a["status"]) for a in result["attempts"]],
                         [("codex", "quota_exhausted"), ("claude", "completed")])
        logs = [Path(a["log_file"]) for a in result["attempts"]]
        self.assertEqual(len(set(logs)), 2)
        self.assertTrue(all(log.is_file() for log in logs))
        self.assertIn("Quota exceeded", logs[0].read_text())
        self.assertEqual(self.output.read_text(), "claude answer")

    def test_ask_stops_at_the_first_limit_and_names_the_next_candidate(self):
        for limit in (CODEX_LIMIT, CODEX_RATE):
            with self.subTest(limit=limit["out"]):
                self.state_file.unlink(missing_ok=True)
                self.plan(codex=[limit], claude=[claude_ok()])
                code, result = self.run_chain(CODEX, CLAUDE, on_quota="ask")
                self.assertEqual((code, result["status"], result["chain_stop"]), (8, "quota_exhausted", "ask"))
                self.assertEqual(result["next_candidate"], {"harness": "claude", "model": "sonnet", "effort": None})
                self.assertEqual(self.calls(), [["codex", "model-a"]])
                self.assertEqual(self.sleeps, [])

    def test_any_other_failure_stops_the_chain(self):
        denied = json.loads(claude_ok()["out"]) | {"permission_denials": [{"tool_name": "Write", "tool_input": {}}]}
        cases = {
            "failed": ("codex", codex_failed("model rejected"), 1),
            "invalid_output": ("codex", {"out": "not json\n"}, 7),
            "permission_blocked": ("claude", {"out": json.dumps(denied)}, 6),
        }
        for status, (harness, step, exit_code) in cases.items():
            with self.subTest(status=status):
                self.plan(**{harness: [step]}, agy=[agy_ok()])
                code, result = self.run_chain((harness, "m", "default"), AGY)
                self.assertEqual((code, result["status"]), (exit_code, status))
                self.assertEqual(len(result["attempts"]), 1)
                self.assertIsNone(result["next_candidate"])
                self.assertEqual(len(self.calls()), 1)

    def test_missing_binary_stops_instead_of_falling_back(self):
        self.plan(claude=[claude_ok()])
        self.env["SUPERPOWERS_HYBRID_CODEX_BIN"] = str(self.root / "absent")
        code, result = self.run_chain(CODEX, CLAUDE)
        self.assertEqual((code, result["status"]), (4, "missing_binary"))
        self.assertEqual(self.calls(), [])

    def test_rate_limit_waits_and_retries_the_same_agent_once(self):
        self.plan(codex=[CODEX_RATE, codex_ok()], claude=[claude_ok()])
        code, result = self.run_chain(CODEX, CLAUDE, extra=("--rate-limit-wait", "7"))
        self.assertEqual((code, result["harness"]), (0, "codex"))
        self.assertEqual(self.sleeps, [7])
        self.assertEqual([a["status"] for a in result["attempts"]], ["quota_exhausted", "completed"])

    def test_second_rate_limit_falls_back_without_a_stored_cooldown(self):
        self.plan(codex=[CODEX_RATE, CODEX_RATE], claude=[claude_ok()])
        code, result = self.run_chain(CODEX, CLAUDE)
        self.assertEqual((code, result["harness"]), (0, "claude"))
        self.assertEqual(self.calls(), [["codex", "model-a"]] * 2 + [["claude", "sonnet"]])
        self.assertEqual(self.sleeps, [60])
        self.assertFalse(self.state_file.exists())

    def test_rate_limit_longer_than_the_maximum_wait_skips_the_retry(self):
        far = datetime.now(timezone.utc) + timedelta(hours=3)
        message = f"exceeded retry limit, last status: 429 Too Many Requests. Try again at {far:%Y-%m-%d %H:%M:%S} UTC."
        self.plan(codex=[codex_failed(message)], claude=[claude_ok()])
        code, result = self.run_chain(CODEX, CLAUDE)
        self.assertEqual((code, result["harness"]), (0, "claude"))
        self.assertEqual(self.sleeps, [])
        self.assertEqual(len(json.loads(self.state_file.read_text())["cooldowns"]), 1)

    def test_exhausted_chain_reports_the_last_limit(self):
        self.plan(codex=[CODEX_LIMIT], claude=[claude_limit()])
        code, result = self.run_chain(CODEX, CLAUDE)
        self.assertEqual((code, result["status"], result["chain_stop"]), (8, "quota_exhausted", "chain_exhausted"))
        self.assertEqual(len(result["attempts"]), 2)
        self.assertIsNone(result["next_candidate"])


def opencode_ok(text="opencode answer"):
    events = [{"type": "text", "part": {"messageID": "m", "text": text}},
              {"type": "step_finish", "part": {"messageID": "m", "reason": "stop"}}]
    return {"out": "".join(json.dumps(event) + "\n" for event in events)}


def opencode_limit(kind="provider.quota"):
    event = {"type": "error", "error": {"type": kind, "message": "limit", "retryAfterMs": 7_200_000}}
    return {"out": json.dumps(event) + "\n", "exit": 1}


class CooldownTests(ChainTestCase):
    def test_exhausted_harness_is_skipped_until_its_reset(self):
        self.plan(codex=[CODEX_LIMIT], claude=[claude_ok(), claude_ok()])
        self.run_chain(CODEX, CLAUDE)
        code, result = self.run_chain(CODEX, CLAUDE)
        self.assertEqual((code, result["harness"]), (0, "claude"))
        skipped = result["attempts"][0]
        self.assertEqual((skipped["harness"], skipped["status"]), ("codex", "skipped_cooldown"))
        self.assertTrue(skipped["reset_at"])
        self.assertEqual(self.calls(), [["codex", "model-a"], ["claude", "sonnet"], ["claude", "sonnet"]])

        real_now = self.mod._utc_now
        self.mod._utc_now = lambda: real_now() + timedelta(hours=2)
        self.plan(codex=[codex_ok()])
        self.assertEqual(self.run_chain(CODEX, CLAUDE)[1]["harness"], "codex")

    def test_ask_does_not_dispatch_past_a_cooldown(self):
        self.plan(codex=[CODEX_LIMIT], claude=[claude_ok()])
        self.run_chain(CODEX, CLAUDE, on_quota="ask")
        code, result = self.run_chain(CODEX, CLAUDE, on_quota="ask")
        self.assertEqual((code, result["status"], result["chain_stop"]), (8, "quota_exhausted", "ask"))
        self.assertEqual(result["next_candidate"]["harness"], "claude")
        self.assertGreater(result["retry_after"], 3000)
        self.assertEqual(self.calls(), [["codex", "model-a"]])

    def test_ignore_cooldown_dispatches_anyway(self):
        self.plan(codex=[CODEX_LIMIT, codex_ok()], claude=[claude_ok()])
        self.run_chain(CODEX, on_quota="ask")
        self.assertEqual(self.run_chain(CODEX, extra=("--ignore-cooldown",))[0], 0)

    def test_account_limit_skips_other_models_of_that_harness_only(self):
        self.plan(codex=[CODEX_LIMIT], claude=[claude_ok()])
        _, result = self.run_chain(CODEX, ("codex", "model-b", "default"), CLAUDE)
        self.assertEqual([a["status"] for a in result["attempts"]],
                         ["quota_exhausted", "skipped_cooldown", "completed"])

    def test_opencode_provider_limit_skips_only_that_provider(self):
        self.plan(opencode=[opencode_limit(), opencode_ok()])
        _, result = self.run_chain(
            ("opencode", "prov-a/m1", "high"), ("opencode", "prov-a/m2", "default"),
            ("opencode", "prov-b/m1", "default"))
        self.assertEqual([a["status"] for a in result["attempts"]],
                         ["quota_exhausted", "skipped_cooldown", "completed"])
        self.assertEqual(result["attempts"][0]["quota_scope"], "provider:prov-a")
        self.assertEqual(self.calls(), [["opencode", "prov-a/m1#high"], ["opencode", "prov-b/m1"]])

    def test_opencode_model_budget_limit_skips_only_that_model(self):
        self.plan(opencode=[opencode_limit("provider.model-budget-limit"), opencode_ok(), opencode_ok()])
        self.run_chain(("opencode", "prov/m1", "default"), ("opencode", "prov/m2", "default"))
        _, result = self.run_chain(("opencode", "prov/m1", "default"), ("opencode", "prov/m1-mini", "default"))
        self.assertEqual([a["status"] for a in result["attempts"]], ["skipped_cooldown", "completed"])

    def test_opencode_model_limit_covers_every_variant_of_that_model(self):
        self.plan(opencode=[opencode_limit("provider.model-budget-limit"), opencode_ok()])
        _, result = self.run_chain(
            ("opencode", "prov/m1", "default"), ("opencode", "prov/m1#high", "default"),
            ("opencode", "prov/m1", "low"), ("opencode", "prov/m2#high", "default"))
        self.assertEqual(result["attempts"][0]["quota_scope"], "model:prov/m1")
        self.assertEqual([a["status"] for a in result["attempts"]],
                         ["quota_exhausted", "skipped_cooldown", "skipped_cooldown", "completed"])
        self.assertEqual(self.calls(), [["opencode", "prov/m1"], ["opencode", "prov/m2#high"]])

    def test_opencode_scopes_compare_ids_literally(self):
        # Normalizing would make each of these pairs collide.
        self.plan(opencode=[opencode_limit("provider.model-budget-limit"), opencode_ok(),
                            opencode_limit(), opencode_ok()])
        _, by_model = self.run_chain(("opencode", "prov/m1.5", "default"), ("opencode", "prov/m1-5", "default"))
        self.assertEqual([a["status"] for a in by_model["attempts"]], ["quota_exhausted", "completed"])
        _, by_provider = self.run_chain(("opencode", "prov.a/m1", "default"), ("opencode", "prov-a/m1", "default"))
        self.assertEqual(by_provider["attempts"][0]["quota_scope"], "provider:prov.a")
        self.assertEqual([a["status"] for a in by_provider["attempts"]], ["quota_exhausted", "completed"])

    def test_family_limit_skips_only_that_family(self):
        self.plan(claude=[claude_limit("seven_day_opus"), claude_ok()])
        _, result = self.run_chain(
            ("claude", "opus", "default"), ("claude", "vendor-opus-9", "default"), CLAUDE)
        self.assertEqual([a["status"] for a in result["attempts"]],
                         ["quota_exhausted", "skipped_cooldown", "completed"])

    def test_cooldown_follows_the_account_without_storing_identity(self):
        self.plan(codex=[CODEX_LIMIT], claude=[claude_limit()])
        self.run_chain(CODEX, CLAUDE)
        text = self.state_file.read_text()
        for secret in ("one@example.invalid", "org-one", "acct-one", "SECRET-TOKEN"):
            self.assertNotIn(secret, text)
        self.assertEqual(stat.S_IMODE(self.state_file.stat().st_mode), 0o600)

        self.login("two")
        self.plan(codex=[codex_ok()])
        self.assertEqual(self.run_chain(CODEX)[0], 0)

    def test_unidentified_account_applies_the_cooldown_to_the_whole_harness(self):
        (self.home / ".codex" / "auth.json").unlink()
        self.plan(codex=[CODEX_LIMIT])
        self.run_chain(CODEX)
        self.login("two")
        self.plan(codex=[codex_ok()])
        self.assertEqual(self.run_chain(CODEX)[1]["attempts"][0]["status"], "skipped_cooldown")

    def test_corrupt_state_is_reported_and_does_not_block_work(self):
        self.state_file.parent.mkdir(parents=True)
        for content in ("{broken", "[]", '{"cooldowns": [1, {"harness": "codex"}]}'):
            with self.subTest(content=content):
                self.state_file.write_text(content)
                self.plan(codex=[codex_ok()])
                code, result = self.run_chain(CODEX)
                self.assertEqual(code, 0)
                self.assertTrue(result["chain_warnings"])

    def test_unwritable_state_keeps_the_fallback_working(self):
        self.state_file.parent.parent.mkdir(parents=True)
        self.state_file.parent.write_text("a file blocks the directory")
        self.plan(codex=[CODEX_LIMIT], claude=[claude_ok()])
        code, result = self.run_chain(CODEX, CLAUDE)
        self.assertEqual((code, result["harness"]), (0, "claude"))
        self.assertTrue(result["chain_warnings"])


class AgyUsageTests(ChainTestCase):
    def _usage(self, payload) -> None:
        (self.root / "agy-usage.json").write_text(payload if isinstance(payload, str) else json.dumps(payload))

    def test_exhausted_group_is_skipped_before_dispatch(self):
        self._usage(agy_usage(first=0))
        self.plan(agy=[agy_ok()], codex=[codex_ok()])
        _, result = self.run_chain(AGY, CODEX)
        first = result["attempts"][0]
        self.assertEqual((first["status"], first["reset_at"]), ("skipped_exhausted", "2999-01-01T00:00:00Z"))
        self.assertEqual(self.calls(), [["codex", "model-a"]])

    def test_other_group_and_unknown_usage_still_dispatch(self):
        for usage, model in (
            (agy_usage(second=0), "alpha-4-neon-high"),
            (agy_usage(first=0), "unlisted-model"),
            ({"command": {"data": {"groups": [{"name": "x", "buckets": [{"id": "w"}]}]}}}, "alpha-4-neon-high"),
            ("not json", "alpha-4-neon-high"),
        ):
            with self.subTest(usage=str(usage)[:40], model=model):
                self._usage(usage)
                self.plan(agy=[agy_ok()])
                self.assertEqual(self.run_chain(("agy", model, "default"))[0], 0)

    def test_real_failure_is_narrowed_to_the_exhausted_group(self):
        self.plan(agy=[AGY_LIMIT | {"write": {str(self.root / "agy-usage.json"): json.dumps(agy_usage(first=0))}}, agy_ok()])
        _, result = self.run_chain(AGY, ("agy", "alpha-4-carbon-low", "default"), ("agy", "beta-opus-5-5-low", "default"))
        self.assertEqual(result["attempts"][0]["quota_scope"], "group:First Models")
        self.assertEqual(result["attempts"][0]["reset_at"], "2999-01-01T00:00:00Z")
        self.assertFalse(result["attempts"][0]["retry_after_estimated"])
        self.assertEqual(result["attempts"][1]["status"], "skipped_cooldown")
        self.assertEqual(result["attempts"][2]["status"], "completed")


class WorkspaceWriteTests(ChainTestCase):
    def _write_run(self, step, *, extra=()):
        self.plan(codex=[CODEX_LIMIT | step], claude=[claude_ok()])
        self.state_file.unlink(missing_ok=True)
        return self.run_chain(CODEX, CLAUDE, access="workspace-write", extra=extra)

    def _restore(self, base):
        self.git("reset", "-q", "--hard", base)
        self.git("clean", "-qfdx")

    def test_untouched_tree_allows_the_fallback(self):
        (self.repo / ".env").write_text("KEY=1")
        code, result = self._write_run({})
        self.assertEqual((code, result["harness"]), (0, "claude"))

    def test_partial_edits_stop_the_chain_and_stay_in_the_tree(self):
        base = self.git("rev-parse", "HEAD").strip()
        commit = [["-c", "user.name=W", "-c", "user.email=w@example.invalid", "commit", "--no-gpg-sign", "-qam", "x"]]
        cases = {
            "tracked": ({"write": {str(self.repo / "tracked.txt"): "edited"}}, "tracked.txt"),
            "untracked": ({"write": {str(self.repo / "né w.txt"): "x"}}, "né w.txt"),
            "ignored new": ({"write": {str(self.repo / "ignored" / "new"): "x"}}, "ignored/new"),
            "ignored edited": ({"write": {str(self.repo / ".env"): "KEY=changed"}}, ".env"),
            "committed": ({"write": {str(self.repo / "tracked.txt"): "edited"}, "git": commit}, "HEAD"),
        }
        for name, (step, changed) in cases.items():
            with self.subTest(case=name):
                (self.repo / ".env").write_text("KEY=1")
                code, result = self._write_run(step)
                self.assertEqual((code, result["status"], result["chain_stop"]), (8, "quota_exhausted", "partial_edits"))
                self.assertIn(changed, result["changed_paths"])
                self.assertEqual(result["next_candidate"]["harness"], "claude")
                self.assertEqual(self.calls(), [["codex", "model-a"]])
                for path, text in step["write"].items():
                    self.assertEqual(Path(path).read_text(), text)
                self._restore(base)

    def test_partial_edits_also_prevent_the_rate_limit_retry(self):
        self.plan(codex=[CODEX_RATE | {"write": {str(self.repo / "tracked.txt"): "edited"}}, codex_ok()])
        _, result = self.run_chain(CODEX, CLAUDE, access="workspace-write")
        self.assertEqual(result["chain_stop"], "partial_edits")
        self.assertEqual((len(self.calls()), self.sleeps), (1, []))

    def test_tree_that_differs_from_base_at_start_prevents_fallback(self):
        (self.repo / "earlier.txt").write_text("uncommitted work")
        _, result = self._write_run({})
        self.assertEqual(result["chain_stop"], "tree_not_at_base")
        self.assertEqual(result["changed_paths"], ["earlier.txt"])

    def test_head_that_differs_from_the_recorded_base_prevents_fallback(self):
        _, result = self._write_run({}, extra=("--base", "0" * 40))
        self.assertEqual(result["chain_stop"], "tree_not_at_base")

    def test_unverifiable_workspaces_prevent_fallback(self):
        outside = self.root / "extra"
        outside.mkdir()
        self.assertEqual(self._write_run({}, extra=("--add-dir", str(outside)))[1]["chain_stop"], "unverifiable_tree")
        self.repo = self.root / "plain"
        self.repo.mkdir()
        self.env["GIT_CEILING_DIRECTORIES"] = str(self.root)
        self.assertEqual(self._write_run({})[1]["chain_stop"], "unverifiable_tree")

    def test_own_artifacts_inside_the_worktree_are_not_edits(self):
        self.output = self.repo / "ignored" / "outputs" / "step.md"
        self.log = self.repo / "ignored" / "logs" / "step.log"
        code, result = self._write_run({})
        self.assertEqual((code, result["harness"]), (0, "claude"), result)

    def test_read_only_falls_back_without_git(self):
        self.repo = self.root / "plain"
        self.repo.mkdir()
        self.plan(codex=[CODEX_LIMIT], claude=[claude_ok()])
        self.assertEqual(self.run_chain(CODEX, CLAUDE)[0], 0)


class ConfigurationTests(ChainTestCase):
    def _config(self, scope: str, data) -> None:
        path = (self.repo / ".superpowers-hybrid.json" if scope == "project"
                else self.home / ".config" / "superpowers-hybrid" / "config.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))

    def _resolve(self, *candidates, on_quota=None, extra=()):
        code, result = self.run_chain(*candidates, on_quota=on_quota, extra=("--dry-run", "--step", "review", *extra))
        self.assertEqual(code, 0, result)
        self.assertEqual(self.calls(), [])
        return result

    def test_session_overrides_project_overrides_global(self):
        self.plan()
        chain = lambda model: [{"harness": "codex", "model": model, "effort": "low"}]
        self._config("global", {"on_quota": "auto", "rate_limit_wait_seconds": 5, "quota_cooldown_seconds": 50,
                                "fallback_chains": {"review": chain("global"), "plan": chain("other")}})
        result = self._resolve()
        self.assertEqual((result["on_quota"], result["chain"][0]["model"]), ("auto", "global"))
        self.assertEqual((result["rate_limit_wait_seconds"], result["quota_cooldown_seconds"]), (5, 50))

        self._config("project", {"on_quota": "ask", "rate_limit_wait_seconds": 6,
                                 "fallback_chains": {"review": chain("project")}})
        result = self._resolve()
        self.assertEqual((result["on_quota"], result["chain"][0]["model"]), ("ask", "project"))
        self.assertEqual((result["rate_limit_wait_seconds"], result["quota_cooldown_seconds"]), (6, 50))

        result = self._resolve(CLAUDE, on_quota="auto", extra=("--rate-limit-wait", "7"))
        self.assertEqual((result["on_quota"], result["chain"][0]["harness"]), ("auto", "claude"))
        self.assertEqual(result["rate_limit_wait_seconds"], 7)

    def test_quota_default_is_ask(self):
        self.plan()
        self.assertEqual(self._resolve(CODEX)["on_quota"], "ask")

    def test_invalid_configuration_is_rejected_before_dispatch(self):
        valid = {"harness": "codex", "model": "m"}
        cases = [
            "{broken", [], {"on_quota": "always"}, {"fallback_chains": []}, {"fallback_chains": {"review": []}},
            {"fallback_chains": {"review": [{"harness": "other", "model": "m"}]}},
            {"fallback_chains": {"review": [{"harness": "codex"}]}},
            {"fallback_chains": {"review": [valid | {"effort": "huge"}]}},
            {"fallback_chains": {"review": [valid]}, "rate_limit_wait_seconds": -1},
            {"fallback_chains": {"review": [valid]}, "quota_cooldown_seconds": True},
        ]
        for data in cases:
            with self.subTest(data=data):
                self._config("project", data)
                self.plan(codex=[codex_ok()])
                code, result = self.run_chain(on_quota=None, extra=("--step", "review"))
                self.assertEqual((code, result["status"]), (2, "invalid_args"))
                self.assertEqual(self.calls(), [])

    def test_missing_chain_and_invalid_arguments_return_json(self):
        self.plan()
        for candidates, extra in (((), ()), ((), ("--step", "absent")), ((("other", "m", "low"),), ()),
                                  ((("codex", "m", "huge"),), ()), ((CODEX,), ("--unknown",)),
                                  ((CODEX,), ("--timeout", "nan")), ((CODEX,), ("--add-dir", "/tmp"))):
            with self.subTest(candidates=candidates, extra=extra):
                code, result = self.run_chain(*candidates, extra=extra)
                self.assertEqual((code, result["status"]), (2, "invalid_args"))
                self.assertEqual(result["attempts"], [])

    def test_recursion_guard_blocks_the_chain(self):
        self.plan(codex=[codex_ok()])
        self.env["SUPERPOWERS_HYBRID_DEPTH"] = "1"
        code, result = self.run_chain(CODEX)
        self.assertEqual((code, result["status"]), (3, "blocked_recursion"))
        self.assertEqual(self.calls(), [])

    def test_entrypoint_prints_one_json_envelope(self):
        self.plan(codex=[codex_ok()])
        link = self.root / "delegate-chain"
        link.symlink_to(CHAIN_PATH)
        proc = subprocess.run(
            [str(link), "--candidate", *CODEX, "--access", "read-only", "--cwd", str(self.repo),
             "--prompt-file", str(self.prompt), "--output-file", str(self.output), "--log-file", str(self.log)],
            env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "completed")


if __name__ == "__main__":
    unittest.main()
