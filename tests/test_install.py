import importlib.util
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_PY = REPO_ROOT / "scripts" / "install.py"


def load_installer():
    spec = importlib.util.spec_from_file_location("install_script", str(INSTALL_PY))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake_home = Path(self.tmp.name) / "home"
        self.fake_home.mkdir()
        self.agy_log = Path(self.tmp.name) / "agy_calls.jsonl"
        self.agy_env = Path(self.tmp.name) / "agy_env.jsonl"
        self.agy_state = Path(self.tmp.name) / "agy-installed"
        self.fake_agy = Path(self.tmp.name) / "fake_agy"
        self.fake_agy.write_text(
            f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with Path({str(self.agy_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
with Path({str(self.agy_env)!r}).open("a", encoding="utf-8") as fh:
    names = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "GEMINI_HOME")
    fh.write(json.dumps({{name: os.environ.get(name) for name in names}}) + "\\n")
state = Path({str(self.agy_state)!r})
if sys.argv[1:3] == ["plugin", "install"]:
    state.write_text(sys.argv[3], encoding="utf-8")
elif sys.argv[1:3] == ["plugin", "uninstall"]:
    state.unlink(missing_ok=True)
print("ok")
""",
            encoding="utf-8",
        )
        self.fake_agy.chmod(self.fake_agy.stat().st_mode | stat.S_IXUSR)

    def tearDown(self):
        self.tmp.cleanup()

    def _read_agy_calls(self) -> list[list[str]]:
        if not self.agy_log.exists():
            return []
        return [json.loads(line) for line in self.agy_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_install_creates_delegate_cli_and_codex_symlinks_and_invokes_agy_plugin_install(self):
        mod = load_installer()
        res1 = mod.install_all(home=self.fake_home, agy_bin=str(self.fake_agy))
        self.assertTrue(res1["ok"])

        cli_link = self.fake_home / ".local" / "bin" / "delegate-cli"
        skill_link = self.fake_home / ".agents" / "skills" / "superpowers-hybrid"
        self.assertTrue(cli_link.is_symlink())
        self.assertEqual(cli_link.resolve(), (REPO_ROOT / "bin" / "delegate-cli").resolve())
        self.assertTrue(skill_link.is_symlink())
        self.assertEqual(skill_link.resolve(), (REPO_ROOT / "skills" / "superpowers-hybrid").resolve())
        self.assertEqual(self._read_agy_calls(), [["plugin", "install", str(REPO_ROOT)]])
        self.assertEqual(self.agy_state.read_text(), str(REPO_ROOT))

        # Idempotent re-install
        res2 = mod.install_all(home=self.fake_home, agy_bin=str(self.fake_agy))
        self.assertTrue(res2["ok"])
        self.assertEqual(cli_link.resolve(), (REPO_ROOT / "bin" / "delegate-cli").resolve())
        self.assertEqual(skill_link.resolve(), (REPO_ROOT / "skills" / "superpowers-hybrid").resolve())
        self.assertEqual(self.agy_state.read_text(), str(REPO_ROOT))

    def test_install_refuses_to_overwrite_unrelated_existing_path_without_force(self):
        mod = load_installer()
        existing = self.fake_home / ".agents" / "skills" / "superpowers-hybrid"
        existing.mkdir(parents=True)
        marker = existing / "keep.txt"
        marker.write_text("do not clobber", encoding="utf-8")

        with self.assertRaises(FileExistsError):
            mod.install_all(home=self.fake_home, skip_agy_plugin=True)
        self.assertTrue(marker.is_file())
        self.assertFalse(existing.is_symlink())
        self.assertFalse((self.fake_home / ".local/bin/delegate-cli").is_symlink())

    def test_claude_skill_symlink_is_installed_reported_and_removed(self):
        mod = load_installer()
        kwargs = {"home": self.fake_home, "agy_bin": str(self.fake_agy)}
        link = self.fake_home / ".claude" / "skills" / "superpowers-hybrid"
        source = (REPO_ROOT / "skills" / "superpowers-hybrid").resolve()

        self.assertEqual(mod.check_status(**kwargs)["claude_skill"]["status"], "not_installed")
        preview = mod.install_all(**kwargs, dry_run=True)
        self.assertEqual(preview["claude_skill"], {"path": str(link), "status": "linked"})
        self.assertFalse(link.is_symlink())

        self.assertEqual(mod.install_all(**kwargs)["claude_skill"]["status"], "linked")
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), source)
        self.assertEqual(mod.install_all(**kwargs)["claude_skill"]["status"], "unchanged")
        self.assertEqual(mod.check_status(**kwargs)["claude_skill"]["status"], "installed")

        self.assertEqual(mod.uninstall_all(**kwargs)["claude_skill"]["status"], "removed")
        self.assertFalse(link.is_symlink())
        self.assertTrue(source.is_dir())
        self.assertEqual(mod.uninstall_all(**kwargs)["claude_skill"]["status"], "absent")

    def test_claude_skill_collision_blocks_every_link_without_force(self):
        mod = load_installer()
        existing = self.fake_home / ".claude" / "skills" / "superpowers-hybrid"
        existing.mkdir(parents=True)
        (existing / "SKILL.md").write_text("user skill", encoding="utf-8")

        with self.assertRaises(FileExistsError):
            mod.install_all(home=self.fake_home, skip_agy_plugin=True)
        self.assertEqual((existing / "SKILL.md").read_text(encoding="utf-8"), "user skill")
        self.assertFalse((self.fake_home / ".local/bin/delegate-cli").is_symlink())
        self.assertFalse((self.fake_home / ".agents/skills/superpowers-hybrid").is_symlink())

    def test_opencode_skill_symlink_is_installed_reported_and_removed(self):
        mod = load_installer()
        kwargs = {"home": self.fake_home, "agy_bin": str(self.fake_agy)}
        link = self.fake_home / ".config" / "opencode" / "skills" / "superpowers-hybrid"
        source = (REPO_ROOT / "skills" / "superpowers-hybrid").resolve()

        self.assertEqual(mod.check_status(**kwargs)["opencode_skill"]["status"], "not_installed")
        preview = mod.install_all(**kwargs, dry_run=True)
        self.assertEqual(preview["opencode_skill"], {"path": str(link), "status": "linked"})
        self.assertFalse(link.is_symlink())

        self.assertEqual(mod.install_all(**kwargs)["opencode_skill"]["status"], "linked")
        self.assertEqual(link.resolve(), source)
        self.assertEqual(mod.install_all(**kwargs)["opencode_skill"]["status"], "unchanged")
        self.assertEqual(mod.check_status(**kwargs)["opencode_skill"]["status"], "installed")

        self.assertEqual(mod.uninstall_all(**kwargs)["opencode_skill"]["status"], "removed")
        self.assertFalse(link.is_symlink())
        self.assertTrue(source.is_dir())

    def test_opencode_reader_agent_is_linked_and_removed(self):
        mod = load_installer()
        kwargs = {"home": self.fake_home, "agy_bin": str(self.fake_agy)}
        link = self.fake_home / ".config" / "opencode" / "agents" / "hybrid-reader.md"
        source = (REPO_ROOT / "opencode" / "agents" / "hybrid-reader.md").resolve()
        self.assertEqual(mod.install_all(**kwargs)["opencode_reader_agent"], {"path": str(link), "status": "linked"})
        self.assertEqual(link.resolve(), source)
        self.assertEqual(mod.check_status(**kwargs)["opencode_reader_agent"]["status"], "installed")
        self.assertEqual(mod.uninstall_all(**kwargs)["opencode_reader_agent"]["status"], "removed")
        self.assertFalse(link.is_symlink())
        self.assertTrue(source.is_file())

    def test_opencode_links_and_config_follow_xdg_config_home(self):
        mod = load_installer()
        xdg = Path(self.tmp.name) / "xdg-config"
        skill = xdg / "opencode" / "skills" / "superpowers-hybrid"
        reader = xdg / "opencode" / "agents" / "hybrid-reader.md"
        config = xdg / "superpowers-hybrid" / "config.json"
        # The default run, as from the command line: HOME and XDG_CONFIG_HOME from the environment.
        with patch.dict(os.environ, {"HOME": str(self.fake_home), "XDG_CONFIG_HOME": str(xdg)}):
            self.assertEqual(mod.check_status()["opencode_skill"]["status"], "not_installed")
            res = mod.install_all(skip_agy_plugin=True, init_config=True)
            self.assertEqual(res["opencode_skill"], {"path": str(skill), "status": "linked"})
            self.assertEqual(res["opencode_reader_agent"], {"path": str(reader), "status": "linked"})
            self.assertTrue(skill.is_symlink() and reader.is_symlink() and config.is_file())
            self.assertFalse((self.fake_home / ".config").exists())
            status = mod.check_status()
            self.assertEqual((status["opencode_skill"]["status"], status["opencode_reader_agent"]["status"]),
                             ("installed", "installed"))
            res = mod.uninstall_all(skip_agy_plugin=True)
            self.assertEqual((res["opencode_skill"]["status"], res["opencode_reader_agent"]["status"]),
                             ("removed", "removed"))
            self.assertFalse(skill.is_symlink() or reader.is_symlink())

    def test_relative_or_inherited_xdg_config_home_is_not_used(self):
        mod = load_installer()
        default = self.fake_home / ".config" / "opencode" / "skills" / "superpowers-hybrid"
        relative = mod.install_all(home=self.fake_home, skip_agy_plugin=True, env={"XDG_CONFIG_HOME": "rel/cfg"})
        self.assertEqual(relative["opencode_skill"]["path"], str(default))
        mod.uninstall_all(home=self.fake_home, skip_agy_plugin=True)
        # An explicit --home never writes into the caller's own XDG config directory.
        caller = Path(self.tmp.name) / "caller-config"
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(caller)}):
            res = mod.install_all(home=self.fake_home, skip_agy_plugin=True)
        self.assertEqual(res["opencode_skill"]["path"], str(default))
        self.assertFalse(caller.exists())

    def test_opencode_reader_agent_denies_everything_but_workspace_reads(self):
        text = (REPO_ROOT / "opencode" / "agents" / "hybrid-reader.md").read_text(encoding="utf-8")
        frontmatter = text.split("---", 2)[1]
        rules = re.findall(r'- action: "?([^"\n]+)"?\n\s+resource: "([^"]+)"\n\s+effect: (\w+)', frontmatter)
        self.assertIn("mode: subagent", frontmatter)
        # The last matching rule wins, so the deny-all must come first.
        self.assertEqual(rules[0], ("*", "*", "deny"))
        allowed = {action for action, _, effect in rules if effect == "allow"}
        self.assertEqual(allowed, {"read", "glob", "grep"})
        self.assertIn(("external_directory", "*", "deny"), rules)

    def test_opencode_skill_collision_blocks_every_link_without_force(self):
        mod = load_installer()
        existing = self.fake_home / ".config" / "opencode" / "skills" / "superpowers-hybrid"
        existing.mkdir(parents=True)
        (existing / "SKILL.md").write_text("user skill", encoding="utf-8")

        with self.assertRaises(FileExistsError):
            mod.install_all(home=self.fake_home, skip_agy_plugin=True)
        self.assertEqual((existing / "SKILL.md").read_text(encoding="utf-8"), "user skill")
        self.assertFalse((self.fake_home / ".claude/skills/superpowers-hybrid").is_symlink())

    def test_delegate_chain_is_linked_next_to_delegate_cli(self):
        mod = load_installer()
        kwargs = {"home": self.fake_home, "agy_bin": str(self.fake_agy)}
        link = self.fake_home / ".local" / "bin" / "delegate-chain"
        self.assertEqual(mod.install_all(**kwargs)["delegate_chain"], {"path": str(link), "status": "linked"})
        self.assertEqual(link.resolve(), (REPO_ROOT / "bin" / "delegate-chain").resolve())
        self.assertTrue(os.access(link, os.X_OK))
        self.assertEqual(mod.check_status(**kwargs)["delegate_chain"]["status"], "installed")
        self.assertEqual(mod.uninstall_all(**kwargs)["delegate_chain"]["status"], "removed")
        self.assertFalse(link.is_symlink())

    def test_force_replaces_dangling_links_from_a_moved_checkout(self):
        mod = load_installer()
        moved = Path(self.tmp.name) / "moved-checkout"
        links = {
            self.fake_home / ".local/bin/delegate-cli": REPO_ROOT / "bin/delegate-cli",
            self.fake_home / ".agents/skills/superpowers-hybrid": REPO_ROOT / "skills/superpowers-hybrid",
            self.fake_home / ".claude/skills/superpowers-hybrid": REPO_ROOT / "skills/superpowers-hybrid",
            self.fake_home / ".config/opencode/skills/superpowers-hybrid": REPO_ROOT / "skills/superpowers-hybrid",
        }
        for link in links:
            link.parent.mkdir(parents=True)
            link.symlink_to(moved / link.name)

        with self.assertRaises(FileExistsError):
            mod.install_all(home=self.fake_home, skip_agy_plugin=True)
        mod.install_all(home=self.fake_home, skip_agy_plugin=True, force=True)
        for link, source in links.items():
            self.assertEqual(link.resolve(strict=True), source.resolve())

    def test_uninstall_removes_only_matching_symlinks_and_calls_agy_uninstall(self):
        mod = load_installer()
        mod.install_all(home=self.fake_home, agy_bin=str(self.fake_agy))

        # Replace delegate-cli with an unrelated symlink to confirm uninstall won't remove foreign links
        foreign_target = Path(self.tmp.name) / "other_tool"
        foreign_target.write_text("other", encoding="utf-8")
        cli_link = self.fake_home / ".local" / "bin" / "delegate-cli"
        cli_link.unlink()
        cli_link.symlink_to(foreign_target)

        res = mod.uninstall_all(home=self.fake_home, agy_bin=str(self.fake_agy))
        self.assertTrue(res["ok"])

        skill_link = self.fake_home / ".agents" / "skills" / "superpowers-hybrid"
        self.assertFalse(skill_link.exists() or skill_link.is_symlink())
        # Foreign symlink must stay intact
        self.assertTrue(cli_link.is_symlink())
        self.assertEqual(cli_link.resolve(), foreign_target.resolve())
        self.assertIn(["plugin", "uninstall", "superpowers-hybrid"], self._read_agy_calls())
        self.assertFalse(self.agy_state.exists())
        self.assertTrue(mod.uninstall_all(home=self.fake_home, agy_bin=str(self.fake_agy))["ok"])
        self.assertFalse(self.agy_state.exists())
        self.assertEqual(cli_link.resolve(), foreign_target.resolve())

    def test_init_config_writes_optional_global_config_without_model_names(self):
        mod = load_installer()
        res = mod.install_all(home=self.fake_home, skip_agy_plugin=True, init_config=True)
        self.assertTrue(res["ok"])

        cfg_path = self.fake_home / ".config" / "superpowers-hybrid" / "config.json"
        self.assertTrue(cfg_path.is_file())
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["enabled"], True)
        self.assertEqual(cfg["review_frequency"], "per-task")
        self.assertEqual(cfg["phase_preferences"], {})
        self.assertEqual(cfg["on_quota"], "ask")
        self.assertEqual(cfg["fallback_chains"], {})

        # Does not overwrite existing user config
        cfg["review_frequency"] = "final-only"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        mod.install_all(home=self.fake_home, skip_agy_plugin=True, init_config=True)
        cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg_after["review_frequency"], "final-only")

    def test_explicit_home_is_used_by_agy_for_install_status_and_uninstall(self):
        mod = load_installer()
        caller = Path(self.tmp.name) / "caller"
        caller.mkdir()
        env = {
            "HOME": str(caller),
            "XDG_CONFIG_HOME": str(caller / "config"),
            "XDG_DATA_HOME": str(caller / "data"),
            "GEMINI_HOME": str(caller / "gemini"),
        }
        kwargs = {"home": self.fake_home, "agy_bin": str(self.fake_agy)}
        with patch.dict(os.environ, env):
            mod.install_all(**kwargs)
            mod.check_status(**kwargs)
            mod.uninstall_all(**kwargs)
        received = [json.loads(line) for line in self.agy_env.read_text().splitlines()]
        self.assertEqual(len(received), 3)
        for child_env in received:
            self.assertEqual(child_env["HOME"], str(self.fake_home))
            for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "GEMINI_HOME"):
                self.assertIsNone(child_env[key])


if __name__ == "__main__":
    unittest.main()
