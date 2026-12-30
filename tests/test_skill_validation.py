import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "superpowers-hybrid"
SKILL_MD = SKILL_DIR / "SKILL.md"
OPENAI_YAML = SKILL_DIR / "agents" / "openai.yaml"
CONTRACT_MD = SKILL_DIR / "references" / "cli-contract.md"
ROUTING_MD = SKILL_DIR / "references" / "routing-and-gates.md"
PLUGIN_JSON = REPO_ROOT / "plugin.json"
AGY_INTEGRATION_ENV = "SH_RUN_AGY_INTEGRATION"

FORBIDDEN_PATTERNS = (
    "/home/",
    "/Users/",
    "gpt-5.",
    "gpt-6.",
    "gemini-4-",
    "claude-opus",
    "claude-sonnet",
    "7.0.1",
    ".codex/plugins/cache",
)


def agy_integration_enabled() -> bool:
    return os.environ.get(AGY_INTEGRATION_ENV) == "1"


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.DOTALL)
    if not match:
        raise AssertionError("SKILL.md must begin with YAML frontmatter delimited by ---")
    raw_fm, body = match.group(1), match.group(2)
    data: dict[str, str] = {}
    current_key = None
    for line in raw_fm.splitlines():
        if re.match(r"^[A-Za-z0-9_-]+:", line):
            key, val = line.split(":", 1)
            key = key.strip()
            val = val.strip()
            if val in (">-", "|", ">", "|-"):
                data[key] = ""
                current_key = key
            else:
                data[key] = val.strip('"').strip("'")
                current_key = None
        elif current_key and line.startswith(" "):
            sep = " " if data[current_key] else ""
            data[current_key] += sep + line.strip()
    return data, body


