import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "superpowers-hybrid"
SKILL_MD = SKILL_DIR / "SKILL.md"
OPENAI_YAML = SKILL_DIR / "agents" / "openai.yaml"
ROUTING_MD = SKILL_DIR / "references" / "routing-and-gates.md"
PLUGIN_JSON = REPO_ROOT / "plugin.json"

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

        agy_bin = shutil.which("agy")
        if agy_bin:
            proc = subprocess.run(
                [agy_bin, "plugin", "validate", str(REPO_ROOT), "--strict"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"agy plugin validate failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )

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

    def test_contract_documents_claude_target_and_sandbox_requirement(self):
        contract = " ".join((SKILL_DIR / "references" / "cli-contract.md").read_text(encoding="utf-8").split())
        self.assertIn("--harness <codex|agy|claude>", contract)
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


if __name__ == "__main__":
    unittest.main()