class SkillValidationTests(unittest.TestCase):
    def test_plugin_json_is_valid_antigravity_manifest(self):
        self.assertTrue(PLUGIN_JSON.is_file(), "plugin.json must exist at repo root")
        data = json.loads(PLUGIN_JSON.read_text(encoding="utf-8"))
        self.assertEqual(data.get("name"), "superpowers-hybrid")

    def test_real_antigravity_plugin_validation(self):
        if not agy_integration_enabled():
            self.skipTest(
                f"real Antigravity validation requires {AGY_INTEGRATION_ENV}=1"
            )
        agy_bin = shutil.which("agy")
        if not agy_bin:
            self.skipTest("agy executable not found on PATH")
        proc = subprocess.run(
            [agy_bin, "plugin", "validate", str(REPO_ROOT), "--json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"agy plugin validate failed:\n{proc.stdout}\n{proc.stderr}")
        findings = json.loads(proc.stdout)["findings"]
        # The repo root is also the plugin root. agy reads the contributor guide
        # AGENTS.md as a misplaced plugin rule; it is meant for agents working here.
        unexpected = [
            item for item in findings
            if item["severity"] != "note"
            and not (item["file"] == "AGENTS.md" and item["message"].startswith("never loaded:"))
        ]
        self.assertEqual(unexpected, [], "agy plugin validate reported warnings or errors")

    def test_agy_integration_opt_in_is_exact(self):
        base_env = {
            key: value for key, value in os.environ.items()
            if key != AGY_INTEGRATION_ENV
        }
        for value in (None, "", "0", "00", "true", "TRUE", "yes", "1 ", " 1", "2"):
            with self.subTest(value=value):
                env = dict(base_env)
                if value is not None:
                    env[AGY_INTEGRATION_ENV] = value
                with patch.dict(os.environ, env, clear=True):
                    self.assertFalse(agy_integration_enabled())
        with patch.dict(os.environ, {**base_env, AGY_INTEGRATION_ENV: "1"}, clear=True):
            self.assertTrue(agy_integration_enabled())

    def test_default_integration_opt_out_skips_with_available_fake_agy(self):
        base_env = {
            key: value for key, value in os.environ.items()
            if key != AGY_INTEGRATION_ENV
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "agy_called"
            fake_agy = root / "agy"
            fake_agy.write_text(
                f"#!/bin/sh\nprintf called > {shlex.quote(str(marker))}\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            for value in (None, "", "0", "true"):
                with self.subTest(value=value):
                    env = dict(base_env)
                    env["PATH"] = f"{root}{os.pathsep}{base_env.get('PATH', '')}"
                    if value is not None:
                        env[AGY_INTEGRATION_ENV] = value
                    target = SkillValidationTests("test_real_antigravity_plugin_validation")
                    with patch.dict(os.environ, env, clear=True), patch(
                        "subprocess.run",
                        side_effect=AssertionError("real agy must not run by default"),
                    ) as run:
                        with self.assertRaises(unittest.SkipTest):
                            target.test_real_antigravity_plugin_validation()
                    run.assert_not_called()
                    self.assertFalse(marker.exists())

    def test_enabled_real_validation_uses_bounded_mocked_subprocess(self):
        command = ["/fake/agy", "plugin", "validate", str(REPO_ROOT), "--json"]

        def fake_run(argv, **kwargs):
            self.assertEqual(argv, command)
            self.assertEqual(
                kwargs,
                {
                    "capture_output": True,
                    "text": True,
                    "check": False,
                    "timeout": 30,
                },
            )
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"findings": []}), ""
            )

        target = SkillValidationTests("test_real_antigravity_plugin_validation")
        with patch.dict(
            os.environ, {AGY_INTEGRATION_ENV: "1"}, clear=False
        ), patch("shutil.which", return_value="/fake/agy") as which, patch(
            "subprocess.run", side_effect=fake_run
        ) as run:
            target.test_real_antigravity_plugin_validation()
        which.assert_called_once_with("agy")
        run.assert_called_once()

    def test_skill_frontmatter_size_budget_and_explicit_activation(self):
        self.assertTrue(SKILL_MD.is_file(), "SKILL.md must exist")
        text = SKILL_MD.read_text(encoding="utf-8")
        fm, body = parse_frontmatter(text)
        self.assertEqual(fm.get("name"), "superpowers-hybrid")
        desc = fm.get("description", "")
        self.assertTrue(desc, "SKILL.md frontmatter must include description")
        self.assertIn("explicit", desc.lower())
        # Claude Code equivalent of Codex's allow_implicit_invocation: false.
        self.assertEqual(fm.get("disable-model-invocation"), "true")
        self.assertLess(len(body.encode("utf-8")), 24000)
        self.assertLess(len(body.splitlines()), 500)

        self.assertTrue(OPENAI_YAML.is_file(), "agents/openai.yaml must exist")
        yaml_text = OPENAI_YAML.read_text(encoding="utf-8")
        self.assertIn("allow_implicit_invocation: false", yaml_text)

    def test_no_hardcoded_models_versions_or_absolute_user_paths(self):
        scan_targets: list[Path] = []
        for rel in ("plugin.json", "README.md"):
            p = REPO_ROOT / rel
            if p.is_file():
                scan_targets.append(p)
        for directory in ("bin", "skills", "scripts"):
            d = REPO_ROOT / directory
            if d.is_dir():
                for path in sorted(d.rglob("*")):
                    if path.is_file() and "__pycache__" not in path.parts:
                        scan_targets.append(path)

        self.assertTrue(scan_targets, "Expected at least one file to scan")
        for path in scan_targets:
            content = path.read_text(encoding="utf-8", errors="replace")
            for forbidden in FORBIDDEN_PATTERNS:
                self.assertNotIn(
                    forbidden,
                    content,
                    f"Forbidden hardcoded pattern {forbidden!r} found in {path.relative_to(REPO_ROOT)}",
                )

    def test_references_linked_from_skill_exist_and_cover_required_invariants(self):
        skill_text = SKILL_MD.read_text(encoding="utf-8")
        rel_links = re.findall(r"\[[^\]]+\]\((references/[^)]+)\)", skill_text)
        self.assertTrue(rel_links, "SKILL.md should link to its references/")
        combined = [skill_text]
        for rel in rel_links:
            ref_path = SKILL_DIR / rel
            self.assertTrue(ref_path.is_file(), f"Linked reference missing: {rel}")
            combined.append(ref_path.read_text(encoding="utf-8"))

        corpus = "\n".join(combined).lower()
        for required_term in (
            "per-task",
            "per-group",
            "final-only",
            "gate 1",
            "gate 2",
            "gate 3",
            "progress.md",
            "hybrid-session.md",
            "delegate-cli",
            "process_ok",
            "agent_response_ok",
            "accidental",
        ):
            self.assertIn(required_term, corpus, f"Missing required invariant concept: {required_term}")

    def _section(self, path: Path, heading: str) -> str:
        """Return one Markdown section, whitespace-normalized."""
        text = path.read_text(encoding="utf-8")
        match = re.search(rf"^(#+) {re.escape(heading)}[^\n]*\n(.*)", text, re.DOTALL | re.MULTILINE)
        self.assertIsNotNone(match, f"Missing section {heading!r} in {path.name}")
        level = len(match.group(1))
        body = re.split(rf"^#{{1,{level}}} ", match.group(2), maxsplit=1, flags=re.MULTILINE)[0]
        return " ".join(body.split())

    def test_claude_code_native_dispatch_requires_explicit_model(self):
        section = self._section(SKILL_MD, "4. Hybrid Dispatch Rules")
        self.assertIn("In **Claude Code**", section)
        for term in ("`Agent`", "explicit `model`", "`effort`", "`tools`", "`claude`"):
            self.assertIn(term, section)

    def test_opencode_native_dispatch_uses_the_reader_agent_and_cli_for_writers(self):
        section = self._section(SKILL_MD, "4. Hybrid Dispatch Rules")
        self.assertIn("In **opencode**", section)
        for term in ("`subagent`", "explicit `model`", "`delegate-cli`"):
            self.assertIn(term, section)
        native = self._section(ROUTING_MD, "opencode native subagents")
        for term in ("`hybrid-reader`", "`opencode debug agents`", "`bwrap`", "no OS sandbox",
                     "`subagent` deny", "`explore`"):
            self.assertIn(term, native)
        discovery = self._section(ROUTING_MD, "1. Dynamic Model Discovery")
        self.assertIn("`opencode models`", discovery)

    def test_contract_documents_claude_target_and_sandbox_requirement(self):
        contract = " ".join((SKILL_DIR / "references" / "cli-contract.md").read_text(encoding="utf-8").split())
        self.assertIn("--harness <codex|agy|claude|opencode>", contract)
        self.assertIn("`socat`", contract)
        self.assertNotIn("no `claude` target", " ".join(SKILL_MD.read_text(encoding="utf-8").split()))

    def test_quota_status_is_documented_and_still_stops_at_gate_three(self):
        contract = (SKILL_DIR / "references" / "cli-contract.md").read_text(encoding="utf-8")
        row = next(line for line in contract.splitlines() if line.startswith("| `quota_exhausted`"))
        self.assertIn("`8`", row)
        self.assertIn("Gate 3", row)
        for field in ("quota_kind", "quota_scope", "reset_at", "retry_after", "retry_after_estimated"):
            self.assertIn(f'"{field}"', contract)
        self.assertIn("`quota_exhausted`", self._section(ROUTING_MD, "Gate 3"))

    def test_claude_model_discovery_uses_aliases_and_marks_full_ids_unverified(self):
        section = self._section(ROUTING_MD, "1. Dynamic Model Discovery")
        claude = section.split("**Claude models:**", 1)[1].split("- **", 1)[0]
        self.assertIn("alias", claude)
        self.assertIn("no listing command", claude)
        self.assertIn("`unverified`", claude)

    def test_background_dispatch_is_recorded_before_launch_and_checked_on_resume(self):
        background = self._section(ROUTING_MD, "Background dispatch record")
        self.assertIn("hybrid-session.md", background)
        self.assertIn("before launching", background.lower())
        self.assertIn("`running`", background)
        resume = self._section(ROUTING_MD, "5. Resumption Protocol")
        self.assertIn("`Background Dispatch` still marked `running`", resume)
        self.assertIn("Never dispatch the same scope again", resume)

    def test_quota_fallback_is_the_only_exception_to_the_fallback_ban(self):
        overrides = self._section(SKILL_MD, "2. Nominal Overrides")
        self.assertIn("Never run automatic retries, fallback routing", overrides)
        self.assertIn("only exception", overrides)
        for term in ("`quota_exhausted`", "`delegate-chain`", "`on_quota`", "approved"):
            self.assertIn(term, overrides)
        gate = self._section(ROUTING_MD, "Gate 3")
        self.assertIn("`delegate-chain`", gate)
        self.assertIn("never retry, fallback, or escalate", gate)
        for stop in ("partial_edits", "tree_not_at_base", "unverifiable_tree"):
            self.assertIn(f"`{stop}`", gate)

    def test_chains_are_approved_at_gate_one_and_default_to_ask(self):
        section = self._section(ROUTING_MD, "Quota fallback chains")
        for term in ("`fallback_chains`", "`ask`", "`auto`", "default", "`next_candidate`", "`--base`", "native"):
            self.assertIn(term, section)
        gate = self._section(ROUTING_MD, "Gate 1")
        self.assertIn("`on_quota`", gate)
        self.assertIn("fallback chain", gate)

    def test_workers_are_forbidden_to_call_every_launcher(self):
        text = " ".join(SKILL_MD.read_text(encoding="utf-8").split())
        self.assertEqual(text.count("`delegate-cli`, `delegate-chain`, `codex`, `agy`, `claude`, or `opencode`"), 2)

    def _chain_module(self):
        loader = importlib.machinery.SourceFileLoader("chain_docs", str(REPO_ROOT / "bin" / "delegate-chain"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("chain_docs", loader))
        loader.exec_module(module)
        return module

    def test_contract_documents_every_chain_option_field_and_stop(self):
        section = self._section(CONTRACT_MD, "`delegate-chain`")
        source = (REPO_ROOT / "bin" / "delegate-chain").read_text(encoding="utf-8")
        options = set(re.findall(r'add_argument\(\s*"(--[a-z-]+)"', source))
        shared = {"--access", "--cwd", "--prompt-file", "--output-file", "--add-dir", "--allow-nested"}
        self.assertGreater(len(options), 10)
        for term in options - shared:
            self.assertIn(term, section)
        for term in ("attempts", "chain_stop", "next_candidate", "changed_paths", "chain_warnings", "on_quota",
                     "ask", "chain_exhausted", "partial_edits", "tree_not_at_base", "unverifiable_tree",
                     "skipped_cooldown", "skipped_exhausted"):
            self.assertIn(f"`{term}`", section)

    def test_readme_chain_example_is_valid_and_uses_placeholder_models(self):
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        example = next(b for b in re.findall(r"```json\n(.*?)```", readme, re.DOTALL) if "fallback_chains" in b)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(example, encoding="utf-8")
            config = self._chain_module()._read_config(path)
        self.assertEqual(set(config["fallback_chains"]), {"brainstorm", "plan", "implement", "review"})
        self.assertEqual(config["on_quota"], "ask")
        for chain in config["fallback_chains"].values():
            self.assertGreater(len(chain), 1)
            for candidate in chain:
                self.assertRegex(candidate["model"], r"^<[a-z-]+>$")

    def test_steps_before_the_plan_have_an_ignored_artifact_directory(self):
        section = self._section(ROUTING_MD, "Steps before the plan exists")
        for term in ("`.superpowers/hybrid/<date>-<topic>/`", "`.superpowers/hybrid/.gitignore`", "`*`",
                     "`git status --short`", "Leave the files there"):
            self.assertIn(term, section)
        self.assertIn(".superpowers/hybrid/", self._section(ROUTING_MD, "5. Resumption Protocol"))
        self.assertIn("Steps before the plan exists", " ".join(CONTRACT_MD.read_text(encoding="utf-8").split()))

    def test_dispatch_record_requires_the_routing_line_and_a_closed_status(self):
        section = self._section(ROUTING_MD, "Background dispatch record")
        self.assertIn("- routing: <scope> -> <harness> / <model> / <effort> / <access> via <transport>", section)
        record, show, launch = (section.index(term) for term in (
            "Add the entry", "Print its `routing` line", "Launch the command"))
        self.assertLess(record, show)
        self.assertLess(show, launch)
        self.assertIn("including a review", section)
        self.assertIn("`finished`", section)


if __name__ == "__main__":
    unittest.main()
