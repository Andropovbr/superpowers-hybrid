import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
import warnings
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_PY = REPO_ROOT / "scripts" / "install.py"


def load_installer():
    spec = importlib.util.spec_from_file_location("install_script", str(INSTALL_PY))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RELEASE_FILES = (
    "bin/delegate-cli",
    "bin/delegate-chain",
    "scripts/install.py",
    "skills/superpowers-hybrid/SKILL.md",
    "opencode/agents/hybrid-reader.md",
    "plugin.json",
)
EXECUTABLE_RELEASE_FILES = {"bin/delegate-cli", "bin/delegate-chain", "scripts/install.py"}


def copy_real_release_files(destination: Path) -> None:
    for rel in RELEASE_FILES:
        source = REPO_ROOT / rel
        target = destination / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
        target.chmod(0o755 if rel in EXECUTABLE_RELEASE_FILES else 0o644)


def snapshot_tree(root: Path) -> dict:
    state = {}
    if not os.path.lexists(root):
        return state
    stack = [(Path(root), Path("."))]
    while stack:
        path, rel = stack.pop()
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode):
            state[rel.as_posix()] = ("symlink", os.readlink(path))
        elif stat.S_ISDIR(st.st_mode):
            state[rel.as_posix()] = ("dir", stat.S_IMODE(st.st_mode))
            for child in sorted(path.iterdir(), key=lambda item: item.name):
                stack.append((child, rel / child.name))
        elif stat.S_ISREG(st.st_mode):
            state[rel.as_posix()] = (
                "file",
                stat.S_IMODE(st.st_mode),
                path.read_bytes(),
            )
        else:
            state[rel.as_posix()] = ("other", stat.S_IFMT(st.st_mode))
    return state


class StableInstallationTests(unittest.TestCase):
    LINK_RELS = {
        "delegate_cli": "bin/delegate-cli",
        "delegate_chain": "bin/delegate-chain",
        "codex_skill": "skills/superpowers-hybrid",
        "claude_skill": "skills/superpowers-hybrid",
        "opencode_skill": "skills/superpowers-hybrid",
        "opencode_reader_agent": "opencode/agents/hybrid-reader.md",
    }

    def setUp(self):
        self.mod = load_installer()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.agy_log = self.root / "agy_calls.jsonl"
        self.fake_agy = self.root / "fake_agy"
        self.fake_agy.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
with Path({str(self.agy_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
print("ok")
""",
            encoding="utf-8",
        )
        self.fake_agy.chmod(0o755)
        self._git("init", "-q")
        self._git("config", "user.email", "worker@example.invalid")
        self._git("config", "user.name", "Worker")
        copy_real_release_files(self.repo)
        (self.repo / "README.txt").write_text("v1\n", encoding="utf-8")
        self.sha1 = self._commit_all("initial")
        self.data_root = self.home / ".local" / "share" / "superpowers-hybrid"
        self.current = self.data_root / "current"

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def _commit_all(self, message):
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD").strip()

    def _write_and_commit(self, rel, content, message):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return self._commit_all(message)

    def _managed_paths(self, home=None, bin_dir=None, config_home=None):
        home = self.home if home is None else home
        config_home = home / ".config" if config_home is None else config_home
        (
            cli,
            chain,
            codex,
            claude,
            opencode,
            reader,
            _config,
        ) = self.mod._targets(home, bin_dir, config_home)
        return {
            "delegate_cli": cli,
            "delegate_chain": chain,
            "codex_skill": codex,
            "claude_skill": claude,
            "opencode_skill": opencode,
            "opencode_reader_agent": reader,
        }

    def _install(self, **kwargs):
        kwargs.setdefault("home", self.home)
        kwargs.setdefault("repo_root", self.repo)
        kwargs.setdefault("skip_agy_plugin", True)
        return self.mod.install_all(**kwargs)

    def _uninstall(self, **kwargs):
        kwargs.setdefault("home", self.home)
        kwargs.setdefault("repo_root", self.repo)
        kwargs.setdefault("skip_agy_plugin", True)
        return self.mod.uninstall_all(**kwargs)

    def _status(self, **kwargs):
        kwargs.setdefault("home", self.home)
        kwargs.setdefault("repo_root", self.repo)
        kwargs.setdefault("skip_agy_plugin", True)
        return self.mod.check_status(**kwargs)

    def _upgrade(self, **kwargs):
        kwargs.setdefault("home", self.home)
        kwargs.setdefault("repo_root", self.repo)
        kwargs.setdefault("skip_agy_plugin", True)
        return self.mod.upgrade_all(**kwargs)

    def _rollback(self, **kwargs):
        kwargs.setdefault("home", self.home)
        kwargs.setdefault("repo_root", self.repo)
        kwargs.setdefault("skip_agy_plugin", True)
        return self.mod.rollback_all(**kwargs)

    def _state_bytes(self):
        return (self.data_root / "state.json").read_bytes()

    def _make_legacy_links(self, paths=None):
        paths = self._managed_paths() if paths is None else paths
        for key, rel in self.LINK_RELS.items():
            link = paths[key]
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to((self.repo / rel).resolve())
        return paths

    def _write_state_file(self, content, data_root=None):
        root = self.data_root if data_root is None else data_root
        root.mkdir(parents=True, exist_ok=True)
        path = root / "state.json"
        text = json.dumps(content, indent=2) + "\n" if isinstance(content, dict) else content
        path.write_text(text, encoding="utf-8")
        return path

    def _managed_link_targets(self):
        return {
            key: os.readlink(path)
            for key, path in self._managed_paths().items()
        }

    def _serialized_state(self, active, previous):
        return self.mod._serialize_state(
            {
                "schema_version": 1,
                "active_commit": active,
                "previous_commit": previous,
            },
            self.data_root / "state.json",
        )

    def _publish_pending_journal(
        self,
        before_commit,
        before_bytes,
        after_commit,
        after_bytes,
        *,
        operation="upgrade",
    ):
        journal_path = self.data_root / "transaction.json"
        journal = self.mod._build_transaction_journal(
            operation,
            f"releases/{before_commit}",
            before_bytes,
            f"releases/{after_commit}",
            after_bytes,
            path=journal_path,
        )
        payload = self.mod._publish_transaction_journal(self.data_root, journal)
        return journal_path, payload

    def _prepare_guard_baseline(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        self._upgrade()
        sha3 = self._write_and_commit("README.txt", "v3\n", "third")
        return sha2, sha3

    def _assert_all_lifecycle_operations_blocked(
        self,
        active_commit,
        *,
        expected_status,
        expected_operation=None,
        expected_error_fragment=None,
        snapshot_each=True,
    ):
        before = snapshot_tree(self.home) if snapshot_each else None
        invocations = (
            ("install", "install", {}),
            ("install-dry-run", "install", {"dry_run": True}),
            ("install-force", "install", {"force": True}),
            ("install-init-config", "install", {"init_config": True}),
            ("install-no-op", "install", {"commit": active_commit}),
            ("upgrade", "upgrade", {}),
            ("upgrade-dry-run", "upgrade", {"dry_run": True}),
            ("upgrade-no-op", "upgrade", {"commit": active_commit}),
            ("rollback", "rollback", {}),
            ("rollback-dry-run", "rollback", {"dry_run": True}),
            ("rollback-no-op", "rollback", {"commit": active_commit}),
            ("uninstall", "uninstall", {}),
            ("uninstall-dry-run", "uninstall", {"dry_run": True}),
        )
        callers = {
            "install": self._install,
            "upgrade": self._upgrade,
            "rollback": self._rollback,
            "uninstall": self._uninstall,
        }
        for label, command, extra in invocations:
            with self.subTest(mode=label):
                kwargs = {**extra, "agy_bin": str(self.fake_agy)}
                result = callers[command](**kwargs)
                self.assertFalse(result["ok"])
                self.assertIn(f"Refusing {command}", result["error"])
                self.assertIn("pending transaction journal", result["error"])
                self.assertIn(
                    "interrupted transaction recovery is not implemented",
                    result["error"],
                )
                if expected_error_fragment is not None:
                    self.assertIn(expected_error_fragment, result["error"])
                transaction = result["transaction"]
                self.assertTrue(transaction["blocked"])
                self.assertEqual(transaction["status"], expected_status)
                if expected_operation is not None:
                    self.assertEqual(
                        transaction["operation"], expected_operation
                    )
                if snapshot_each:
                    self.assertEqual(snapshot_tree(self.home), before)
                self.assertFalse(self.agy_log.exists())

    def _patch_after_state_sync(self, callback):
        real_sync = self.mod._sync_directory
        calls = {"count": 0}

        def syncing(directory):
            result = real_sync(directory)
            calls["count"] += 1
            if calls["count"] == 3:
                callback()
            return result

        return patch.object(self.mod, "_sync_directory", side_effect=syncing)

    def _install_with_previous_release(self):
        self._install()
        previous = self._write_and_commit("README.txt", "v2\n", "second")
        materialized = self.mod.materialize_release(
            repo_root=self.repo, data_root=self.data_root, commit=previous
        )
        self._write_state_file(
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": previous,
            }
        )
        return (
            previous,
            Path(materialized["release_dir"]),
            Path(materialized["manifest_path"]),
        )

    def test_initial_install_creates_relative_current_and_six_lexical_links(self):
        result = self._install()
        self.assertTrue(result["ok"])
        release_dir = self.data_root / "releases" / self.sha1
        manifest_path = self.data_root / "releases" / f"{self.sha1}.json"

        self.assertTrue(self.current.is_symlink())
        self.assertEqual(os.readlink(self.current), f"releases/{self.sha1}")
        self.assertFalse(os.path.isabs(os.readlink(self.current)))
        self.assertEqual(self.current.resolve(strict=True), release_dir.resolve(strict=True))
        manifest = self.mod.validate_release(
            release_dir, manifest_path, expected_commit=self.sha1
        )
        self.assertEqual(manifest["commit"], self.sha1)
        self.assertEqual(result["release"]["status"], "valid")
        self.assertEqual(result["release"]["commit"], self.sha1)
        self.assertEqual(result["current"]["status"], "linked")

        paths = self._managed_paths()
        for key, rel in self.LINK_RELS.items():
            with self.subTest(link=key):
                link = paths[key]
                self.assertTrue(link.is_symlink())
                raw = os.readlink(link)
                self.assertEqual(raw, str(self.data_root / "current" / rel))
                self.assertIn("/current/", raw)
                self.assertNotIn("/releases/", raw)
                self.assertEqual(
                    link.resolve(strict=True),
                    (release_dir / rel).resolve(strict=True),
                )
                self.assertEqual(result[key]["status"], "linked")
        self.assertTrue(os.access(paths["delegate_cli"], os.X_OK))
        self.assertFalse(self.agy_log.exists())

    def test_current_is_published_with_temporary_sibling_and_os_replace(self):
        real_replace = os.replace
        publications = []

        def record_replace(src, dst):
            if Path(dst) == self.current:
                publications.append((Path(src), Path(dst), os.readlink(src)))
            return real_replace(src, dst)

        with patch("os.replace", side_effect=record_replace):
            self._install()

        self.assertEqual(len(publications), 1)
        source, destination, target = publications[0]
        self.assertEqual(destination, self.current)
        self.assertEqual(source.parent, self.data_root)
        self.assertEqual(target, f"releases/{self.sha1}")
        self.assertFalse(os.path.lexists(source))

    def test_recognized_legacy_links_are_migrated(self):
        paths = self._make_legacy_links()
        result = self._install()
        self.assertTrue(result["ok"])
        for key, rel in self.LINK_RELS.items():
            with self.subTest(link=key):
                self.assertEqual(result[key]["status"], "linked")
                self.assertEqual(
                    os.readlink(paths[key]),
                    str(self.data_root / "current" / rel),
                )
        self.assertEqual(os.readlink(self.current), f"releases/{self.sha1}")
        self.assertTrue((self.repo / "bin" / "delegate-cli").is_file())
        self.assertTrue((self.repo / "skills" / "superpowers-hybrid").is_dir())

    def test_foreign_collisions_are_refused_without_destructive_changes(self):
        paths = self._managed_paths()
        directory = paths["claude_skill"]
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text("user skill\n", encoding="utf-8")
        other = self.root / "other-checkout" / "bin" / "delegate-cli"
        other.parent.mkdir(parents=True)
        other.write_text("other cli\n", encoding="utf-8")
        foreign_link = paths["delegate_cli"]
        foreign_link.parent.mkdir(parents=True)
        foreign_link.symlink_to(other)
        before = snapshot_tree(self.home)

        for force in (False, True):
            with self.subTest(force=force):
                with self.assertRaises(FileExistsError):
                    self._install(force=force)
                self.assertEqual(snapshot_tree(self.home), before)
                self.assertFalse(os.path.lexists(self.data_root))
                self.assertEqual(
                    (directory / "SKILL.md").read_text(encoding="utf-8"),
                    "user skill\n",
                )
                self.assertEqual(os.readlink(foreign_link), str(other))

    def test_foreign_current_path_is_preserved_and_refused(self):
        self.data_root.mkdir(parents=True)
        self.current.write_text("user file\n", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            self._install(force=True)
        self.assertEqual(self.current.read_text(encoding="utf-8"), "user file\n")
        for link in self._managed_paths().values():
            self.assertFalse(os.path.lexists(link))

        other = self.root / "other-current"
        other.mkdir()
        self.current.unlink()
        self.current.symlink_to(other)
        before = snapshot_tree(self.home)
        with self.assertRaises(FileExistsError):
            self._install(force=True)
        self.assertEqual(snapshot_tree(self.home), before)

        res = self._uninstall()
        self.assertEqual(res["current"]["status"], "skipped_foreign_symlink")
        self.assertTrue(self.current.is_symlink())
        self.assertEqual(os.readlink(self.current), str(other))

    def test_same_release_reinstall_is_idempotent_and_repairs_links(self):
        self._install()
        release_dir = self.data_root / "releases" / self.sha1
        manifest_path = self.data_root / "releases" / f"{self.sha1}.json"
        manifest_bytes = manifest_path.read_bytes()
        manifest_mtime = manifest_path.stat().st_mtime_ns
        paths = self._managed_paths()

        second = self._install()
        self.assertTrue(second["release"]["reused"])
        self.assertFalse(second["local_changed"])
        self.assertEqual(second["current"]["status"], "unchanged")
        for key in self.LINK_RELS:
            self.assertEqual(second[key]["status"], "unchanged")

        paths["delegate_cli"].unlink()
        paths["delegate_chain"].unlink()
        paths["delegate_chain"].symlink_to(
            (self.repo / "bin" / "delegate-chain").resolve()
        )
        third = self._install()
        self.assertTrue(third["release"]["reused"])
        self.assertTrue(third["local_changed"])
        self.assertEqual(third["delegate_cli"]["status"], "linked")
        self.assertEqual(third["delegate_chain"]["status"], "linked")
        for key, rel in self.LINK_RELS.items():
            self.assertEqual(
                os.readlink(paths[key]),
                str(self.data_root / "current" / rel),
            )
        self.assertEqual(manifest_path.read_bytes(), manifest_bytes)
        self.assertEqual(manifest_path.stat().st_mtime_ns, manifest_mtime)
        self.assertEqual(
            sorted(item.name for item in (self.data_root / "releases").iterdir()),
            sorted([self.sha1, f"{self.sha1}.json"]),
        )
        self.mod.validate_release(release_dir, manifest_path, expected_commit=self.sha1)

    def test_reinstall_noop_preserves_identity_and_avoids_publication_helpers(self):
        self._install(init_config=True)
        state_path = self.data_root / "state.json"
        manifest_path = self.data_root / "releases" / f"{self.sha1}.json"
        release_dir = self.data_root / "releases" / self.sha1
        config_path = self.home / ".config" / "superpowers-hybrid" / "config.json"
        paths = self._managed_paths()
        state_bytes = state_path.read_bytes()
        manifest_bytes = manifest_path.read_bytes()
        config_bytes = config_path.read_bytes()
        release_snapshot = snapshot_tree(release_dir)

        def identity(path):
            st = path.lstat()
            return (st.st_ino, st.st_size, st.st_mtime_ns)

        tracked = {
            "state": state_path,
            "current": self.current,
            "manifest": manifest_path,
            "config": config_path,
            **{f"link_{key}": path for key, path in paths.items()},
        }
        identities = {key: identity(path) for key, path in tracked.items()}
        with patch.object(
            self.mod,
            "_publish_state",
            side_effect=AssertionError("unexpected state publication"),
        ), patch.object(
            self.mod,
            "_publish_state_bytes",
            side_effect=AssertionError("unexpected state bytes publication"),
        ), patch.object(
            self.mod,
            "_publish_symlink",
            side_effect=AssertionError("unexpected symlink publication"),
        ), patch.object(
            self.mod,
            "_publish_transaction_journal",
            side_effect=AssertionError("unexpected journal publication"),
        ):
            result = self._install(init_config=True)

        self.assertTrue(result["ok"])
        self.assertFalse(result["local_changed"])
        self.assertTrue(result["release"]["reused"])
        self.assertEqual(result["state"]["status"], "unchanged")
        self.assertEqual(result["config"]["status"], "preserved_existing")
        self.assertEqual(state_path.read_bytes(), state_bytes)
        self.assertEqual(manifest_path.read_bytes(), manifest_bytes)
        self.assertEqual(config_path.read_bytes(), config_bytes)
        self.assertEqual(snapshot_tree(release_dir), release_snapshot)
        self.assertEqual(
            {key: identity(path) for key, path in tracked.items()},
            identities,
        )

    def test_reinstall_repairs_missing_config_without_republishing_other_state(self):
        self._install(init_config=True)
        state_path = self.data_root / "state.json"
        manifest_path = self.data_root / "releases" / f"{self.sha1}.json"
        config_path = self.home / ".config" / "superpowers-hybrid" / "config.json"
        paths = self._managed_paths()
        state_bytes = state_path.read_bytes()
        manifest_bytes = manifest_path.read_bytes()

        def identity(path):
            st = path.lstat()
            return (st.st_ino, st.st_size, st.st_mtime_ns)

        tracked = {
            "state": state_path,
            "current": self.current,
            "manifest": manifest_path,
            **{f"link_{key}": path for key, path in paths.items()},
        }
        identities = {key: identity(path) for key, path in tracked.items()}
        config_path.unlink()

        with patch.object(
            self.mod,
            "_publish_state",
            side_effect=AssertionError("unexpected state publication"),
        ), patch.object(
            self.mod,
            "_publish_state_bytes",
            side_effect=AssertionError("unexpected state bytes publication"),
        ), patch.object(
            self.mod,
            "_publish_symlink",
            side_effect=AssertionError("unexpected symlink publication"),
        ), patch.object(
            self.mod,
            "_publish_transaction_journal",
            side_effect=AssertionError("unexpected journal publication"),
        ):
            result = self._install(init_config=True)

        self.assertTrue(result["ok"])
        self.assertTrue(result["local_changed"])
        self.assertTrue(result["release"]["reused"])
        self.assertEqual(result["state"]["status"], "unchanged")
        self.assertEqual(result["config"]["status"], "created")
        self.assertEqual(
            json.loads(config_path.read_text(encoding="utf-8")),
            self.mod.DEFAULT_CONFIG,
        )
        self.assertEqual(state_path.read_bytes(), state_bytes)
        self.assertEqual(manifest_path.read_bytes(), manifest_bytes)
        self.assertEqual(
            {key: identity(path) for key, path in tracked.items()},
            identities,
        )

    def test_different_active_release_refuses_install_and_preserves_state(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        before = snapshot_tree(self.data_root)

        with self.assertRaisesRegex(self.mod.ReleaseError, "active"):
            self._install()
        self.assertEqual(snapshot_tree(self.data_root), before)
        self.assertEqual(os.readlink(self.current), f"releases/{self.sha1}")
        self.assertFalse((self.data_root / "releases" / sha2).exists())
        self.assertFalse((self.data_root / "releases" / f"{sha2}.json").exists())

        same = self._install(commit=self.sha1)
        self.assertTrue(same["release"]["reused"])
        self.assertEqual(same["release"]["commit"], self.sha1)

        other_home = self.root / "other-home"
        other_home.mkdir()
        chosen = self._install(home=other_home, commit=sha2)
        self.assertEqual(chosen["release"]["commit"], sha2)
        self.assertEqual(
            os.readlink(other_home / ".local/share/superpowers-hybrid/current"),
            f"releases/{sha2}",
        )
        chosen_release = other_home / ".local/share/superpowers-hybrid/releases" / sha2
        self.assertEqual(
            (chosen_release / "README.txt").read_text(encoding="utf-8"), "v2\n"
        )

    def test_checkout_edits_branch_and_removal_do_not_affect_installed_runtime(self):
        self._install()
        release_dir = self.data_root / "releases" / self.sha1
        installed_cli = release_dir / "bin" / "delegate-cli"
        before = snapshot_tree(release_dir)
        original_cli = (REPO_ROOT / "bin" / "delegate-cli").read_bytes()
        self.assertEqual(installed_cli.read_bytes(), original_cli)

        (self.repo / "bin" / "delegate-cli").write_text(
            "#!/usr/bin/env python3\nprint('dirty')\n", encoding="utf-8"
        )
        (self.repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")
        self.assertEqual(snapshot_tree(release_dir), before)

        self._git("checkout", "-q", "-b", "other")
        (self.repo / "bin" / "delegate-cli").write_text(
            "#!/usr/bin/env python3\nprint('other branch')\n", encoding="utf-8"
        )
        self._commit_all("other branch")
        self.assertEqual(snapshot_tree(release_dir), before)
        self.assertEqual(os.readlink(self.current), f"releases/{self.sha1}")

        shutil.rmtree(self.repo)
        status = self._status(repo_root=self.repo)
        self.assertEqual(status["release"]["status"], "valid")
        self.assertTrue(status["release"]["valid"])
        self.assertEqual(status["current"]["status"], "installed")
        for key in self.LINK_RELS:
            self.assertEqual(status[key]["status"], "installed")
            self.assertTrue(status[key]["owned"])
        self.assertEqual(snapshot_tree(release_dir), before)
        proc = subprocess.run(
            [str(installed_cli), "--help"],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertIn(proc.returncode, (0, 2), proc.stderr)
        self.assertIn("usage: delegate-cli", proc.stdout)
        self.assertEqual(snapshot_tree(release_dir), before)

    def test_status_and_uninstall_from_installed_snapshot_without_git_checkout(self):
        self._install(init_config=True)
        release_dir = self.data_root / "releases" / self.sha1
        manifest_path = self.data_root / "releases" / f"{self.sha1}.json"
        config_path = self.home / ".config" / "superpowers-hybrid" / "config.json"
        snapshot_installer = release_dir / "scripts" / "install.py"
        self.assertTrue(config_path.is_file())
        config_text = config_path.read_text(encoding="utf-8")
        shutil.rmtree(self.repo)

        env = dict(os.environ)
        env.pop("XDG_CONFIG_HOME", None)
        env.pop("XDG_DATA_HOME", None)
        proc = subprocess.run(
            [
                str(snapshot_installer),
                "status",
                "--home",
                str(self.home),
                "--skip-agy",
            ],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        status = json.loads(proc.stdout)
        self.assertEqual(status["release"]["status"], "valid")
        self.assertEqual(status["release"]["commit"], self.sha1)
        self.assertEqual(status["current"]["status"], "installed")
        for key in self.LINK_RELS:
            self.assertEqual(status[key]["status"], "installed")
            self.assertTrue(status[key]["owned"])
            self.assertFalse(status[key]["legacy"])

        proc = subprocess.run(
            [
                str(snapshot_installer),
                "uninstall",
                "--home",
                str(self.home),
                "--skip-agy",
            ],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        for key in self.LINK_RELS:
            self.assertEqual(result[key]["status"], "removed")
        self.assertEqual(result["current"]["status"], "removed")
        for link in self._managed_paths().values():
            self.assertFalse(os.path.lexists(link))
        self.assertFalse(os.path.lexists(self.current))
        self.assertTrue(release_dir.is_dir())
        self.assertTrue(manifest_path.is_file())
        self.assertEqual(config_path.read_text(encoding="utf-8"), config_text)

    def test_status_reports_release_integrity_and_link_ownership(self):
        self._install()
        paths = self._managed_paths()
        release_dir = self.data_root / "releases" / self.sha1

        foreign = self.root / "foreign-tool"
        foreign.write_text("foreign\n", encoding="utf-8")
        paths["delegate_cli"].unlink()
        paths["delegate_cli"].symlink_to(foreign)
        paths["codex_skill"].unlink()
        paths["codex_skill"].symlink_to(
            (self.repo / "skills" / "superpowers-hybrid").resolve()
        )

        status = self._status()
        self.assertEqual(status["release"]["status"], "valid")
        self.assertTrue(status["release"]["valid"])
        self.assertEqual(status["delegate_cli"]["status"], "foreign_symlink")
        self.assertFalse(status["delegate_cli"]["owned"])
        self.assertEqual(status["codex_skill"]["status"], "installed")
        self.assertTrue(status["codex_skill"]["owned"])
        self.assertTrue(status["codex_skill"]["legacy"])

        (release_dir / "plugin.json").write_text("corrupt\n", encoding="utf-8")
        corrupt = self._status()
        self.assertEqual(corrupt["release"]["status"], "invalid")
        self.assertFalse(corrupt["release"]["valid"])
        self.assertIn("modified content", corrupt["release"]["error"])
        self.assertEqual(corrupt["current"]["status"], "invalid_release")

    def test_uninstall_removes_only_owned_links_and_current_and_retains_releases(self):
        self._install(init_config=True)
        paths = self._managed_paths()
        config_path = self.home / ".config" / "superpowers-hybrid" / "config.json"
        release_dir = self.data_root / "releases" / self.sha1
        manifest_path = self.data_root / "releases" / f"{self.sha1}.json"
        config_text = config_path.read_text(encoding="utf-8")

        foreign = self.root / "foreign-tool"
        foreign.write_text("foreign\n", encoding="utf-8")
        paths["delegate_cli"].unlink()
        paths["delegate_cli"].symlink_to(foreign)
        paths["delegate_chain"].unlink()
        paths["delegate_chain"].symlink_to(
            (self.repo / "bin" / "delegate-chain").resolve()
        )
        unrelated = self.home / ".local" / "bin" / "other-tool"
        unrelated.write_text("keep\n", encoding="utf-8")

        result = self._uninstall()
        self.assertEqual(result["delegate_cli"]["status"], "skipped_foreign_symlink")
        self.assertTrue(paths["delegate_cli"].is_symlink())
        self.assertEqual(paths["delegate_cli"].resolve(), foreign.resolve())
        self.assertEqual(result["delegate_chain"]["status"], "removed")
        self.assertFalse(os.path.lexists(paths["delegate_chain"]))
        for key in (
            "codex_skill",
            "claude_skill",
            "opencode_skill",
            "opencode_reader_agent",
        ):
            self.assertEqual(result[key]["status"], "removed")
            self.assertFalse(os.path.lexists(paths[key]))
        self.assertEqual(result["current"]["status"], "removed")
        self.assertEqual(result["state"]["status"], "removed")
        self.assertFalse(os.path.lexists(self.current))
        self.assertFalse(os.path.lexists(self.data_root / "state.json"))
        self.assertTrue(release_dir.is_dir())
        self.assertTrue(manifest_path.is_file())
        self.assertEqual(config_path.read_text(encoding="utf-8"), config_text)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep\n")

        again = self._uninstall()
        self.assertEqual(again["delegate_cli"]["status"], "skipped_foreign_symlink")
        self.assertEqual(again["current"]["status"], "absent")
        self.assertEqual(again["state"]["status"], "absent")
        self.assertTrue(paths["delegate_cli"].is_symlink())

    def test_uninstall_recognizes_legacy_links_but_preserves_foreign_ones(self):
        paths = self._managed_paths()
        for key, rel in self.LINK_RELS.items():
            if key == "delegate_cli":
                continue
            link = paths[key]
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to((self.repo / rel).resolve())
        foreign = self.root / "other-checkout" / "bin" / "delegate-cli"
        foreign.parent.mkdir(parents=True)
        foreign.write_text("foreign\n", encoding="utf-8")
        paths["delegate_cli"].parent.mkdir(parents=True, exist_ok=True)
        paths["delegate_cli"].symlink_to(foreign)

        result = self._uninstall()
        self.assertEqual(result["delegate_cli"]["status"], "skipped_foreign_symlink")
        self.assertTrue(paths["delegate_cli"].is_symlink())
        for key in self.LINK_RELS:
            if key == "delegate_cli":
                continue
            self.assertEqual(result[key]["status"], "removed")
            self.assertFalse(os.path.lexists(paths[key]))
        self.assertEqual(result["current"]["status"], "absent")

    def test_install_uses_committed_content_when_checkout_is_dirty(self):
        (self.repo / "bin" / "delegate-cli").write_text(
            "#!/usr/bin/env python3\nprint('dirty')\n", encoding="utf-8"
        )
        (self.repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            result = self._install()
        release_dir = self.data_root / "releases" / self.sha1
        self.assertEqual(result["release"]["commit"], self.sha1)
        self.assertEqual(
            (release_dir / "bin" / "delegate-cli").read_bytes(),
            (REPO_ROOT / "bin" / "delegate-cli").read_bytes(),
        )
        self.assertFalse((release_dir / "untracked.txt").exists())

    def test_install_commit_validation_and_uninstall_explicit_skip(self):
        before = snapshot_tree(self.home)
        with self.assertRaises(self.mod.ReleaseError):
            self._install(commit="HEAD")
        with self.assertRaises(self.mod.ReleaseError):
            self._install(commit=self.sha1[:12])
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertFalse(self.agy_log.exists())

        self._install()
        removed = self.mod.uninstall_all(
            home=self.home,
            repo_root=self.repo,
            skip_agy_plugin=True,
            agy_bin=str(self.fake_agy),
        )
        self.assertTrue(removed["ok"])
        self.assertEqual(
            removed["antigravity_plugin"]["status"], "skipped_by_flag"
        )
        self.assertEqual(removed["current"]["status"], "removed")
        self.assertEqual(removed["state"]["status"], "removed")
        self.assertFalse(self.agy_log.exists())

    def test_dry_run_does_not_mutate_or_invoke_agy(self):
        before = snapshot_tree(self.home)
        preview = self._install(
            dry_run=True,
            init_config=True,
            agy_bin=str(self.fake_agy),
        )
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["release"]["status"], "planned")
        self.assertEqual(preview["current"]["status"], "linked")
        for key in self.LINK_RELS:
            self.assertEqual(preview[key]["status"], "linked")
        self.assertEqual(preview["config"]["status"], "created")
        self.assertEqual(preview["state"]["status"], "created")
        self.assertEqual(preview["state"]["active_commit"], self.sha1)
        self.assertIsNone(preview["state"]["previous_commit"])
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertFalse(os.path.lexists(self.data_root))
        self.assertFalse(self.agy_log.exists())

        self._install(init_config=True)
        state_path = self.data_root / "state.json"
        self.assertTrue(state_path.is_file())
        after_install = snapshot_tree(self.home)
        preview_uninstall = self._uninstall(
            dry_run=True, agy_bin=str(self.fake_agy)
        )
        self.assertTrue(preview_uninstall["ok"])
        for key in self.LINK_RELS:
            self.assertEqual(preview_uninstall[key]["status"], "removed")
        self.assertEqual(preview_uninstall["current"]["status"], "removed")
        self.assertEqual(preview_uninstall["state"]["status"], "removed")
        self.assertEqual(preview_uninstall["releases"]["status"], "retained")
        self.assertEqual(snapshot_tree(self.home), after_install)
        self.assertFalse(self.agy_log.exists())

        state_before = state_path.read_bytes()
        preview_reinstall = self._install(dry_run=True)
        self.assertEqual(preview_reinstall["state"]["status"], "unchanged")
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(snapshot_tree(self.home), after_install)

    def test_activation_failure_preserves_legacy_links_and_cleans_temp(self):
        paths = self._make_legacy_links()
        original_targets = {
            key: os.readlink(paths[key]) for key in self.LINK_RELS
        }
        real_replace = os.replace

        def fail_current(src, dst):
            if Path(dst) == self.current:
                raise OSError("simulated activation failure")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=fail_current):
            with self.assertRaisesRegex(OSError, "simulated activation failure"):
                self._install()
        self.assertFalse(os.path.lexists(self.current))
        for key in self.LINK_RELS:
            self.assertEqual(os.readlink(paths[key]), original_targets[key])
        leftovers = [
            path.name
            for path in self.data_root.iterdir()
            if path.name.startswith(".current.tmp-")
        ]
        self.assertEqual(leftovers, [])

    def test_link_failure_restores_previous_current_and_managed_links(self):
        # A current pointer to the selected release with a missing snapshot may be
        # repaired; a later link failure must preserve that pointer and legacy links.
        self.data_root.mkdir(parents=True)
        self.current.symlink_to(f"releases/{self.sha1}")
        paths = self._make_legacy_links()
        original_targets = {
            key: os.readlink(paths[key]) for key in self.LINK_RELS
        }
        real_replace = os.replace

        def fail_link(src, dst):
            if Path(dst) == paths["claude_skill"]:
                raise OSError("simulated link failure")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=fail_link):
            with self.assertRaisesRegex(OSError, "simulated link failure"):
                self._install()
        self.assertEqual(os.readlink(self.current), f"releases/{self.sha1}")
        for key in self.LINK_RELS:
            self.assertEqual(os.readlink(paths[key]), original_targets[key])
        self.assertTrue((self.data_root / "releases" / self.sha1).is_dir())

    def test_incomplete_recovery_is_reported_explicitly(self):
        paths = self._make_legacy_links()
        real_replace = os.replace
        state = {"link_failed": False}

        def fail_link_then_restore(src, dst):
            destination = Path(dst)
            if destination == paths["delegate_chain"] and not state["link_failed"]:
                state["link_failed"] = True
                raise OSError("simulated link failure")
            if destination == paths["delegate_cli"] and state["link_failed"]:
                raise OSError("simulated restore failure")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=fail_link_then_restore):
            with self.assertRaises(self.mod.ReleaseError) as ctx:
                self._install()
        message = str(ctx.exception)
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertEqual(str(ctx.exception.__cause__), "simulated link failure")
        self.assertIn("restoration incomplete", message)
        self.assertIn("simulated link failure", message)
        self.assertIn("simulated restore failure", message)
        self.assertIn(str(paths["delegate_cli"]), message)
        self.assertFalse(os.path.lexists(self.current))

    def test_init_config_preserves_existing_configuration(self):
        result = self._install(init_config=True)
        self.assertEqual(result["config"]["status"], "created")
        cfg_path = self.home / ".config" / "superpowers-hybrid" / "config.json"
        self.assertTrue(cfg_path.is_file())
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["enabled"], True)
        self.assertEqual(cfg["review_frequency"], "per-task")
        self.assertEqual(cfg["phase_preferences"], {})
        self.assertEqual(cfg["on_quota"], "ask")
        self.assertEqual(cfg["fallback_chains"], {})

        cfg["review_frequency"] = "final-only"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        again = self._install(init_config=True)
        self.assertEqual(again["config"]["status"], "preserved_existing")
        self.assertEqual(
            json.loads(cfg_path.read_text(encoding="utf-8"))["review_frequency"],
            "final-only",
        )
        self._uninstall()
        self.assertTrue(cfg_path.is_file())
        self.assertEqual(
            json.loads(cfg_path.read_text(encoding="utf-8"))["review_frequency"],
            "final-only",
        )

    def test_xdg_config_and_data_home_are_used_without_explicit_home(self):
        xdg_config = self.root / "xdg-config"
        xdg_data = self.root / "xdg-data"
        env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(xdg_config),
            "XDG_DATA_HOME": str(xdg_data),
            "PATH": os.environ.get("PATH", ""),
        }
        with patch.dict(os.environ, env, clear=True):
            status = self.mod.check_status(
                repo_root=self.repo, skip_agy_plugin=True
            )
            self.assertEqual(status["opencode_skill"]["status"], "not_installed")
            result = self.mod.install_all(
                repo_root=self.repo, skip_agy_plugin=True, init_config=True
            )
            self.assertEqual(
                result["opencode_skill"]["path"],
                str(xdg_config / "opencode" / "skills" / "superpowers-hybrid"),
            )
            self.assertEqual(
                result["opencode_reader_agent"]["path"],
                str(xdg_config / "opencode" / "agents" / "hybrid-reader.md"),
            )
            self.assertEqual(
                result["config"]["path"],
                str(xdg_config / "superpowers-hybrid" / "config.json"),
            )
            data_root = xdg_data / "superpowers-hybrid"
            self.assertEqual(os.readlink(data_root / "current"), f"releases/{self.sha1}")
            self.assertTrue(
                (xdg_config / "opencode" / "skills" / "superpowers-hybrid").is_symlink()
            )
            self.assertTrue(
                (xdg_config / "opencode" / "agents" / "hybrid-reader.md").is_symlink()
            )
            self.assertTrue(
                (xdg_config / "superpowers-hybrid" / "config.json").is_file()
            )
            self.assertFalse((self.home / ".config").exists())
            self.assertFalse((self.home / ".local" / "share" / "superpowers-hybrid").exists())
            # Explicit --home remains isolated from the caller's XDG environment.
            other_home = self.root / "isolated-home"
            other_home.mkdir()
            isolated = self.mod.install_all(
                home=other_home,
                repo_root=self.repo,
                skip_agy_plugin=True,
            )
            self.assertTrue(
                (
                    other_home
                    / ".local"
                    / "share"
                    / "superpowers-hybrid"
                    / "current"
                ).is_symlink()
            )
            self.assertEqual(
                isolated["opencode_skill"]["path"],
                str(other_home / ".config" / "opencode" / "skills" / "superpowers-hybrid"),
            )

    def test_relative_or_inherited_xdg_config_home_is_not_used(self):
        default = self.home / ".config" / "opencode" / "skills" / "superpowers-hybrid"
        relative = self._install(env={"XDG_CONFIG_HOME": "rel/cfg"})
        self.assertEqual(relative["opencode_skill"]["path"], str(default))
        self._uninstall(env={"XDG_CONFIG_HOME": "rel/cfg"})

        caller = self.root / "caller-config"
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(caller)}):
            result = self._install()
        self.assertEqual(result["opencode_skill"]["path"], str(default))
        self.assertFalse(caller.exists())

    def test_bin_dir_override_is_used_for_cli_and_chain_links(self):
        custom_bin = self.root / "custom-bin"
        installed = self._install(bin_dir=custom_bin)
        paths = self._managed_paths(bin_dir=custom_bin)
        self.assertEqual(installed["delegate_cli"]["path"], str(custom_bin / "delegate-cli"))
        self.assertEqual(installed["delegate_chain"]["path"], str(custom_bin / "delegate-chain"))
        for key in ("delegate_cli", "delegate_chain"):
            self.assertTrue(paths[key].is_symlink())
        self.assertFalse(
            os.path.lexists(self.home / ".local" / "bin" / "delegate-cli")
        )
        status = self._status(bin_dir=custom_bin)
        self.assertEqual(status["delegate_cli"]["status"], "installed")
        self.assertEqual(status["delegate_chain"]["status"], "installed")
        removed = self._uninstall(bin_dir=custom_bin)
        self.assertEqual(removed["delegate_cli"]["status"], "removed")
        self.assertEqual(removed["delegate_chain"]["status"], "removed")
        self.assertFalse(os.path.lexists(paths["delegate_cli"]))
        self.assertFalse(os.path.lexists(paths["delegate_chain"]))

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


    def test_config_failure_on_fresh_install_rolls_back_activation_and_config(self):
        config_dir = self.home / ".config" / "superpowers-hybrid"
        config_path = config_dir / "config.json"

        def failing_write(fd, data):
            os.write(fd, data[:4])
            os.close(fd)
            raise OSError("simulated config write failure")

        with patch.object(self.mod, "_write_all_fd", failing_write):
            with self.assertRaisesRegex(OSError, "simulated config write failure"):
                self._install(init_config=True)
        self.assertFalse(os.path.lexists(self.current))
        self.assertFalse(os.path.lexists(self.data_root / "state.json"))
        for link in self._managed_paths().values():
            self.assertFalse(os.path.lexists(link))
        self.assertFalse(os.path.lexists(config_path))
        self.assertFalse(os.path.lexists(config_dir))

    def test_config_failure_during_legacy_migration_restores_links(self):
        paths = self._make_legacy_links()
        original_targets = {
            key: os.readlink(paths[key]) for key in self.LINK_RELS
        }
        config_path = self.home / ".config" / "superpowers-hybrid" / "config.json"

        def failing_write(fd, data):
            os.write(fd, data)
            os.close(fd)
            raise OSError("simulated config write failure")

        with patch.object(self.mod, "_write_all_fd", failing_write):
            with self.assertRaisesRegex(OSError, "simulated config write failure"):
                self._install(init_config=True)
        self.assertFalse(os.path.lexists(self.current))
        for key in self.LINK_RELS:
            self.assertEqual(os.readlink(paths[key]), original_targets[key])
        self.assertFalse(os.path.lexists(config_path))

    def test_config_failure_preserves_preexisting_directory_contents(self):
        config_dir = self.home / ".config" / "superpowers-hybrid"
        config_dir.mkdir(parents=True)
        unrelated = config_dir / "unrelated.txt"
        unrelated.write_text("keep\n", encoding="utf-8")
        config_path = config_dir / "config.json"

        def failing_write(fd, data):
            os.close(fd)
            raise OSError("simulated config write failure")

        with patch.object(self.mod, "_write_all_fd", failing_write):
            with self.assertRaisesRegex(OSError, "simulated config write failure"):
                self._install(init_config=True)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep\n")
        self.assertFalse(os.path.lexists(config_path))
        self.assertFalse(os.path.lexists(self.current))

    def test_failed_install_preserves_preexisting_configuration(self):
        config_dir = self.home / ".config" / "superpowers-hybrid"
        config_dir.mkdir(parents=True)
        config_path = config_dir / "config.json"
        config_path.write_text('{"enabled": false}\n', encoding="utf-8")
        paths = self._make_legacy_links()
        real_replace = os.replace

        def fail_link(src, dst):
            if Path(dst) == paths["delegate_chain"]:
                raise OSError("simulated link failure")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=fail_link):
            with self.assertRaisesRegex(OSError, "simulated link failure"):
                self._install(init_config=True)
        self.assertEqual(
            config_path.read_text(encoding="utf-8"), '{"enabled": false}\n'
        )
        self.assertFalse(os.path.lexists(self.current))

    def test_config_failure_reports_recovery_failures(self):
        config_path = self.home / ".config" / "superpowers-hybrid" / "config.json"
        real_unlink = Path.unlink

        def failing_write(fd, data):
            os.write(fd, data)
            os.close(fd)
            raise OSError("simulated config write failure")

        def failing_unlink(path, *args, **kwargs):
            if path == config_path:
                raise OSError("simulated config cleanup failure")
            return real_unlink(path, *args, **kwargs)

        with patch.object(self.mod, "_write_all_fd", failing_write), patch.object(
            Path, "unlink", failing_unlink
        ):
            with self.assertRaises(self.mod.ReleaseError) as ctx:
                self._install(init_config=True)
        message = str(ctx.exception)
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertEqual(str(ctx.exception.__cause__), "simulated config write failure")
        self.assertIn("simulated config write failure", message)
        self.assertIn("simulated config cleanup failure", message)
        self.assertIn(str(config_path), message)
        self.assertFalse(os.path.lexists(self.current))
        for link in self._managed_paths().values():
            self.assertFalse(os.path.lexists(link))

    def test_legacy_recognition_rejects_indirect_foreign_links(self):
        paths = self._managed_paths()
        legacy_path = paths["delegate_cli"]
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.symlink_to((self.repo / "bin" / "delegate-cli").resolve())
        indirect = self.root / "indirect-cli"
        indirect.symlink_to((self.repo / "bin" / "delegate-cli").resolve())
        indirect_link = paths["delegate_chain"]
        indirect_link.parent.mkdir(parents=True, exist_ok=True)
        indirect_link.symlink_to(indirect)

        status = self._status()
        self.assertEqual(status["delegate_cli"]["status"], "installed")
        self.assertTrue(status["delegate_cli"]["owned"])
        self.assertTrue(status["delegate_cli"]["legacy"])
        self.assertEqual(status["delegate_chain"]["status"], "foreign_symlink")
        self.assertFalse(status["delegate_chain"]["owned"])

        before = snapshot_tree(self.home)
        with self.assertRaises(FileExistsError):
            self._install()
        self.assertEqual(snapshot_tree(self.home), before)

        result = self._uninstall()
        self.assertEqual(result["delegate_cli"]["status"], "removed")
        self.assertFalse(os.path.lexists(legacy_path))
        self.assertEqual(result["delegate_chain"]["status"], "skipped_foreign_symlink")
        self.assertEqual(os.readlink(indirect_link), str(indirect))

    def test_relative_legacy_style_link_is_not_recognized(self):
        paths = self._managed_paths()
        link = paths["delegate_cli"]
        link.parent.mkdir(parents=True, exist_ok=True)
        source = (self.repo / "bin" / "delegate-cli").resolve()
        link.symlink_to(os.path.relpath(source, start=link.parent))
        status = self._status()
        self.assertEqual(status["delegate_cli"]["status"], "foreign_symlink")
        self.assertFalse(status["delegate_cli"]["owned"])

    def test_missing_current_release_refuses_implicit_switch(self):
        missing = "1" * 40
        self.data_root.mkdir(parents=True)
        self.current.symlink_to(f"releases/{missing}")
        before = snapshot_tree(self.home)
        with self.assertRaisesRegex(self.mod.ReleaseError, "missing release"):
            self._install()
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertEqual(os.readlink(self.current), f"releases/{missing}")
        for link in self._managed_paths().values():
            self.assertFalse(os.path.lexists(link))

    def test_missing_current_release_is_repaired_for_same_commit(self):
        self._install()
        release_dir = self.data_root / "releases" / self.sha1
        manifest_path = self.data_root / "releases" / f"{self.sha1}.json"
        shutil.rmtree(release_dir)
        manifest_path.unlink()
        paths = self._managed_paths()
        paths["delegate_cli"].unlink()

        result = self._install()
        self.assertTrue(result["ok"])
        self.assertEqual(result["current"]["status"], "unchanged")
        self.assertEqual(os.readlink(self.current), f"releases/{self.sha1}")
        self.assertFalse(result["release"]["reused"])
        self.assertEqual(result["delegate_cli"]["status"], "linked")
        self.assertTrue(release_dir.is_dir())
        self.assertTrue(manifest_path.is_file())
        self.mod.validate_release(release_dir, manifest_path, expected_commit=self.sha1)

    def test_install_fails_closed_on_link_inspection_error(self):
        paths = self._managed_paths()
        target = paths["delegate_cli"]
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == target:
                raise PermissionError("simulated permission failure")
            return real_lstat(path)

        before = snapshot_tree(self.home)
        with patch.object(Path, "lstat", failing_lstat):
            with self.assertRaises(self.mod.ReleaseError) as ctx:
                self._install()
        self.assertIn("simulated permission failure", str(ctx.exception))
        self.assertIn(str(target), str(ctx.exception))
        self.assertEqual(snapshot_tree(self.home), before)

    def test_install_fails_closed_on_current_inspection_error(self):
        self.data_root.mkdir(parents=True)
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == self.current:
                raise PermissionError("simulated current permission failure")
            return real_lstat(path)

        before = snapshot_tree(self.home)
        with patch.object(Path, "lstat", failing_lstat):
            with self.assertRaises(self.mod.ReleaseError) as ctx:
                self._install()
        self.assertIn("simulated current permission failure", str(ctx.exception))
        self.assertEqual(snapshot_tree(self.home), before)

    def test_status_reports_inspection_errors_distinctly(self):
        self._install()
        paths = self._managed_paths()
        link = paths["delegate_cli"]
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == link:
                raise PermissionError("simulated status permission failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            status = self._status()
        self.assertEqual(status["delegate_cli"]["status"], "inspection_error")
        self.assertFalse(status["delegate_cli"]["owned"])
        self.assertIn(
            "simulated status permission failure",
            status["delegate_cli"]["error"],
        )

        real_readlink = os.readlink

        def failing_readlink(path):
            if Path(path) == link:
                raise PermissionError("simulated readlink failure")
            return real_readlink(path)

        with patch("os.readlink", failing_readlink):
            status = self._status()
        self.assertEqual(status["delegate_cli"]["status"], "inspection_error")
        self.assertIn(
            "simulated readlink failure", status["delegate_cli"]["error"]
        )

        def failing_current_lstat(path):
            if path == self.current:
                raise PermissionError("simulated current status failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_current_lstat):
            status = self._status()
        self.assertEqual(status["current"]["status"], "inspection_error")
        self.assertIn(
            "simulated current status failure", status["current"]["error"]
        )
        self.assertEqual(status["release"]["status"], "unknown")

    def test_uninstall_fails_closed_on_inspection_errors(self):
        self._install()
        paths = self._managed_paths()
        link = paths["delegate_cli"]
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == link:
                raise PermissionError("simulated uninstall inspection failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["delegate_cli"]["status"], "inspection_error")
        self.assertIn(
            "simulated uninstall inspection failure",
            result["delegate_cli"]["error"],
        )
        self.assertTrue(link.is_symlink())

        self._install()
        real_readlink = os.readlink

        def failing_readlink(path):
            if Path(path) == link:
                raise PermissionError("simulated uninstall readlink failure")
            return real_readlink(path)

        with patch("os.readlink", failing_readlink):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["delegate_cli"]["status"], "inspection_error")
        self.assertIn(
            "simulated uninstall readlink failure",
            result["delegate_cli"]["error"],
        )
        self.assertTrue(link.is_symlink())

        self._install()

        def failing_current_lstat(path):
            if path == self.current:
                raise PermissionError("simulated current inspection failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_current_lstat):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["current"]["status"], "inspection_error")
        self.assertIn(
            "simulated current inspection failure",
            result["current"]["error"],
        )
        self.assertTrue(self.current.is_symlink())

    def test_uninstall_fails_closed_on_removal_errors(self):
        self._install()
        paths = self._managed_paths()
        link = paths["delegate_cli"]
        real_unlink = Path.unlink

        def failing_unlink(path, *args, **kwargs):
            if path == link:
                raise PermissionError("simulated uninstall removal failure")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", failing_unlink):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["delegate_cli"]["status"], "removal_error")
        self.assertIn(
            "simulated uninstall removal failure",
            result["delegate_cli"]["error"],
        )
        self.assertTrue(link.is_symlink())

        self._install()

        def failing_current_unlink(path, *args, **kwargs):
            if path == self.current:
                raise PermissionError("simulated current removal failure")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", failing_current_unlink):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["current"]["status"], "removal_error")
        self.assertIn(
            "simulated current removal failure",
            result["current"]["error"],
        )
        self.assertTrue(self.current.is_symlink())


    def test_state_created_on_fresh_install_is_strict_and_consistent(self):
        state_path = self.data_root / "state.json"
        real_replace = os.replace
        publications = []

        def record_replace(src, dst):
            if Path(dst) == state_path:
                publications.append((Path(src), Path(dst)))
            return real_replace(src, dst)

        with patch("os.replace", side_effect=record_replace):
            result = self._install()

        self.assertEqual(result["state"]["status"], "created")
        self.assertEqual(result["state"]["active_commit"], self.sha1)
        self.assertIsNone(result["state"]["previous_commit"])
        self.assertEqual(
            json.loads(state_path.read_text(encoding="utf-8")),
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": None,
            },
        )
        self.assertFalse(state_path.is_symlink())
        self.assertEqual(len(publications), 1)
        source, destination = publications[0]
        self.assertEqual(destination, state_path)
        self.assertEqual(source.parent, self.data_root)
        self.assertTrue(source.name.startswith(".state.json.tmp-"))
        self.assertFalse(os.path.lexists(source))

        status = self._status()
        self.assertEqual(status["state"]["status"], "valid")
        self.assertTrue(status["state"]["valid"])
        self.assertTrue(status["state"]["consistent"])
        self.assertEqual(status["state"]["active_commit"], self.sha1)
        self.assertIsNone(status["state"]["previous_commit"])
        self.assertFalse(status["state"]["previous_commit_available"])
        self.assertEqual(
            status["state"]["rollback_target"]["status"], "not_recorded"
        )

    def test_legacy_link_migration_creates_state_without_history(self):
        paths = self._make_legacy_links()
        result = self._install()
        self.assertEqual(result["state"]["status"], "created")
        self.assertEqual(
            json.loads((self.data_root / "state.json").read_text(encoding="utf-8")),
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": None,
            },
        )
        for key, rel in self.LINK_RELS.items():
            self.assertEqual(
                os.readlink(paths[key]),
                str(self.data_root / "current" / rel),
            )

    def test_state_schema_validation_rejects_malformed_and_duplicate_state(self):
        invalid_payloads = [
            (
                '{"schema_version": 1, "active_commit": "%s", '
                '"active_commit": "%s", "previous_commit": null}'
                % (self.sha1, self.sha1)
            ),
            json.dumps(
                {
                    "schema_version": 2,
                    "active_commit": self.sha1,
                    "previous_commit": None,
                }
            ),
            json.dumps(
                {
                    "schema_version": "1",
                    "active_commit": self.sha1,
                    "previous_commit": None,
                }
            ),
            json.dumps(
                {
                    "schema_version": True,
                    "active_commit": self.sha1,
                    "previous_commit": None,
                }
            ),
            json.dumps(
                {
                    "schema_version": 1,
                    "active_commit": self.sha1,
                    "previous_commit": None,
                    "extra": 1,
                }
            ),
            json.dumps(
                {"schema_version": 1, "active_commit": self.sha1}
            ),
            json.dumps(
                {
                    "schema_version": 1,
                    "active_commit": "abc",
                    "previous_commit": None,
                }
            ),
            json.dumps(
                {
                    "schema_version": 1,
                    "active_commit": self.sha1.upper(),
                    "previous_commit": None,
                }
            ),
            json.dumps(
                {
                    "schema_version": 1,
                    "active_commit": 123,
                    "previous_commit": None,
                }
            ),
            json.dumps(
                {
                    "schema_version": 1,
                    "active_commit": self.sha1,
                    "previous_commit": "xyz",
                }
            ),
            json.dumps(
                {
                    "schema_version": 1,
                    "active_commit": self.sha1,
                    "previous_commit": 123,
                }
            ),
            json.dumps([]),
            "{",
        ]
        for index, payload in enumerate(invalid_payloads):
            with self.subTest(index=index, payload=payload):
                case_home = self.root / f"invalid-state-{index}"
                case_home.mkdir()
                case_data = (
                    case_home / ".local" / "share" / "superpowers-hybrid"
                )
                self._write_state_file(payload, data_root=case_data)
                before = snapshot_tree(case_home)
                with self.assertRaises(self.mod.ReleaseError):
                    self.mod.install_all(
                        home=case_home,
                        repo_root=self.repo,
                        skip_agy_plugin=True,
                    )
                self.assertEqual(snapshot_tree(case_home), before)
                status = self.mod.check_status(
                    home=case_home,
                    repo_root=self.repo,
                    skip_agy_plugin=True,
                )
                self.assertEqual(status["state"]["status"], "invalid")
                self.assertFalse(status["state"]["valid"])
                self.assertIn("error", status["state"])

    def test_state_rejects_foreign_nonregular_and_symlink_files(self):
        case_home = self.root / "foreign-dir-home"
        case_home.mkdir()
        data_root = case_home / ".local" / "share" / "superpowers-hybrid"
        (data_root / "state.json").mkdir(parents=True)
        before = snapshot_tree(case_home)
        with self.assertRaisesRegex(self.mod.ReleaseError, "regular file"):
            self.mod.install_all(
                home=case_home, repo_root=self.repo, skip_agy_plugin=True
            )
        self.assertEqual(snapshot_tree(case_home), before)

        case_home = self.root / "foreign-symlink-home"
        case_home.mkdir()
        data_root = case_home / ".local" / "share" / "superpowers-hybrid"
        data_root.mkdir(parents=True)
        external = self.root / "external-state.json"
        external.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "active_commit": self.sha1,
                    "previous_commit": None,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        state_path = data_root / "state.json"
        state_path.symlink_to(external)
        before = snapshot_tree(case_home)
        with self.assertRaisesRegex(self.mod.ReleaseError, "symlink"):
            self.mod.install_all(
                home=case_home, repo_root=self.repo, skip_agy_plugin=True
            )
        self.assertEqual(snapshot_tree(case_home), before)
        self.assertTrue(state_path.is_symlink())
        self.assertEqual(os.readlink(state_path), str(external))
        status = self.mod.check_status(
            home=case_home, repo_root=self.repo, skip_agy_plugin=True
        )
        self.assertEqual(status["state"]["status"], "invalid")
        self.assertIn("symlink", status["state"]["error"])

        case_home = self.root / "foreign-fifo-home"
        case_home.mkdir()
        data_root = case_home / ".local" / "share" / "superpowers-hybrid"
        data_root.mkdir(parents=True)
        fifo = data_root / "state.json"
        os.mkfifo(fifo)
        before = snapshot_tree(case_home)
        with self.assertRaisesRegex(self.mod.ReleaseError, "regular file"):
            self.mod.install_all(
                home=case_home, repo_root=self.repo, skip_agy_plugin=True
            )
        self.assertEqual(snapshot_tree(case_home), before)

    def test_state_inspection_errors_are_distinct_and_fail_closed(self):
        self._install()
        state_path = self.data_root / "state.json"
        real_lstat = Path.lstat
        real_read_bytes = Path.read_bytes

        def failing_lstat(path):
            if path == state_path:
                raise PermissionError("simulated state lstat failure")
            return real_lstat(path)

        before = snapshot_tree(self.home)
        with patch.object(Path, "lstat", failing_lstat):
            status = self._status()
            self.assertEqual(status["state"]["status"], "inspection_error")
            self.assertFalse(status["state"]["valid"])
            self.assertIn(
                "simulated state lstat failure", status["state"]["error"]
            )

            with self.assertRaisesRegex(
                self.mod.ReleaseError, "simulated state lstat failure"
            ):
                self._install()
        self.assertEqual(snapshot_tree(self.home), before)

        def failing_read_bytes(path):
            if path == state_path:
                raise PermissionError("simulated state read failure")
            return real_read_bytes(path)

        with patch.object(Path, "read_bytes", failing_read_bytes):
            status = self._status()
            self.assertEqual(status["state"]["status"], "inspection_error")
            self.assertIn("simulated state read failure", status["state"]["error"])

        before = snapshot_tree(self.home)
        with patch.object(Path, "lstat", failing_lstat):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"]["status"], "inspection_error")
        self.assertIn("simulated state lstat failure", result["state"]["error"])
        self.assertEqual(snapshot_tree(self.home), before)

    def test_state_publication_failure_preserves_old_state_and_cleans_temp(self):
        self._install()
        state_path = self.data_root / "state.json"
        replacement = {
            "schema_version": 1,
            "active_commit": "1" * 40,
            "previous_commit": self.sha1,
        }
        before = snapshot_tree(self.home)
        real_replace = os.replace

        def failing_replace(src, dst):
            if Path(dst) == state_path:
                raise OSError("simulated state publication failure")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=failing_replace):
            with self.assertRaisesRegex(
                OSError, "simulated state publication failure"
            ):
                self.mod._publish_state(state_path, replacement)
        self.assertEqual(snapshot_tree(self.home), before)
        leftovers = [
            path.name
            for path in self.data_root.iterdir()
            if path.name.startswith(".state.json.tmp-")
        ]
        self.assertEqual(leftovers, [])

    def test_state_publication_cleanup_failure_is_reported(self):
        self._install()
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        replacement = {
            "schema_version": 1,
            "active_commit": "1" * 40,
            "previous_commit": self.sha1,
        }
        real_replace = os.replace
        real_unlink = Path.unlink

        def failing_replace(src, dst):
            if Path(dst) == state_path:
                raise OSError("simulated state publication failure")
            return real_replace(src, dst)

        def failing_temp_unlink(path, *args, **kwargs):
            if path.parent == self.data_root and path.name.startswith(
                ".state.json.tmp-"
            ):
                raise OSError("simulated state temp cleanup failure")
            return real_unlink(path, *args, **kwargs)

        with patch("os.replace", side_effect=failing_replace), patch.object(
            Path, "unlink", failing_temp_unlink
        ):
            with self.assertRaises(self.mod.ReleaseError) as ctx:
                self.mod._publish_state(state_path, replacement)
        message = str(ctx.exception)
        self.assertIn("simulated state publication failure", message)
        self.assertIn("cleanup failed", message)
        self.assertIn("simulated state temp cleanup failure", message)
        self.assertEqual(state_path.read_bytes(), state_before)

    def test_adoption_of_valid_stable_installation_without_state(self):
        self._install()
        state_path = self.data_root / "state.json"
        state_path.unlink()
        status = self._status()
        self.assertEqual(status["state"]["status"], "absent")
        self.assertFalse(status["state"]["valid"])
        self.assertEqual(os.readlink(self.current), f"releases/{self.sha1}")

        result = self._install()
        self.assertEqual(result["state"]["status"], "adopted")
        self.assertEqual(result["state"]["active_commit"], self.sha1)
        self.assertIsNone(result["state"]["previous_commit"])
        self.assertTrue(result["local_changed"])
        self.assertEqual(
            json.loads(state_path.read_text(encoding="utf-8")),
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": None,
            },
        )
        self.assertEqual(result["current"]["status"], "unchanged")
        for key in self.LINK_RELS:
            self.assertEqual(result[key]["status"], "unchanged")

    def test_adoption_without_state_refuses_foreign_managed_link(self):
        self._install()
        (self.data_root / "state.json").unlink()
        paths = self._managed_paths()
        foreign = self.root / "foreign-cli"
        foreign.write_text("foreign\n", encoding="utf-8")
        paths["delegate_cli"].unlink()
        paths["delegate_cli"].symlink_to(foreign)
        before = snapshot_tree(self.home)

        with self.assertRaises(FileExistsError):
            self._install()
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertFalse(os.path.lexists(self.data_root / "state.json"))

    def test_same_release_reinstall_and_repair_preserve_state_history(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self._write_state_file(
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": sha2,
            }
        )

        second = self._install(commit=self.sha1)
        self.assertEqual(second["release"]["commit"], self.sha1)
        self.assertEqual(second["state"]["status"], "unchanged")
        self.assertEqual(second["state"]["active_commit"], self.sha1)
        self.assertEqual(second["state"]["previous_commit"], sha2)
        self.assertEqual(
            json.loads(state_path.read_text(encoding="utf-8")),
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": sha2,
            },
        )

        shutil.rmtree(self.data_root / "releases" / self.sha1)
        (self.data_root / "releases" / f"{self.sha1}.json").unlink()
        repaired = self._install(commit=self.sha1)
        self.assertFalse(repaired["release"]["reused"])
        self.assertEqual(repaired["state"]["status"], "unchanged")
        self.assertEqual(repaired["state"]["active_commit"], self.sha1)
        self.assertEqual(repaired["state"]["previous_commit"], sha2)
        self.assertEqual(
            json.loads(state_path.read_text(encoding="utf-8"))["previous_commit"],
            sha2,
        )
        self.mod.validate_release(
            self.data_root / "releases" / self.sha1,
            self.data_root / "releases" / f"{self.sha1}.json",
            expected_commit=self.sha1,
        )

    def test_corrupt_divergent_and_orphaned_state_refuses_install_without_mutation(self):
        self._install()
        state_path = self.data_root / "state.json"
        state_path.write_text("{not json\n", encoding="utf-8")
        before = snapshot_tree(self.home)
        with self.assertRaisesRegex(self.mod.ReleaseError, "invalid"):
            self._install()
        self.assertEqual(snapshot_tree(self.home), before)

        self._write_state_file(
            {
                "schema_version": 1,
                "active_commit": "2" * 40,
                "previous_commit": None,
            }
        )
        before = snapshot_tree(self.home)
        with self.assertRaisesRegex(self.mod.ReleaseError, "inconsistent"):
            self._install()
        self.assertEqual(snapshot_tree(self.home), before)

        orphan_home = self.root / "orphan-home"
        orphan_home.mkdir()
        orphan_data = orphan_home / ".local" / "share" / "superpowers-hybrid"
        self._write_state_file(
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": None,
            },
            data_root=orphan_data,
        )
        before = snapshot_tree(orphan_home)
        with self.assertRaisesRegex(self.mod.ReleaseError, "orphaned"):
            self.mod.install_all(
                home=orphan_home, repo_root=self.repo, skip_agy_plugin=True
            )
        self.assertEqual(snapshot_tree(orphan_home), before)

    def test_install_recovery_after_state_publication_failure(self):
        state_path = self.data_root / "state.json"
        real_replace = os.replace

        def failing_replace(src, dst):
            if Path(dst) == state_path:
                raise OSError("simulated state publication failure")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=failing_replace):
            with self.assertRaisesRegex(
                OSError, "simulated state publication failure"
            ):
                self._install(init_config=True)
        self.assertFalse(os.path.lexists(self.current))
        for link in self._managed_paths().values():
            self.assertFalse(os.path.lexists(link))
        config_dir = self.home / ".config" / "superpowers-hybrid"
        self.assertFalse(os.path.lexists(config_dir / "config.json"))
        self.assertFalse(os.path.lexists(config_dir))
        self.assertFalse(os.path.lexists(state_path))

        paths = self._make_legacy_links()
        original_targets = {
            key: os.readlink(paths[key]) for key in self.LINK_RELS
        }
        with patch("os.replace", side_effect=failing_replace):
            with self.assertRaisesRegex(
                OSError, "simulated state publication failure"
            ):
                self._install(init_config=True)
        self.assertFalse(os.path.lexists(self.current))
        for key in self.LINK_RELS:
            self.assertEqual(os.readlink(paths[key]), original_targets[key])
        self.assertFalse(os.path.lexists(state_path))

    def test_status_without_git_is_read_only_and_reports_rollback_target(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        self.mod.materialize_release(
            repo_root=self.repo, data_root=self.data_root, commit=sha2
        )
        self._write_state_file(
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": sha2,
            }
        )
        shutil.rmtree(self.repo)
        before = snapshot_tree(self.home)

        status = self._status(repo_root=self.repo)
        self.assertEqual(status["state"]["status"], "valid")
        self.assertTrue(status["state"]["consistent"])
        self.assertEqual(status["state"]["active_commit"], self.sha1)
        self.assertEqual(status["state"]["previous_commit"], sha2)
        self.assertTrue(status["state"]["previous_commit_available"])
        self.assertEqual(status["state"]["rollback_target"]["status"], "available")
        self.assertTrue(status["state"]["rollback_target"]["valid"])
        self.assertEqual(status["state"]["rollback_target"]["commit"], sha2)
        self.assertEqual(snapshot_tree(self.home), before)

        shutil.rmtree(self.data_root / "releases" / sha2)
        before = snapshot_tree(self.home)
        missing_release = self._status(repo_root=self.repo)
        self.assertEqual(missing_release["state"]["status"], "valid")
        self.assertEqual(missing_release["state"]["previous_commit"], sha2)
        self.assertFalse(missing_release["state"]["previous_commit_available"])
        self.assertEqual(
            missing_release["state"]["rollback_target"]["status"], "unavailable"
        )
        self.assertEqual(snapshot_tree(self.home), before)

        (self.data_root / "releases" / f"{sha2}.json").unlink()
        before = snapshot_tree(self.home)
        unavailable = self._status(repo_root=self.repo)
        self.assertEqual(unavailable["state"]["previous_commit"], sha2)
        self.assertEqual(
            unavailable["state"]["rollback_target"]["status"], "unavailable"
        )
        self.assertFalse(unavailable["state"]["previous_commit_available"])
        self.assertEqual(snapshot_tree(self.home), before)

    def test_status_reports_absent_invalid_and_divergent_state_without_repair(self):
        status = self._status()
        self.assertEqual(status["state"]["status"], "absent")
        self.assertFalse(status["state"]["valid"])
        self.assertFalse(status["state"]["consistent"])

        self._install()
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        self.current.unlink()
        before = snapshot_tree(self.home)
        divergent = self._status()
        self.assertEqual(divergent["state"]["status"], "divergent")
        self.assertTrue(divergent["state"]["valid"])
        self.assertFalse(divergent["state"]["consistent"])
        self.assertEqual(divergent["state"]["divergence"], "current_absent")
        self.assertEqual(divergent["state"]["active_commit"], self.sha1)
        self.assertEqual(snapshot_tree(self.home), before)

        state_path.write_text("{not json\n", encoding="utf-8")
        before = snapshot_tree(self.home)
        corrupt = self._status()
        self.assertEqual(corrupt["state"]["status"], "invalid")
        self.assertFalse(corrupt["state"]["valid"])
        self.assertIn("error", corrupt["state"])
        self.assertEqual(snapshot_tree(self.home), before)

        state_path.unlink()
        external = self.root / "status-external-state.json"
        external.write_text(state_before.decode("utf-8"), encoding="utf-8")
        state_path.symlink_to(external)
        before = snapshot_tree(self.home)
        symlinked = self._status()
        self.assertEqual(symlinked["state"]["status"], "invalid")
        self.assertIn("symlink", symlinked["state"]["error"])
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertTrue(state_path.is_symlink())

    def test_uninstall_failed_link_preserves_current_and_state(self):
        self._install()
        state_path = self.data_root / "state.json"
        paths = self._managed_paths()
        state_before = state_path.read_bytes()
        current_target = os.readlink(self.current)
        real_unlink = Path.unlink

        def failing_unlink(path, *args, **kwargs):
            if path == paths["delegate_cli"]:
                raise PermissionError("simulated uninstall link removal failure")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", failing_unlink):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["delegate_cli"]["status"], "removal_error")
        self.assertIn(
            "simulated uninstall link removal failure",
            result["delegate_cli"]["error"],
        )
        self.assertEqual(result["current"]["status"], "preserved")
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertEqual(os.readlink(self.current), current_target)
        self.assertEqual(state_path.read_bytes(), state_before)

        self._install()
        paths = self._managed_paths()
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == paths["delegate_chain"]:
                raise PermissionError("simulated uninstall link inspection failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["delegate_chain"]["status"], "inspection_error")
        self.assertEqual(result["current"]["status"], "preserved")
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertTrue(self.current.is_symlink())
        self.assertEqual(os.readlink(self.current), current_target)
        self.assertTrue(state_path.is_file())

    def test_uninstall_preflight_preserves_invalid_or_foreign_state(self):
        self._install()
        state_path = self.data_root / "state.json"
        valid_bytes = state_path.read_bytes()
        state_path.write_text("{not json\n", encoding="utf-8")
        before = snapshot_tree(self.home)

        result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"]["status"], "invalid")
        self.assertEqual(result["current"]["status"], "not_attempted")
        for key in self.LINK_RELS:
            self.assertEqual(result[key]["status"], "not_attempted")
        self.assertEqual(snapshot_tree(self.home), before)

        state_path.write_bytes(valid_bytes)
        external = self.root / "uninstall-external-state.json"
        external.write_bytes(valid_bytes)
        state_path.unlink()
        state_path.symlink_to(external)
        before = snapshot_tree(self.home)
        result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"]["status"], "invalid")
        self.assertIn("symlink", result["state"]["error"])
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertTrue(state_path.is_symlink())

    def test_uninstall_refuses_divergent_state_without_mutation(self):
        self._install()
        self._write_state_file(
            {
                "schema_version": 1,
                "active_commit": "2" * 40,
                "previous_commit": None,
            }
        )
        before = snapshot_tree(self.home)

        result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"]["status"], "divergent")
        self.assertEqual(result["state"]["divergence"], "commit_mismatch")
        self.assertEqual(result["current"]["status"], "not_attempted")
        for key in self.LINK_RELS:
            self.assertEqual(result[key]["status"], "not_attempted")
        self.assertEqual(result["config"]["status"], "preserved")
        self.assertEqual(snapshot_tree(self.home), before)

    def test_uninstall_refuses_orphaned_state_without_mutation(self):
        self._install()
        self.current.unlink()
        before = snapshot_tree(self.home)

        result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"]["status"], "divergent")
        self.assertEqual(result["state"]["divergence"], "current_absent")
        self.assertIn("orphaned", result["state"]["error"])
        self.assertEqual(result["current"]["status"], "not_attempted")
        for key in self.LINK_RELS:
            self.assertEqual(result[key]["status"], "not_attempted")
        self.assertEqual(result["config"]["status"], "preserved")
        self.assertEqual(snapshot_tree(self.home), before)

    def test_uninstall_dry_run_reports_same_preflight_refusal_without_mutation(self):
        self._install()
        self._write_state_file(
            {
                "schema_version": 1,
                "active_commit": "2" * 40,
                "previous_commit": None,
            }
        )
        before = snapshot_tree(self.home)

        dry_run = self._uninstall(dry_run=True)
        real = self._uninstall()
        self.assertFalse(dry_run["ok"])
        self.assertFalse(real["ok"])
        self.assertEqual(dry_run, real)
        self.assertEqual(dry_run["state"]["status"], "divergent")
        self.assertEqual(snapshot_tree(self.home), before)

    def test_uninstall_with_absent_state_remains_compatible(self):
        self._install()
        state_path = self.data_root / "state.json"
        state_path.unlink()

        result = self._uninstall()
        self.assertTrue(result["ok"])
        self.assertEqual(result["current"]["status"], "removed")
        self.assertEqual(result["state"]["status"], "absent")
        for key in self.LINK_RELS:
            self.assertEqual(result[key]["status"], "removed")
        self.assertFalse(os.path.lexists(self.current))
        self.assertFalse(os.path.lexists(state_path))

    def test_uninstall_current_removal_failure_preserves_state(self):
        self._install()
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        current_target = os.readlink(self.current)
        real_unlink = Path.unlink

        def failing_current_unlink(path, *args, **kwargs):
            if path == self.current:
                raise PermissionError("simulated current removal failure")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", failing_current_unlink):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["current"]["status"], "removal_error")
        self.assertIn("simulated current removal failure", result["current"]["error"])
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertTrue(state_path.is_file())
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), current_target)

    def test_uninstall_state_removal_failure_restores_exact_current_target(self):
        self._install()
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        original_target = os.readlink(self.current)
        self.assertFalse(os.path.isabs(original_target))
        real_unlink = Path.unlink

        def failing_state_unlink(path, *args, **kwargs):
            if path == state_path:
                raise PermissionError("simulated state removal failure")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", failing_state_unlink):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"]["status"], "removal_error")
        self.assertIn("simulated state removal failure", result["state"]["error"])
        self.assertEqual(result["current"]["status"], "restored")
        self.assertEqual(result["current"]["target"], original_target)
        self.assertTrue(self.current.is_symlink())
        self.assertEqual(os.readlink(self.current), original_target)
        self.assertEqual(state_path.read_bytes(), state_before)

    def test_uninstall_restoration_failure_reports_original_and_incomplete_recovery(self):
        self._install()
        state_path = self.data_root / "state.json"
        real_unlink = Path.unlink
        real_publish = self.mod._publish_symlink

        def failing_state_unlink(path, *args, **kwargs):
            if path == state_path:
                raise PermissionError("simulated state removal failure")
            return real_unlink(path, *args, **kwargs)

        def failing_restoration_publish(path, target):
            if path == self.current:
                raise OSError("simulated current restoration failure")
            return real_publish(path, target)

        with patch.object(Path, "unlink", failing_state_unlink), patch.object(
            self.mod, "_publish_symlink", failing_restoration_publish
        ):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"]["status"], "removal_error")
        self.assertIn("simulated state removal failure", result["state"]["error"])
        self.assertEqual(result["current"]["status"], "restoration_error")
        self.assertIn(
            "simulated current restoration failure", result["current"]["error"]
        )
        self.assertFalse(os.path.lexists(self.current))
        self.assertTrue(state_path.is_file())

    def test_uninstall_restoration_refuses_to_overwrite_foreign_replacement(self):
        self._install()
        state_path = self.data_root / "state.json"
        real_unlink = Path.unlink

        def failing_state_unlink(path, *args, **kwargs):
            if path == state_path:
                self.current.symlink_to("releases/foreign")
                raise PermissionError("simulated state removal failure")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", failing_state_unlink):
            result = self._uninstall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"]["status"], "removal_error")
        self.assertIn("simulated state removal failure", result["state"]["error"])
        self.assertEqual(result["current"]["status"], "restoration_error")
        self.assertIn("Refusing to overwrite", result["current"]["error"])
        self.assertTrue(self.current.is_symlink())
        self.assertEqual(os.readlink(self.current), "releases/foreign")

    def test_status_rollback_target_missing_release_or_manifest_is_unavailable(self):
        _previous, release_dir, manifest_path = self._install_with_previous_release()
        manifest_bytes = manifest_path.read_bytes()

        manifest_path.unlink()
        before = snapshot_tree(self.home)
        missing_manifest = self._status()
        self.assertEqual(missing_manifest["state"]["status"], "valid")
        self.assertFalse(missing_manifest["state"]["previous_commit_available"])
        self.assertEqual(
            missing_manifest["state"]["rollback_target"]["status"], "unavailable"
        )
        self.assertEqual(snapshot_tree(self.home), before)

        manifest_path.write_bytes(manifest_bytes)
        shutil.rmtree(release_dir)
        before = snapshot_tree(self.home)
        missing_release = self._status()
        self.assertEqual(
            missing_release["state"]["rollback_target"]["status"], "unavailable"
        )
        self.assertFalse(missing_release["state"]["previous_commit_available"])
        self.assertEqual(snapshot_tree(self.home), before)

    def test_status_rollback_target_proven_corruption_is_invalid(self):
        _previous, release_dir, _manifest_path = self._install_with_previous_release()
        (release_dir / "README.txt").write_text("corrupt\n", encoding="utf-8")
        before = snapshot_tree(self.home)

        status = self._status()
        rollback = status["state"]["rollback_target"]
        self.assertEqual(rollback["status"], "invalid")
        self.assertFalse(rollback["valid"])
        self.assertIn("modified content", rollback["error"])
        self.assertFalse(status["state"]["previous_commit_available"])
        self.assertEqual(snapshot_tree(self.home), before)

    def test_status_rollback_target_inspection_errors_are_distinct(self):
        _previous, release_dir, manifest_path = self._install_with_previous_release()
        target = release_dir / "README.txt"
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == target:
                raise PermissionError("simulated rollback inspection failure")
            return real_lstat(path)

        before = snapshot_tree(self.home)
        with patch.object(Path, "lstat", failing_lstat):
            inspected = self._status()
        rollback = inspected["state"]["rollback_target"]
        self.assertEqual(rollback["status"], "inspection_error")
        self.assertFalse(rollback["valid"])
        self.assertIn("simulated rollback inspection failure", rollback["error"])
        self.assertEqual(snapshot_tree(self.home), before)

        real_read_text = Path.read_text

        def failing_read_text(path, *args, **kwargs):
            if path == manifest_path:
                raise PermissionError("simulated manifest read failure")
            return real_read_text(path, *args, **kwargs)

        before = snapshot_tree(self.home)
        with patch.object(Path, "read_text", failing_read_text):
            unreadable = self._status()
        rollback = unreadable["state"]["rollback_target"]
        self.assertEqual(rollback["status"], "inspection_error")
        self.assertIn("simulated manifest read failure", rollback["error"])
        self.assertEqual(snapshot_tree(self.home), before)

    def test_status_rollback_target_valid_release_is_available(self):
        previous, _release_dir, _manifest_path = self._install_with_previous_release()
        before = snapshot_tree(self.home)

        status = self._status()
        rollback = status["state"]["rollback_target"]
        self.assertEqual(rollback["status"], "available")
        self.assertTrue(rollback["valid"])
        self.assertEqual(rollback["commit"], previous)
        self.assertTrue(status["state"]["previous_commit_available"])
        self.assertEqual(snapshot_tree(self.home), before)

    def test_config_creation_is_exclusive_and_preserves_existing_race_path(self):
        config_path = self.home / ".config" / "superpowers-hybrid" / "config.json"
        real_open = os.open
        recorded = []

        def recording_open(path, flags, *args, **kwargs):
            if Path(path) == config_path:
                recorded.append(flags)
            return real_open(path, flags, *args, **kwargs)

        with patch("os.open", side_effect=recording_open):
            result = self._install(init_config=True)
        self.assertEqual(result["config"]["status"], "created")
        self.assertEqual(len(recorded), 1)
        self.assertTrue(recorded[0] & os.O_CREAT)
        self.assertTrue(recorded[0] & os.O_EXCL)
        self.assertTrue(config_path.is_file())

        other_home = self.root / "race-home"
        other_home.mkdir()
        race_config = (
            other_home / ".config" / "superpowers-hybrid" / "config.json"
        )
        state = {"injected": False}

        def racing_open(path, flags, *args, **kwargs):
            if (
                Path(path) == race_config
                and not state["injected"]
                and flags & os.O_EXCL
            ):
                state["injected"] = True
                fd = real_open(
                    path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644
                )
                os.write(fd, b'{"enabled": false}\n')
                os.close(fd)
                raise FileExistsError("simulated existing configuration path")
            return real_open(path, flags, *args, **kwargs)

        with patch("os.open", side_effect=racing_open):
            raced = self.mod.install_all(
                home=other_home,
                repo_root=self.repo,
                skip_agy_plugin=True,
                init_config=True,
            )
        self.assertTrue(state["injected"])
        self.assertEqual(raced["config"]["status"], "preserved_existing")
        self.assertEqual(
            race_config.read_text(encoding="utf-8"), '{"enabled": false}\n'
        )

    def test_upgrade_from_head_transitions_state_and_retains_old_releases(self):
        self._install(init_config=True)
        config_path = self.home / ".config" / "superpowers-hybrid" / "config.json"
        config_path.write_text('{"enabled": false}\n', encoding="utf-8")
        unrelated = self.root / "unrelated.txt"
        unrelated.write_text("keep\n", encoding="utf-8")
        paths = self._managed_paths()
        link_targets = {key: os.readlink(path) for key, path in paths.items()}
        old_manifest = (
            self.data_root / "releases" / f"{self.sha1}.json"
        ).read_bytes()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")

        result = self._upgrade()

        self.assertTrue(result["ok"])
        self.assertFalse(result["no_op"])
        self.assertEqual(result["state"]["status"], "updated")
        self.assertEqual(result["state"]["active_commit"], sha2)
        self.assertEqual(result["state"]["previous_commit"], self.sha1)
        self.assertEqual(result["current"]["target"], f"releases/{sha2}")
        self.assertEqual(result["current"]["status"], "linked")
        self.assertEqual(result["release"]["commit"], sha2)
        self.assertEqual(result["release"]["status"], "valid")
        self.assertEqual(result["antigravity_plugin"]["status"], "skipped_by_flag")
        self.assertEqual(
            result["antigravity_plugin"]["reason"], "skipped_by_flag"
        )
        self.assertTrue(result["antigravity_skipped"])
        self.assertEqual(
            json.loads((self.data_root / "state.json").read_text(encoding="utf-8")),
            {
                "schema_version": 1,
                "active_commit": sha2,
                "previous_commit": self.sha1,
            },
        )
        self.assertEqual(os.readlink(self.current), f"releases/{sha2}")
        for key, path in paths.items():
            self.assertEqual(os.readlink(path), link_targets[key])
            self.assertEqual(result[key]["status"], "unchanged")
        self.assertEqual(
            config_path.read_text(encoding="utf-8"), '{"enabled": false}\n'
        )
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep\n")
        self.assertTrue((self.data_root / "releases" / self.sha1).is_dir())
        self.assertEqual(
            (self.data_root / "releases" / f"{self.sha1}.json").read_bytes(),
            old_manifest,
        )
        self.assertTrue((self.data_root / "releases" / sha2).is_dir())
        self.assertTrue((self.data_root / "releases" / f"{sha2}.json").is_file())
        self.assertIn("v2", (self.data_root / "releases" / sha2 / "README.txt").read_text(encoding="utf-8"))

    def test_upgrade_explicit_commit_and_dirty_checkout_content_excluded(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        (self.repo / "README.txt").write_text("dirty\n", encoding="utf-8")
        (self.repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = self._upgrade(commit=sha2.upper())

        self.assertTrue(result["ok"])
        self.assertEqual(result["state"]["active_commit"], sha2)
        self.assertEqual(result["state"]["previous_commit"], self.sha1)
        self.assertTrue(
            any("dirty" in str(item.message).lower() for item in caught),
            [str(item.message) for item in caught],
        )
        release_dir = self.data_root / "releases" / sha2
        self.assertEqual((release_dir / "README.txt").read_text(encoding="utf-8"), "v2\n")
        self.assertFalse((release_dir / "untracked.txt").exists())
        self.assertTrue(result["release"]["materialized"])
        self.assertFalse(result["release"]["reused"])

    def test_upgrade_reuses_existing_validated_release(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        self.mod.materialize_release(
            repo_root=self.repo, data_root=self.data_root, commit=sha2
        )
        before = snapshot_tree(self.data_root / "releases")

        result = self._upgrade()

        self.assertTrue(result["ok"])
        self.assertTrue(result["release"]["reused"])
        self.assertEqual(result["release"]["status"], "valid")
        self.assertEqual(result["state"]["active_commit"], sha2)
        self.assertEqual(result["state"]["previous_commit"], self.sha1)
        self.assertEqual(snapshot_tree(self.data_root / "releases"), before)

    def test_upgrade_and_rollback_noop_preserve_exact_history(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        self._upgrade()
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        before = snapshot_tree(self.home)

        noop_upgrade = self._upgrade()

        self.assertTrue(noop_upgrade["ok"])
        self.assertTrue(noop_upgrade["no_op"])
        self.assertEqual(noop_upgrade["state"]["status"], "unchanged")
        self.assertEqual(noop_upgrade["state"]["active_commit"], sha2)
        self.assertEqual(noop_upgrade["state"]["previous_commit"], self.sha1)
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(snapshot_tree(self.home), before)

        rolled = self._rollback()
        self.assertTrue(rolled["ok"])
        self.assertEqual(rolled["state"]["active_commit"], self.sha1)
        self.assertEqual(rolled["state"]["previous_commit"], sha2)
        state_before = state_path.read_bytes()
        before = snapshot_tree(self.home)

        noop_rollback = self._rollback(commit=self.sha1)

        self.assertTrue(noop_rollback["ok"])
        self.assertTrue(noop_rollback["no_op"])
        self.assertEqual(noop_rollback["state"]["status"], "unchanged")
        self.assertEqual(noop_rollback["state"]["active_commit"], self.sha1)
        self.assertEqual(noop_rollback["state"]["previous_commit"], sha2)
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(snapshot_tree(self.home), before)

    def test_upgrade_and_rollback_history_transitions(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        b = self._upgrade()
        self.assertEqual((b["state"]["active_commit"], b["state"]["previous_commit"]), (sha2, self.sha1))
        sha3 = self._write_and_commit("README.txt", "v3\n", "third")
        c = self._upgrade()
        self.assertEqual((c["state"]["active_commit"], c["state"]["previous_commit"]), (sha3, sha2))
        self.assertEqual(os.readlink(self.current), f"releases/{sha3}")

        rb1 = self._rollback()
        self.assertTrue(rb1["ok"])
        self.assertEqual((rb1["state"]["active_commit"], rb1["state"]["previous_commit"]), (sha2, sha3))
        self.assertEqual(os.readlink(self.current), f"releases/{sha2}")

        rb2 = self._rollback()
        self.assertTrue(rb2["ok"])
        self.assertEqual((rb2["state"]["active_commit"], rb2["state"]["previous_commit"]), (sha3, sha2))
        self.assertEqual(os.readlink(self.current), f"releases/{sha3}")

        explicit = self._rollback(commit=self.sha1)
        self.assertTrue(explicit["ok"])
        self.assertEqual(
            (explicit["state"]["active_commit"], explicit["state"]["previous_commit"]),
            (self.sha1, sha3),
        )
        self.assertEqual(os.readlink(self.current), f"releases/{self.sha1}")
        for commit in (self.sha1, sha2, sha3):
            self.assertTrue((self.data_root / "releases" / commit).is_dir())
            self.assertTrue((self.data_root / "releases" / f"{commit}.json").is_file())

    def test_rollback_works_without_git_or_checkout(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        self._upgrade()
        shutil.rmtree(self.repo)

        with patch.object(
            self.mod.subprocess,
            "run",
            side_effect=AssertionError("rollback must not invoke Git"),
        ):
            result = self._rollback(repo_root=self.repo)

        self.assertTrue(result["ok"])
        self.assertEqual(result["state"]["active_commit"], self.sha1)
        self.assertEqual(result["state"]["previous_commit"], sha2)
        self.assertEqual(os.readlink(self.current), f"releases/{self.sha1}")

    def test_default_rollback_without_previous_commit_is_refused(self):
        self._install()
        before = snapshot_tree(self.home)

        result = self._rollback()
        dry_run = self._rollback(dry_run=True)

        for entry in (result, dry_run):
            self.assertFalse(entry["ok"])
            self.assertEqual(entry["target"]["status"], "not_recorded")
            self.assertEqual(entry["target"]["reason"], "no_previous_commit")
            self.assertIn("previous commit", entry["error"])
            self.assertEqual(entry["state"]["active_commit"], self.sha1)
            self.assertIsNone(entry["state"]["previous_commit"])
        self.assertEqual(snapshot_tree(self.home), before)

    def test_rollback_refuses_unavailable_invalid_and_uninspectable_targets(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        self._upgrade()
        release_dir = self.data_root / "releases" / self.sha1
        manifest_path = self.data_root / "releases" / f"{self.sha1}.json"
        manifest_bytes = manifest_path.read_bytes()
        backup = self.root / "backup-release-a"
        shutil.copytree(release_dir, backup)

        def restore_target():
            if os.path.lexists(release_dir):
                shutil.rmtree(release_dir)
            shutil.copytree(backup, release_dir)
            manifest_path.write_bytes(manifest_bytes)

        manifest_path.unlink()
        before = snapshot_tree(self.home)
        missing_manifest = self._rollback()
        self.assertFalse(missing_manifest["ok"])
        self.assertEqual(missing_manifest["target"]["status"], "unavailable")
        self.assertEqual(snapshot_tree(self.home), before)
        restore_target()

        shutil.rmtree(release_dir)
        before = snapshot_tree(self.home)
        missing_release = self._rollback()
        self.assertFalse(missing_release["ok"])
        self.assertEqual(missing_release["target"]["status"], "unavailable")
        self.assertEqual(snapshot_tree(self.home), before)
        restore_target()

        (release_dir / "README.txt").write_text("corrupt\n", encoding="utf-8")
        before = snapshot_tree(self.home)
        corrupt = self._rollback()
        self.assertFalse(corrupt["ok"])
        self.assertEqual(corrupt["target"]["status"], "invalid")
        self.assertIn("modified content", corrupt["error"])
        self.assertEqual(snapshot_tree(self.home), before)
        restore_target()

        before = snapshot_tree(self.home)
        unknown = self._rollback(commit="f" * 40)
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["target"]["status"], "unavailable")
        self.assertEqual(snapshot_tree(self.home), before)

        target_file = release_dir / "README.txt"
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == target_file:
                raise PermissionError("simulated rollback target inspection failure")
            return real_lstat(path)

        before = snapshot_tree(self.home)
        with patch.object(Path, "lstat", failing_lstat):
            uninspectable = self._rollback()
        self.assertFalse(uninspectable["ok"])
        self.assertEqual(uninspectable["target"]["status"], "inspection_error")
        self.assertIn(
            "simulated rollback target inspection failure",
            uninspectable["error"],
        )
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertEqual(
            json.loads((self.data_root / "state.json").read_text(encoding="utf-8")),
            {
                "schema_version": 1,
                "active_commit": sha2,
                "previous_commit": self.sha1,
            },
        )

    def test_upgrade_refuses_corrupted_existing_target_without_overwrite(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        self.mod.materialize_release(
            repo_root=self.repo, data_root=self.data_root, commit=sha2
        )
        corrupt_file = self.data_root / "releases" / sha2 / "README.txt"
        corrupt_file.write_text("corrupt\n", encoding="utf-8")
        before = snapshot_tree(self.home)

        result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["target"]["status"], "invalid")
        self.assertIn("modified content", result["error"])
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertEqual(corrupt_file.read_text(encoding="utf-8"), "corrupt\n")
        self.assertEqual(os.readlink(self.current), f"releases/{self.sha1}")

    def test_switch_refuses_absent_divergent_invalid_and_uninspectable_state(self):
        before = snapshot_tree(self.home)
        for call in (self._upgrade, self._rollback):
            result = call()
            self.assertFalse(result["ok"])
            self.assertEqual(result["state"]["status"], "absent")
        self.assertEqual(snapshot_tree(self.home), before)

        self._install()
        state_path = self.data_root / "state.json"
        valid_state = state_path.read_bytes()

        state_path.write_text("{not json\n", encoding="utf-8")
        before = snapshot_tree(self.home)
        for call in (self._upgrade, self._rollback):
            for dry_run in (False, True):
                result = call(dry_run=dry_run)
                self.assertFalse(result["ok"])
                self.assertEqual(result["state"]["status"], "invalid")
        self.assertEqual(snapshot_tree(self.home), before)

        self._write_state_file(
            {
                "schema_version": 1,
                "active_commit": "2" * 40,
                "previous_commit": None,
            }
        )
        before = snapshot_tree(self.home)
        for call in (self._upgrade, self._rollback):
            result = call()
            self.assertFalse(result["ok"])
            self.assertEqual(result["state"]["status"], "divergent")
            self.assertEqual(result["state"]["divergence"], "commit_mismatch")
        self.assertEqual(snapshot_tree(self.home), before)

        state_path.write_bytes(valid_state)
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == state_path:
                raise PermissionError("simulated switch state lstat failure")
            return real_lstat(path)

        before = snapshot_tree(self.home)
        with patch.object(Path, "lstat", failing_lstat):
            for call in (self._upgrade, self._rollback):
                result = call()
                self.assertFalse(result["ok"])
                self.assertEqual(result["state"]["status"], "inspection_error")
                self.assertIn("simulated switch state lstat failure", result["error"])
        self.assertEqual(snapshot_tree(self.home), before)

    def test_switch_refuses_missing_or_foreign_managed_links(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        paths = self._managed_paths()
        paths["claude_skill"].unlink()
        before = snapshot_tree(self.home)

        missing = self._upgrade()

        self.assertFalse(missing["ok"])
        self.assertEqual(missing["claude_skill"]["status"], "missing")
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertFalse((self.data_root / "releases" / sha2).exists())

        self._install(commit=self.sha1)
        foreign = self.root / "foreign-skill"
        foreign.write_text("foreign\n", encoding="utf-8")
        paths["claude_skill"].unlink()
        paths["claude_skill"].symlink_to(foreign)
        before = snapshot_tree(self.home)

        for call in (self._upgrade, self._rollback):
            result = call()
            self.assertFalse(result["ok"])
            self.assertEqual(result["claude_skill"]["status"], "foreign_symlink")
            self.assertIn("Managed link", result["error"])
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertTrue(paths["claude_skill"].is_symlink())
        self.assertEqual(os.readlink(paths["claude_skill"]), str(foreign))

    def test_upgrade_current_publication_failure_preserves_journal_and_old_state(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = self._state_bytes()
        current_before = os.readlink(self.current)
        expected_after = self.mod._serialize_state(
            {
                "schema_version": 1,
                "active_commit": sha2,
                "previous_commit": self.sha1,
            },
            state_path,
        )
        paths = self._managed_paths()
        link_targets = {key: os.readlink(path) for key, path in paths.items()}
        real_replace = os.replace

        def failing_current_replace(src, dst):
            if Path(dst) == self.current:
                raise OSError("simulated current publication failure")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=failing_current_replace):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(result["original_error"], "simulated current publication failure")
        self.assertIn("simulated current publication failure", result["error"])
        self.assertEqual(result["failure_stage"], "current_publication")
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertEqual(result["state"]["active_commit"], self.sha1)
        self.assertTrue(result["state"]["observed"]["bytes_match_previous"])
        self.assertFalse(result["state"]["observed"]["bytes_match_attempted"])
        self.assertEqual(result["current"]["status"], "preserved")
        self.assertEqual(result["current"]["observed_target"], current_before)
        self.assertTrue(result["current"]["matches_previous_target"])
        self.assertEqual(result["transaction"]["status"], "preserved")
        self.assertTrue(result["transaction"]["published"])
        self.assertTrue(result["transaction"]["publication_confirmed"])
        self.assertTrue(result["transaction"]["durability_confirmed"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertTrue(result["transaction"]["present"])
        self.assertEqual(self._state_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), current_before)
        for key, path in paths.items():
            self.assertEqual(os.readlink(path), link_targets[key])
        journal_path = self.data_root / "transaction.json"
        self.assertTrue(journal_path.is_file())
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["operation"], "upgrade")
        self.assertEqual(inspected["journal"]["before"]["current_target"], current_before)
        self.assertEqual(inspected["journal"]["after"]["current_target"], f"releases/{sha2}")
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)
        self.assertEqual(inspected["journal"]["after"]["state_bytes"], expected_after)
        self.mod.validate_release(
            self.data_root / "releases" / sha2,
            self.data_root / "releases" / f"{sha2}.json",
            expected_commit=sha2,
        )
        leftovers = [
            path.name
            for path in self.data_root.iterdir()
            if path.name.startswith(".current.tmp-")
        ]
        self.assertEqual(leftovers, [])

    def test_upgrade_state_publication_failure_preserves_new_current_and_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        new_target = f"releases/{sha2}"
        paths = self._managed_paths()
        link_targets = {key: os.readlink(path) for key, path in paths.items()}
        real_replace = os.replace

        def failing_state_replace(src, dst):
            if Path(dst) == state_path:
                raise OSError("simulated state publication failure")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=failing_state_replace):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(result["original_error"], "simulated state publication failure")
        self.assertIn("simulated state publication failure", result["error"])
        self.assertEqual(result["failure_stage"], "state_publication")
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertEqual(result["state"]["active_commit"], self.sha1)
        self.assertTrue(result["state"]["observed"]["bytes_match_previous"])
        self.assertFalse(result["state"]["observed"]["bytes_match_attempted"])
        self.assertEqual(result["current"]["status"], "linked")
        self.assertEqual(result["current"]["observed_target"], new_target)
        self.assertTrue(result["current"]["matches_attempted_target"])
        self.assertFalse(result["current"]["matches_previous_target"])
        self.assertEqual(result["transaction"]["status"], "preserved")
        self.assertTrue(result["transaction"]["durability_confirmed"])
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), new_target)
        for key, path in paths.items():
            self.assertEqual(os.readlink(path), link_targets[key])
        journal_path = self.data_root / "transaction.json"
        self.assertTrue(journal_path.is_file())
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["after"]["current_target"], new_target)
        self.assertEqual(
            inspected["journal"]["before"]["state_bytes"], state_before
        )
        self.mod.validate_release(
            self.data_root / "releases" / sha2,
            self.data_root / "releases" / f"{sha2}.json",
            expected_commit=sha2,
        )
        leftovers = [
            path.name
            for path in self.data_root.iterdir()
            if path.name.startswith(".state.json.tmp-")
        ]
        self.assertEqual(leftovers, [])

    def test_switch_state_publication_failure_does_not_attempt_restoration(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        old_target = f"releases/{self.sha1}"
        new_target = f"releases/{sha2}"
        real_publish = self.mod._publish_symlink
        published_targets = []

        def recording_publish(path, target):
            published_targets.append((Path(path), target))
            return real_publish(path, target)

        with patch.object(
            self.mod,
            "_publish_state_bytes",
            side_effect=OSError("simulated state publication failure"),
        ), patch.object(
            self.mod, "_publish_symlink", side_effect=recording_publish
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["original_error"], "simulated state publication failure")
        self.assertIn("simulated state publication failure", result["error"])
        self.assertNotIn("restoration", result["error"])
        self.assertEqual(result["failure_stage"], "state_publication")
        self.assertEqual(published_targets, [(self.current, new_target)])
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertEqual(result["current"]["status"], "linked")
        self.assertEqual(result["current"]["observed_target"], new_target)
        self.assertTrue(result["transaction"]["published"])
        self.assertTrue(result["transaction"]["publication_confirmed"])
        self.assertTrue(result["transaction"]["durability_confirmed"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertTrue(result["transaction"]["present"])
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), new_target)
        self.assertNotEqual(os.readlink(self.current), old_target)
        journal_path = self.data_root / "transaction.json"
        self.assertTrue(journal_path.is_file())
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)
        self.assertNotIn("recovery", result)
        self.assertNotIn("restoration_failures", result)

    def test_switch_state_failure_reports_published_state_and_retains_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        new_target = f"releases/{sha2}"
        expected_after = self.mod._serialize_state(
            {
                "schema_version": 1,
                "active_commit": sha2,
                "previous_commit": self.sha1,
            },
            state_path,
        )

        def failing_after_publish(path, payload):
            # Model a failure after the atomic replace published the exact new bytes.
            path.write_bytes(payload)
            raise OSError("simulated state publication failure")

        with patch.object(
            self.mod, "_publish_state_bytes", side_effect=failing_after_publish
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["original_error"], "simulated state publication failure")
        self.assertIn("simulated state publication failure", result["error"])
        self.assertEqual(result["failure_stage"], "state_publication")
        self.assertEqual(result["state"]["status"], "updated")
        self.assertEqual(result["state"]["active_commit"], sha2)
        self.assertEqual(result["state"]["previous_commit"], self.sha1)
        self.assertTrue(result["state"]["observed"]["bytes_match_attempted"])
        self.assertFalse(result["state"]["observed"]["bytes_match_previous"])
        self.assertEqual(result["current"]["status"], "linked")
        self.assertEqual(result["current"]["observed_target"], new_target)
        self.assertTrue(result["transaction"]["published"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertTrue(result["transaction"]["present"])
        self.assertEqual(state_path.read_bytes(), expected_after)
        self.assertEqual(os.readlink(self.current), new_target)
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)
        self.assertEqual(inspected["journal"]["after"]["state_bytes"], expected_after)
        self.assertNotIn("recovery", result)
        self.assertNotIn("restoration_failures", result)
        self.mod.validate_release(
            self.data_root / "releases" / sha2,
            self.data_root / "releases" / f"{sha2}.json",
            expected_commit=sha2,
        )

    def test_switch_state_failure_keeps_original_error_and_journal_snapshots(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        expected_after = self.mod._serialize_state(
            {
                "schema_version": 1,
                "active_commit": sha2,
                "previous_commit": self.sha1,
            },
            state_path,
        )

        with patch.object(
            self.mod,
            "_publish_state_bytes",
            side_effect=OSError("simulated state publication failure"),
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["original_error"], "simulated state publication failure")
        self.assertIn("simulated state publication failure", result["error"])
        self.assertEqual(result["failure_stage"], "state_publication")
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertEqual(result["state"]["active_commit"], self.sha1)
        self.assertTrue(result["state"]["observed"]["bytes_match_previous"])
        self.assertFalse(result["state"]["observed"]["bytes_match_attempted"])
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertEqual(state_path.read_bytes(), state_before)
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)
        self.assertEqual(inspected["journal"]["after"]["state_bytes"], expected_after)
        self.assertNotIn("recovery", result)
        self.assertNotIn("restoration_failures", result)

    def test_switch_state_failure_preserves_unknown_regular_file_content(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        new_target = f"releases/{sha2}"
        unknown = b'{"unexpected": "foreign content"}\n'

        def publish_unknown(path, payload):
            path.write_bytes(unknown)
            raise OSError("simulated state publication failure")

        with patch.object(
            self.mod, "_publish_state_bytes", side_effect=publish_unknown
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["original_error"], "simulated state publication failure")
        self.assertIn("simulated state publication failure", result["error"])
        self.assertIn("observed state is invalid", result["error"])
        self.assertEqual(state_path.read_bytes(), unknown)
        self.assertNotEqual(state_path.read_bytes(), state_before)
        self.assertEqual(result["state"]["status"], "unexpected_content")
        self.assertFalse(result["state"]["observed"]["bytes_match_previous"])
        self.assertFalse(result["state"]["observed"]["bytes_match_attempted"])
        self.assertEqual(result["current"]["status"], "linked")
        self.assertEqual(os.readlink(self.current), new_target)
        self.assertEqual(result["target"]["commit"], sha2)
        self.assertTrue(result["transaction"]["present"])
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)
        self.assertNotIn("recovery", result)
        self.assertNotIn("restoration_failures", result)

    def test_switch_state_failure_preserves_foreign_symlink_state(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        new_target = f"releases/{sha2}"
        foreign_state = self.root / "foreign-state.json"
        foreign_state.write_text("foreign state\n", encoding="utf-8")

        def replace_with_symlink(path, payload):
            path.unlink()
            path.symlink_to(foreign_state)
            raise OSError("simulated state publication failure")

        with patch.object(
            self.mod, "_publish_state_bytes", side_effect=replace_with_symlink
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertTrue(state_path.is_symlink())
        self.assertEqual(os.readlink(state_path), str(foreign_state))
        self.assertEqual(result["state"]["status"], "unexpected_symlink")
        self.assertEqual(result["state"]["observed"]["kind"], "symlink")
        self.assertEqual(result["current"]["status"], "linked")
        self.assertEqual(os.readlink(self.current), new_target)
        self.assertTrue(result["transaction"]["present"])
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)
        self.assertNotIn("recovery", result)
        self.assertNotIn("restoration_failures", result)

    def test_switch_state_failure_preserves_nonregular_state(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        new_target = f"releases/{sha2}"

        def replace_with_directory(path, payload):
            path.unlink()
            path.mkdir()
            (path / "keep.txt").write_text("keep\n", encoding="utf-8")
            raise OSError("simulated state publication failure")

        with patch.object(
            self.mod, "_publish_state_bytes", side_effect=replace_with_directory
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertTrue(state_path.is_dir())
        self.assertEqual(
            (state_path / "keep.txt").read_text(encoding="utf-8"), "keep\n"
        )
        self.assertEqual(result["state"]["status"], "unexpected_non_regular")
        self.assertEqual(result["state"]["observed"]["kind"], "non_regular")
        self.assertEqual(result["current"]["status"], "linked")
        self.assertEqual(os.readlink(self.current), new_target)
        self.assertEqual(result["target"]["commit"], sha2)
        self.assertTrue(result["transaction"]["present"])
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)
        self.assertNotIn("recovery", result)
        self.assertNotIn("restoration_failures", result)

    def test_switch_state_failure_preserves_missing_state_and_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        new_target = f"releases/{sha2}"

        def remove_then_fail(path, payload):
            path.unlink()
            raise OSError("simulated state publication failure")

        with patch.object(
            self.mod, "_publish_state_bytes", side_effect=remove_then_fail
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["original_error"], "simulated state publication failure")
        self.assertIn("simulated state publication failure", result["error"])
        self.assertEqual(result["state"]["status"], "missing")
        self.assertEqual(result["state"]["observed"]["kind"], "absent")
        self.assertFalse(os.path.lexists(state_path))
        self.assertEqual(result["current"]["status"], "linked")
        self.assertEqual(os.readlink(self.current), new_target)
        self.assertTrue(result["transaction"]["present"])
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)
        self.assertNotIn("recovery", result)
        self.assertNotIn("restoration_failures", result)

    def test_state_missing_after_publication_failure_keeps_journal_intact(self):
        self._install()
        self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()

        def remove_then_fail(path, payload):
            path.unlink()
            raise OSError("simulated state publication failure")

        with patch.object(
            self.mod, "_publish_state_bytes", side_effect=remove_then_fail
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["state"]["status"], "missing")
        self.assertIn("simulated state publication failure", result["error"])
        self.assertFalse(os.path.lexists(state_path))
        self.assertTrue(result["transaction"]["present"])
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)

    def test_switch_state_failure_reports_unreadable_state(self):
        self._install()
        self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        fail_observation_read = {"active": False}

        def failing_publish(path, payload):
            fail_observation_read["active"] = True
            raise OSError("simulated state publication failure")

        real_open = Path.open

        def failing_open(path, *args, **kwargs):
            if fail_observation_read["active"] and path == state_path:
                raise PermissionError("simulated state read failure")
            return real_open(path, *args, **kwargs)

        with patch.object(
            self.mod, "_publish_state_bytes", side_effect=failing_publish
        ), patch.object(Path, "open", failing_open):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["original_error"], "simulated state publication failure")
        self.assertIn("simulated state publication failure", result["error"])
        self.assertIn("simulated state read failure", result["error"])
        self.assertEqual(result["state"]["status"], "inspection_error")
        self.assertIn(
            "simulated state read failure",
            result["state"]["observation_error"],
        )
        self.assertIn(
            "simulated state read failure",
            result["state"]["observed"]["error"],
        )
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertTrue(result["transaction"]["present"])
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)
        self.assertNotIn("recovery", result)
        self.assertNotIn("restoration_failures", result)

    def test_switch_state_failure_reports_observed_current_target(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        old_target = f"releases/{self.sha1}"
        new_target = f"releases/{sha2}"
        real_publish = self.mod._publish_symlink
        published_targets = []

        def recording_publish(path, target):
            published_targets.append((Path(path), target))
            return real_publish(path, target)

        with patch.object(
            self.mod, "_publish_symlink", side_effect=recording_publish
        ), patch.object(
            self.mod,
            "_publish_state_bytes",
            side_effect=OSError("simulated state publication failure"),
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["original_error"], "simulated state publication failure")
        self.assertIn("simulated state publication failure", result["error"])
        self.assertNotIn("restoration", result["error"])
        self.assertEqual(published_targets, [(self.current, new_target)])
        current = result["current"]
        self.assertEqual(current["status"], "linked")
        self.assertEqual(current["previous_target"], old_target)
        self.assertEqual(current["attempted_target"], new_target)
        self.assertEqual(current["observed_target"], new_target)
        self.assertEqual(current["target"], new_target)
        self.assertEqual(current["observed_kind"], "symlink")
        self.assertEqual(current["observation"], "observed")
        self.assertTrue(current["matches_attempted_target"])
        self.assertFalse(current["matches_previous_target"])
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), new_target)
        self.assertTrue(result["transaction"]["present"])
        self.assertNotIn("recovery", result)
        self.assertNotIn("restoration_failures", result)

    def test_switch_state_failure_reports_unverifiable_current_observation(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        state_before = state_path.read_bytes()
        old_target = f"releases/{self.sha1}"
        new_target = f"releases/{sha2}"
        fail_observation = {"active": False}

        def failing_publish(path, payload):
            fail_observation["active"] = True
            raise OSError("simulated state publication failure")

        real_lstat = Path.lstat

        def failing_lstat(path):
            if fail_observation["active"] and path == self.current:
                raise PermissionError("simulated current observation failure")
            return real_lstat(path)

        with patch.object(
            self.mod, "_publish_state_bytes", side_effect=failing_publish
        ), patch.object(Path, "lstat", failing_lstat):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        current = result["current"]
        self.assertEqual(current["status"], "inspection_error")
        self.assertEqual(current["previous_target"], old_target)
        self.assertEqual(current["attempted_target"], new_target)
        self.assertIsNone(current["observed_target"])
        self.assertIsNone(current["target"])
        self.assertEqual(current["observed_kind"], "inspection_error")
        self.assertEqual(current["observation"], "unverifiable")
        self.assertIn(
            "simulated current observation failure", current["observation_error"]
        )
        self.assertIn("current observation failed", result["error"])
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertTrue(result["transaction"]["present"])
        self.assertNotIn("recovery", result)
        self.assertNotIn("restoration_failures", result)

    def test_switch_keyboard_interrupt_propagates_and_preserves_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()
        new_target = f"releases/{sha2}"

        with patch.object(
            self.mod,
            "_publish_state_bytes",
            side_effect=KeyboardInterrupt("simulated interrupt"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self._upgrade()

        self.assertEqual(self._state_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), new_target)
        journal_path = self.data_root / "transaction.json"
        self.assertTrue(journal_path.is_file())
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(
            inspected["journal"]["after"]["current_target"], new_target
        )
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)

    def test_switch_system_exit_propagates_and_preserves_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()
        new_target = f"releases/{sha2}"

        with patch.object(
            self.mod,
            "_publish_state_bytes",
            side_effect=SystemExit("simulated exit"),
        ):
            with self.assertRaises(SystemExit):
                self._upgrade()

        self.assertEqual(self._state_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), new_target)
        journal_path = self.data_root / "transaction.json"
        self.assertTrue(journal_path.is_file())
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(
            inspected["journal"]["after"]["current_target"], new_target
        )
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)

    def test_journal_publication_failure_does_not_confirm_durability(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()
        current_before = os.readlink(self.current)
        real_publish = self.mod._publish_transaction_journal

        def publish_then_fail(data_root, journal):
            real_publish(data_root, journal)
            raise OSError("simulated ambiguous publication failure")

        with patch.object(
            self.mod,
            "_publish_transaction_journal",
            side_effect=publish_then_fail,
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["original_error"], "simulated ambiguous publication failure"
        )
        self.assertIn("simulated ambiguous publication failure", result["error"])
        self.assertEqual(result["failure_stage"], "journal_publication")
        self.assertTrue(result["transaction"]["published"])
        self.assertTrue(result["transaction"]["publication_confirmed"])
        self.assertFalse(result["transaction"]["durability_confirmed"])
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertEqual(self._state_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), current_before)
        journal_path = self.data_root / "transaction.json"
        self.assertTrue(journal_path.is_file())
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(
            inspected["journal"]["after"]["current_target"], f"releases/{sha2}"
        )

    def test_journal_publication_contract_violation_stops_before_mutation(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()
        current_before = os.readlink(self.current)
        paths = self._managed_paths()
        link_targets = {key: os.readlink(path) for key, path in paths.items()}
        real_publish = self.mod._publish_transaction_journal

        def publish_wrong_type(data_root, journal):
            real_publish(data_root, journal)
            return "unexpected-return-value"

        with patch.object(
            self.mod,
            "_publish_transaction_journal",
            side_effect=publish_wrong_type,
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertIn("unexpected value of type str", result["error"])
        self.assertIn("preserving any published journal", result["error"])
        self.assertEqual(result["failure_stage"], "journal_publication_contract")
        self.assertTrue(result["transaction"]["published"])
        self.assertTrue(result["transaction"]["publication_confirmed"])
        self.assertFalse(result["transaction"]["durability_confirmed"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertTrue(result["transaction"]["present"])
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertEqual(result["current"]["status"], "preserved")
        self.assertEqual(self._state_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), current_before)
        for key, path in paths.items():
            self.assertEqual(os.readlink(path), link_targets[key])
        journal_path = self.data_root / "transaction.json"
        self.assertTrue(journal_path.is_file())
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(
            inspected["journal"]["after"]["current_target"], f"releases/{sha2}"
        )
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)

    def test_journal_publication_mismatched_bytes_contract_violation_stops_before_mutation(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()
        current_before = os.readlink(self.current)
        link_targets = self._managed_link_targets()
        real_publish = self.mod._publish_transaction_journal
        observed = {}

        def publish_wrong_bytes(data_root, journal):
            actual_payload = real_publish(data_root, journal)
            observed["actual_payload"] = actual_payload
            observed["wrong_payload"] = actual_payload + b"incorrect"
            return observed["wrong_payload"]

        with patch.object(
            self.mod,
            "_publish_transaction_journal",
            side_effect=publish_wrong_bytes,
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_stage"], "journal_publication_contract")
        self.assertIn("contract violation", result["error"])
        self.assertIn(
            f"sha256 {hashlib.sha256(observed['wrong_payload']).hexdigest()}",
            result["error"],
        )
        self.assertIn(
            f"sha256 {hashlib.sha256(observed['actual_payload']).hexdigest()}",
            result["error"],
        )
        self.assertIn("returned", result["error"])
        self.assertIn("preserving any published journal", result["error"])
        self.assertEqual(result["transaction"]["status"], "publication_contract_error")
        self.assertTrue(result["transaction"]["published"])
        self.assertTrue(result["transaction"]["publication_confirmed"])
        self.assertFalse(result["transaction"]["durability_confirmed"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertTrue(result["transaction"]["present"])
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertEqual(result["current"]["status"], "preserved")
        self.assertEqual(self._state_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), current_before)
        for key, path in self._managed_paths().items():
            self.assertEqual(os.readlink(path), link_targets[key])
        journal_path = self.data_root / "transaction.json"
        self.assertEqual(journal_path.read_bytes(), observed["actual_payload"])
        self.assertNotEqual(journal_path.read_bytes(), observed["wrong_payload"])
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["raw"], observed["actual_payload"])
        self.assertEqual(
            inspected["journal"]["after"]["current_target"], f"releases/{sha2}"
        )

    def test_journal_publication_failure_before_creation_stops_before_mutation(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()
        current_before = os.readlink(self.current)
        link_targets = self._managed_link_targets()

        with patch("os.link", side_effect=OSError("simulated journal link failure")):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_stage"], "journal_publication")
        self.assertEqual(result["original_error"], "simulated journal link failure")
        self.assertIn("Failed to publish transaction journal", result["error"])
        transaction = result["transaction"]
        self.assertEqual(transaction["status"], "publish_error")
        self.assertFalse(transaction["published"])
        self.assertFalse(transaction["publication_confirmed"])
        self.assertFalse(transaction["durability_confirmed"])
        self.assertFalse(transaction["finalized"])
        self.assertFalse(transaction["present"])
        self.assertEqual(transaction["before_commit"], self.sha1)
        self.assertEqual(transaction["after_commit"], sha2)
        self.assertEqual(self._state_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), current_before)
        for key, path in self._managed_paths().items():
            self.assertEqual(os.readlink(path), link_targets[key])
        self.assertFalse((self.data_root / "transaction.json").exists())
        self.assertEqual(
            [
                path.name
                for path in self.data_root.iterdir()
                if path.name.startswith(".transaction.json.tmp-")
            ],
            [],
        )

    def test_journal_publication_failure_reports_release_materialization_local_change(self):
        homes = [
            self.root / "home-link-fresh-release",
            self.root / "home-link-reused-release",
        ]
        for home in homes:
            installed = self.mod.install_all(
                home=home, repo_root=self.repo, skip_agy_plugin=True
            )
            self.assertTrue(installed["ok"])
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")

        for home, release_preexisting in zip(homes, (False, True)):
            with self.subTest(release_preexisting=release_preexisting):
                data_root = (
                    home / ".local" / "share" / "superpowers-hybrid"
                )
                if release_preexisting:
                    self.mod.materialize_release(
                        repo_root=self.repo,
                        data_root=data_root,
                        commit=sha2,
                    )
                before_local = snapshot_tree(home)
                state_before = (data_root / "state.json").read_bytes()
                current_before = os.readlink(data_root / "current")
                link_calls = []

                def record_and_fail(src, dst):
                    link_calls.append(
                        {
                            "source_is_file": Path(src).is_file(),
                            "destination": Path(dst),
                        }
                    )
                    raise OSError(
                        "simulated journal link publication failure"
                    )

                with patch("os.link", side_effect=record_and_fail):
                    result = self.mod.upgrade_all(
                        home=home,
                        repo_root=self.repo,
                        skip_agy_plugin=True,
                        commit=sha2,
                    )

                self.assertFalse(result["ok"])
                self.assertFalse(result["local_ok"])
                self.assertEqual(
                    result["failure_stage"], "journal_publication"
                )
                self.assertEqual(
                    result["original_error"],
                    "simulated journal link publication failure",
                )
                self.assertIs(
                    result["local_changed"], not release_preexisting
                )
                self.assertEqual(len(link_calls), 1)
                self.assertTrue(link_calls[0]["source_is_file"])
                self.assertEqual(
                    link_calls[0]["destination"],
                    data_root / "transaction.json",
                )
                self.assertTrue(
                    str(link_calls[0]["destination"]).endswith(
                        "/transaction.json"
                    )
                )
                self.assertEqual(
                    (data_root / "state.json").read_bytes(), state_before
                )
                self.assertEqual(
                    os.readlink(data_root / "current"), current_before
                )
                self.assertFalse(
                    (data_root / "transaction.json").exists()
                )
                if release_preexisting:
                    self.assertEqual(snapshot_tree(home), before_local)
                else:
                    self.assertNotEqual(snapshot_tree(home), before_local)

    def test_journal_directory_synchronization_failure_preserves_published_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()
        current_before = os.readlink(self.current)

        with patch.object(
            self.mod,
            "_sync_directory",
            side_effect=OSError("simulated journal directory sync failure"),
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_stage"], "journal_publication")
        self.assertIn("simulated journal directory sync failure", result["original_error"])
        self.assertIn("durability could not be confirmed", result["original_error"])
        self.assertIn("simulated journal directory sync failure", result["error"])
        transaction = result["transaction"]
        self.assertEqual(transaction["status"], "publish_error")
        self.assertTrue(transaction["published"])
        self.assertTrue(transaction["publication_confirmed"])
        self.assertFalse(transaction["durability_confirmed"])
        self.assertFalse(transaction["finalized"])
        self.assertTrue(transaction["present"])
        self.assertEqual(self._state_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), current_before)
        journal_path = self.data_root / "transaction.json"
        self.assertTrue(journal_path.is_file())
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(
            inspected["journal"]["after"]["current_target"], f"releases/{sha2}"
        )
        self.assertEqual(
            [
                path.name
                for path in self.data_root.iterdir()
                if path.name.startswith(".transaction.json.tmp-")
            ],
            [],
        )

    def test_current_directory_synchronization_failure_preserves_journal_and_new_current(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()
        new_target = f"releases/{sha2}"
        link_targets = self._managed_link_targets()
        real_sync = self.mod._sync_directory
        calls = {"count": 0}

        def fail_current_directory_sync(directory):
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("simulated current directory sync failure")
            return real_sync(directory)

        with patch.object(
            self.mod,
            "_sync_directory",
            side_effect=fail_current_directory_sync,
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_stage"], "current_directory_sync")
        self.assertEqual(
            result["original_error"], "simulated current directory sync failure"
        )
        self.assertIn("after publishing current pointer", result["error"])
        self.assertIn("simulated current directory sync failure", result["error"])
        self.assertEqual(result["current"]["status"], "linked")
        self.assertEqual(result["current"]["observed_target"], new_target)
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertEqual(result["transaction"]["status"], "preserved")
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertEqual(self._state_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), new_target)
        for key, path in self._managed_paths().items():
            self.assertEqual(os.readlink(path), link_targets[key])
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(
            inspected["journal"]["before"]["state_bytes"], state_before
        )
        self.assertEqual(
            inspected["journal"]["after"]["current_target"], new_target
        )

    def test_state_file_synchronization_failure_preserves_old_state_and_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()
        new_target = f"releases/{sha2}"
        regular_calls = {"count": 0}
        real_fsync = os.fsync

        def fail_state_file_fsync(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                regular_calls["count"] += 1
                if regular_calls["count"] == 2:
                    raise OSError("simulated state file synchronization failure")
            return real_fsync(fd)

        with patch("os.fsync", side_effect=fail_state_file_fsync):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_stage"], "state_publication")
        self.assertEqual(
            result["original_error"],
            "simulated state file synchronization failure",
        )
        self.assertIn("Failed to publish state", result["error"])
        self.assertIn(
            "simulated state file synchronization failure", result["error"]
        )
        self.assertEqual(result["state"]["status"], "preserved")
        self.assertEqual(result["current"]["status"], "linked")
        self.assertEqual(result["current"]["observed_target"], new_target)
        self.assertEqual(result["transaction"]["status"], "preserved")
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertEqual(self._state_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), new_target)
        self.assertTrue((self.data_root / "transaction.json").is_file())
        self.assertEqual(
            [
                path.name
                for path in self.data_root.iterdir()
                if path.name.startswith(".state.json.tmp-")
            ],
            [],
        )
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(
            inspected["journal"]["before"]["state_bytes"], state_before
        )

    def test_state_directory_synchronization_failure_preserves_new_state_and_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()
        new_target = f"releases/{sha2}"
        expected_after = self._serialized_state(sha2, self.sha1)
        real_sync = self.mod._sync_directory
        calls = {"count": 0}

        def fail_state_directory_sync(directory):
            calls["count"] += 1
            if calls["count"] == 3:
                raise OSError("simulated state directory sync failure")
            return real_sync(directory)

        with patch.object(
            self.mod,
            "_sync_directory",
            side_effect=fail_state_directory_sync,
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_stage"], "state_directory_sync")
        self.assertEqual(
            result["original_error"], "simulated state directory sync failure"
        )
        self.assertIn("after publishing state", result["error"])
        self.assertIn("simulated state directory sync failure", result["error"])
        self.assertEqual(result["state"]["status"], "updated")
        self.assertEqual(result["state"]["active_commit"], sha2)
        self.assertEqual(result["state"]["previous_commit"], self.sha1)
        self.assertTrue(result["state"]["observed"]["bytes_match_attempted"])
        self.assertEqual(result["current"]["status"], "linked")
        self.assertEqual(result["current"]["observed_target"], new_target)
        self.assertEqual(result["transaction"]["status"], "preserved")
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertEqual(self._state_bytes(), expected_after)
        self.assertEqual(os.readlink(self.current), new_target)
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(
            inspected["journal"]["before"]["state_bytes"], state_before
        )
        self.assertEqual(
            inspected["journal"]["after"]["state_bytes"], expected_after
        )

    def test_verification_rejects_unexpected_current_target_and_preserves_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        old_target = f"releases/{self.sha1}"
        new_target = f"releases/{sha2}"
        expected_after = self._serialized_state(sha2, self.sha1)

        def tamper():
            self.current.unlink()
            self.current.symlink_to("releases/foreign")

        with self._patch_after_state_sync(tamper):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(result["failure_stage"], "transaction_verification")
        self.assertIn("Transaction verification failed", result["error"])
        self.assertIn("observed current pointer", result["error"])
        self.assertIn("releases/foreign", result["error"])
        self.assertIn(new_target, result["error"])
        current = result["current"]
        self.assertEqual(current["status"], "unexpected_target")
        self.assertEqual(current["previous_target"], old_target)
        self.assertEqual(current["attempted_target"], new_target)
        self.assertEqual(current["observed_target"], "releases/foreign")
        self.assertEqual(current["target"], "releases/foreign")
        self.assertEqual(current["observed_kind"], "symlink")
        self.assertEqual(current["observation"], "observed")
        self.assertFalse(current["matches_attempted_target"])
        self.assertFalse(current["matches_previous_target"])
        self.assertEqual(result["state"]["status"], "updated")
        self.assertTrue(result["state"]["observed"]["bytes_match_attempted"])
        self.assertEqual(self._state_bytes(), expected_after)
        self.assertEqual(os.readlink(self.current), "releases/foreign")
        self.assertEqual(result["transaction"]["status"], "verification_error")
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertTrue((self.data_root / "transaction.json").is_file())
        self.assertEqual(
            self.mod._inspect_transaction_journal(self.data_root)["kind"],
            "valid",
        )

    def test_verification_rejects_unexpected_state_bytes_and_preserves_content(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        new_target = f"releases/{sha2}"
        expected_after = self._serialized_state(sha2, self.sha1)
        foreign_commit = "d" * 40
        foreign_state = self._serialized_state(foreign_commit, self.sha1)

        def tamper():
            state_path.write_bytes(foreign_state)

        with self._patch_after_state_sync(tamper):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(result["failure_stage"], "transaction_verification")
        self.assertIn("observed state bytes", result["error"])
        self.assertIn("do not match the intended bytes", result["error"])
        self.assertIn(hashlib.sha256(foreign_state).hexdigest(), result["error"])
        self.assertIn(hashlib.sha256(expected_after).hexdigest(), result["error"])
        state = result["state"]
        self.assertEqual(state["status"], "unexpected_content")
        self.assertEqual(state["active_commit"], foreign_commit)
        self.assertEqual(state["previous_commit"], self.sha1)
        self.assertEqual(state["observed"]["sha256"], hashlib.sha256(foreign_state).hexdigest())
        self.assertEqual(state["attempted"]["sha256"], hashlib.sha256(expected_after).hexdigest())
        self.assertFalse(state["observed"]["bytes_match_attempted"])
        self.assertFalse(state["observed"]["bytes_match_previous"])
        self.assertEqual(state_path.read_bytes(), foreign_state)
        self.assertEqual(os.readlink(self.current), new_target)
        self.assertEqual(result["transaction"]["status"], "verification_error")
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertEqual(
            self.mod._inspect_transaction_journal(self.data_root)["kind"],
            "valid",
        )

    def test_verification_detects_missing_current_and_preserves_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        new_target = f"releases/{sha2}"
        expected_after = self._serialized_state(sha2, self.sha1)

        def tamper():
            self.current.unlink()

        with self._patch_after_state_sync(tamper):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_stage"], "transaction_verification")
        self.assertIn("observed current pointer", result["error"])
        self.assertIn("as missing", result["error"])
        self.assertIn(new_target, result["error"])
        self.assertEqual(result["current"]["status"], "missing")
        self.assertEqual(result["current"]["observed_kind"], "missing")
        self.assertEqual(result["current"]["observation"], "observed")
        self.assertIsNone(result["current"]["observed_target"])
        self.assertEqual(result["state"]["status"], "updated")
        self.assertFalse(os.path.lexists(self.current))
        self.assertEqual(self._state_bytes(), expected_after)
        self.assertEqual(result["transaction"]["status"], "verification_error")
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertTrue((self.data_root / "transaction.json").is_file())

    def test_verification_detects_missing_state_and_preserves_absence_and_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        new_target = f"releases/{sha2}"

        def tamper():
            state_path.unlink()

        with self._patch_after_state_sync(tamper):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_stage"], "transaction_verification")
        self.assertIn("observed state file", result["error"])
        self.assertIn("as absent", result["error"])
        self.assertEqual(result["state"]["status"], "missing")
        self.assertEqual(result["state"]["observed"]["kind"], "absent")
        self.assertEqual(result["state"]["observed"]["observation"], "observed")
        self.assertFalse(os.path.lexists(state_path))
        self.assertEqual(os.readlink(self.current), new_target)
        self.assertEqual(result["transaction"]["status"], "verification_error")
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertTrue((self.data_root / "transaction.json").is_file())

    def test_verification_reports_uninspectable_current_and_preserves_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        new_target = f"releases/{sha2}"
        expected_after = self._serialized_state(sha2, self.sha1)
        active = {"on": False}
        real_lstat = Path.lstat

        def failing_lstat(path):
            if active["on"] and path == self.current:
                raise PermissionError("simulated current verification failure")
            return real_lstat(path)

        def tamper():
            active["on"] = True

        with patch.object(Path, "lstat", failing_lstat), self._patch_after_state_sync(
            tamper
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_stage"], "transaction_verification")
        self.assertIn("cannot verify current pointer", result["error"])
        self.assertIn("simulated current verification failure", result["error"])
        current = result["current"]
        self.assertEqual(current["status"], "inspection_error")
        self.assertEqual(current["observed_kind"], "inspection_error")
        self.assertEqual(current["observation"], "unverifiable")
        self.assertIsNone(current["observed_target"])
        self.assertIn(
            "simulated current verification failure",
            current["observation_error"],
        )
        self.assertEqual(result["state"]["status"], "updated")
        self.assertEqual(self._state_bytes(), expected_after)
        self.assertEqual(os.readlink(self.current), new_target)
        self.assertEqual(result["transaction"]["status"], "verification_error")
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertTrue((self.data_root / "transaction.json").is_file())

    def test_verification_reports_unreadable_state_and_preserves_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_path = self.data_root / "state.json"
        expected_after = self._serialized_state(sha2, self.sha1)
        active = {"on": False}
        real_open = Path.open

        def failing_open(path, *args, **kwargs):
            if active["on"] and path == state_path:
                raise PermissionError("simulated state verification read failure")
            return real_open(path, *args, **kwargs)

        def tamper():
            active["on"] = True

        with patch.object(
            Path, "open", failing_open
        ), self._patch_after_state_sync(tamper):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_stage"], "transaction_verification")
        self.assertIn("cannot verify state file", result["error"])
        self.assertIn("simulated state verification read failure", result["error"])
        state = result["state"]
        self.assertEqual(state["status"], "inspection_error")
        self.assertEqual(state["observed"]["kind"], "inspection_error")
        self.assertEqual(state["observed"]["observation"], "unverifiable")
        self.assertIn(
            "simulated state verification read failure",
            state["observation_error"],
        )
        self.assertEqual(state_path.read_bytes(), expected_after)
        self.assertEqual(os.readlink(self.current), f"releases/{sha2}")
        self.assertEqual(result["transaction"]["status"], "verification_error")
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertTrue((self.data_root / "transaction.json").is_file())

    def test_journal_ownership_rejects_disappeared_journal_without_recreating_it(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        journal_path = self.data_root / "transaction.json"
        expected_after = self._serialized_state(sha2, self.sha1)

        def tamper():
            journal_path.unlink()

        with self._patch_after_state_sync(tamper):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["failure_stage"], "journal_ownership_verification"
        )
        self.assertIn("journal is absent", result["error"])
        self.assertIn("Refusing to remove transaction journal", result["error"])
        transaction = result["transaction"]
        self.assertEqual(transaction["status"], "finalization_blocked")
        self.assertFalse(transaction["ownership_verified"])
        self.assertFalse(transaction["present"])
        self.assertFalse(transaction["finalized"])
        self.assertEqual(transaction["error"], "journal is absent")
        self.assertFalse(os.path.lexists(journal_path))
        self.assertEqual(os.readlink(self.current), f"releases/{sha2}")
        self.assertEqual(self._state_bytes(), expected_after)

    def test_journal_ownership_rejects_changed_bytes_and_preserves_replacement(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()
        journal_path = self.data_root / "transaction.json"
        expected_after = self._serialized_state(sha2, self.sha1)
        alternate_journal = self.mod._build_transaction_journal(
            "rollback",
            f"releases/{self.sha1}",
            state_before,
            f"releases/{sha2}",
            expected_after,
            path=journal_path,
        )
        alternate_payload = self.mod._serialize_transaction_journal(
            alternate_journal, journal_path
        )

        def tamper():
            journal_path.write_bytes(alternate_payload)

        with self._patch_after_state_sync(tamper):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["failure_stage"], "journal_ownership_verification"
        )
        self.assertIn("journal bytes differ from the published journal", result["error"])
        transaction = result["transaction"]
        self.assertEqual(transaction["status"], "finalization_blocked")
        self.assertFalse(transaction["ownership_verified"])
        self.assertTrue(transaction["present"])
        self.assertFalse(transaction["finalized"])
        self.assertEqual(
            transaction["error"], "journal bytes differ from the published journal"
        )
        self.assertEqual(journal_path.read_bytes(), alternate_payload)
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["operation"], "rollback")
        self.assertEqual(os.readlink(self.current), f"releases/{sha2}")
        self.assertEqual(self._state_bytes(), expected_after)

    def test_journal_ownership_rejects_foreign_symlink_and_preserves_it(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        journal_path = self.data_root / "transaction.json"
        expected_after = self._serialized_state(sha2, self.sha1)
        external = self.root / "external-journal.json"
        external.write_bytes(b"foreign journal content\n")

        def tamper():
            journal_path.unlink()
            journal_path.symlink_to(external)

        with self._patch_after_state_sync(tamper):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["failure_stage"], "journal_ownership_verification"
        )
        self.assertIn("symlink", result["error"])
        self.assertIn("Refusing to remove transaction journal", result["error"])
        transaction = result["transaction"]
        self.assertEqual(transaction["status"], "finalization_blocked")
        self.assertFalse(transaction["ownership_verified"])
        self.assertTrue(transaction["present"])
        self.assertFalse(transaction["finalized"])
        self.assertIn("symlink", transaction["error"])
        self.assertTrue(journal_path.is_symlink())
        self.assertEqual(os.readlink(journal_path), str(external))
        self.assertEqual(external.read_bytes(), b"foreign journal content\n")
        self.assertEqual(os.readlink(self.current), f"releases/{sha2}")
        self.assertEqual(self._state_bytes(), expected_after)

    def test_journal_ownership_rejects_nonregular_replacement_and_preserves_it(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        journal_path = self.data_root / "transaction.json"
        expected_after = self._serialized_state(sha2, self.sha1)

        def tamper():
            journal_path.unlink()
            journal_path.mkdir()
            (journal_path / "keep.txt").write_text("keep\n", encoding="utf-8")

        with self._patch_after_state_sync(tamper):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["failure_stage"], "journal_ownership_verification"
        )
        self.assertIn("regular file", result["error"])
        transaction = result["transaction"]
        self.assertEqual(transaction["status"], "finalization_blocked")
        self.assertFalse(transaction["ownership_verified"])
        self.assertTrue(transaction["present"])
        self.assertFalse(transaction["finalized"])
        self.assertTrue(journal_path.is_dir())
        self.assertEqual(
            (journal_path / "keep.txt").read_text(encoding="utf-8"), "keep\n"
        )
        self.assertEqual(os.readlink(self.current), f"releases/{sha2}")
        self.assertEqual(self._state_bytes(), expected_after)

    def test_finalization_journal_removal_failure_preserves_journal(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        journal_path = self.data_root / "transaction.json"
        expected_after = self._serialized_state(sha2, self.sha1)
        real_unlink = Path.unlink

        def failing_journal_unlink(path, *args, **kwargs):
            if Path(path) == journal_path:
                raise PermissionError("simulated journal removal failure")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", failing_journal_unlink):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(result["failure_stage"], "journal_removal")
        self.assertEqual(
            result["original_error"], "simulated journal removal failure"
        )
        self.assertIn("Failed to remove transaction journal", result["error"])
        self.assertIn("simulated journal removal failure", result["error"])
        transaction = result["transaction"]
        self.assertEqual(transaction["status"], "finalization_error")
        self.assertTrue(transaction["present"])
        self.assertFalse(transaction["finalized"])
        self.assertTrue(transaction["ownership_verified"])
        self.assertFalse(transaction["removal_confirmed"])
        self.assertFalse(transaction["removal_durability_confirmed"])
        self.assertTrue(journal_path.is_file())
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(
            inspected["journal"]["after"]["current_target"], f"releases/{sha2}"
        )
        self.assertEqual(os.readlink(self.current), f"releases/{sha2}")
        self.assertEqual(self._state_bytes(), expected_after)

    def test_finalization_directory_sync_failure_after_removal_reports_absence(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        journal_path = self.data_root / "transaction.json"
        expected_after = self._serialized_state(sha2, self.sha1)
        link_targets = self._managed_link_targets()
        real_sync = self.mod._sync_directory
        calls = {"count": 0}

        def fail_removal_directory_sync(directory):
            calls["count"] += 1
            if calls["count"] == 4:
                raise OSError("simulated journal removal directory sync failure")
            return real_sync(directory)

        with patch.object(
            self.mod,
            "_sync_directory",
            side_effect=fail_removal_directory_sync,
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(
            result["failure_stage"], "journal_removal_directory_sync"
        )
        self.assertEqual(
            result["original_error"],
            "simulated journal removal directory sync failure",
        )
        self.assertIn("was removed, but its removal durability", result["error"])
        self.assertIn("could not be confirmed", result["error"])
        self.assertIn(
            "simulated journal removal directory sync failure", result["error"]
        )
        transaction = result["transaction"]
        self.assertEqual(transaction["status"], "finalization_error")
        self.assertFalse(transaction["present"])
        self.assertFalse(transaction["finalized"])
        self.assertTrue(transaction["ownership_verified"])
        self.assertTrue(transaction["removal_confirmed"])
        self.assertFalse(transaction["removal_durability_confirmed"])
        self.assertFalse(os.path.lexists(journal_path))
        self.assertEqual(os.readlink(self.current), f"releases/{sha2}")
        self.assertEqual(self._state_bytes(), expected_after)
        for key, path in self._managed_paths().items():
            self.assertEqual(os.readlink(path), link_targets[key])

    def test_verified_upgrade_and_rollback_completion_finalizes_cleanly(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        link_targets = self._managed_link_targets()
        old_manifest = (
            self.data_root / "releases" / f"{self.sha1}.json"
        ).read_bytes()
        journal_path = self.data_root / "transaction.json"

        upgraded = self._upgrade()

        self.assertTrue(upgraded["ok"])
        self.assertFalse(upgraded["no_op"])
        self.assertEqual(upgraded["state"]["status"], "updated")
        self.assertEqual(upgraded["state"]["active_commit"], sha2)
        self.assertEqual(upgraded["state"]["previous_commit"], self.sha1)
        self.assertEqual(
            self._state_bytes(), self._serialized_state(sha2, self.sha1)
        )
        self.assertEqual(os.readlink(self.current), f"releases/{sha2}")
        self.assertFalse(os.path.lexists(journal_path))
        transaction = upgraded["transaction"]
        self.assertEqual(transaction["status"], "finalized")
        self.assertTrue(transaction["published"])
        self.assertTrue(transaction["publication_confirmed"])
        self.assertTrue(transaction["durability_confirmed"])
        self.assertTrue(transaction["finalized"])
        self.assertFalse(transaction["present"])
        self.assertTrue(transaction["ownership_verified"])
        self.assertTrue(transaction["removal_confirmed"])
        self.assertTrue(transaction["removal_durability_confirmed"])
        self.assertEqual(transaction["operation"], "upgrade")
        self.assertEqual(transaction["before_commit"], self.sha1)
        self.assertEqual(transaction["after_commit"], sha2)
        self.assertEqual(upgraded["releases"]["status"], "retained")
        self.assertTrue((self.data_root / "releases" / self.sha1).is_dir())
        self.assertEqual(
            (self.data_root / "releases" / f"{self.sha1}.json").read_bytes(),
            old_manifest,
        )
        self.assertTrue((self.data_root / "releases" / sha2).is_dir())
        for key, path in self._managed_paths().items():
            self.assertEqual(os.readlink(path), link_targets[key])
            self.assertEqual(upgraded[key]["status"], "unchanged")
        self.assertEqual(
            [
                path.name
                for path in self.data_root.iterdir()
                if path.name.startswith(".transaction.json.tmp-")
            ],
            [],
        )

        expected_rollback = self._serialized_state(self.sha1, sha2)
        rolled_back = self._rollback()

        self.assertTrue(rolled_back["ok"])
        self.assertFalse(rolled_back["no_op"])
        self.assertEqual(
            self._state_bytes(), expected_rollback
        )
        self.assertEqual(os.readlink(self.current), f"releases/{self.sha1}")
        self.assertFalse(os.path.lexists(journal_path))
        transaction = rolled_back["transaction"]
        self.assertEqual(transaction["status"], "finalized")
        self.assertTrue(transaction["finalized"])
        self.assertFalse(transaction["present"])
        self.assertTrue(transaction["ownership_verified"])
        self.assertTrue(transaction["removal_confirmed"])
        self.assertTrue(transaction["removal_durability_confirmed"])
        self.assertEqual(transaction["operation"], "rollback")
        self.assertEqual(transaction["before_commit"], sha2)
        self.assertEqual(transaction["after_commit"], self.sha1)
        for key, path in self._managed_paths().items():
            self.assertEqual(os.readlink(path), link_targets[key])
        for commit in (self.sha1, sha2):
            self.assertTrue((self.data_root / "releases" / commit).is_dir())
            self.assertTrue(
                (self.data_root / "releases" / f"{commit}.json").is_file()
            )

    def test_pending_valid_journal_blocks_all_lifecycle_operations_and_modes(self):
        active_commit, target_commit = self._prepare_guard_baseline()
        before_bytes = self._state_bytes()
        after_bytes = self._serialized_state(target_commit, active_commit)
        journal_path, payload = self._publish_pending_journal(
            active_commit, before_bytes, target_commit, after_bytes
        )
        before = snapshot_tree(self.home)

        self._assert_all_lifecycle_operations_blocked(
            active_commit,
            expected_status="valid",
            expected_operation="upgrade",
            expected_error_fragment="valid journal records upgrade",
        )

        self.assertEqual(snapshot_tree(self.home), before)
        self.assertEqual(journal_path.read_bytes(), payload)
        self.assertEqual(
            self.mod._inspect_transaction_journal(self.data_root)["kind"], "valid"
        )

    def test_pending_invalid_or_malformed_journal_blocks_lifecycle_operations(self):
        active_commit, _target_commit = self._prepare_guard_baseline()
        journal_path = self.data_root / "transaction.json"
        for label, raw in (
            ("invalid", b'{"schema_version": 1, "operation": "upgrade"}\n'),
            ("malformed", b"{not valid json\n"),
        ):
            with self.subTest(journal=label):
                if journal_path.exists() or journal_path.is_symlink():
                    journal_path.unlink()
                journal_path.write_bytes(raw)
                self._assert_all_lifecycle_operations_blocked(
                    active_commit,
                    expected_status="invalid",
                    expected_error_fragment="invalid journal",
                )
                self.assertEqual(journal_path.read_bytes(), raw)
                journal_path.unlink()

    def test_pending_symlink_or_nonregular_journal_blocks_lifecycle_operations(self):
        active_commit, _target_commit = self._prepare_guard_baseline()
        journal_path = self.data_root / "transaction.json"
        external = self.root / "foreign-journal.json"
        external.write_bytes(b"foreign journal\n")
        journal_path.symlink_to(external)
        self._assert_all_lifecycle_operations_blocked(
            active_commit,
            expected_status="invalid",
            expected_error_fragment="symlink",
        )
        self.assertTrue(journal_path.is_symlink())
        self.assertEqual(os.readlink(journal_path), str(external))
        self.assertEqual(external.read_bytes(), b"foreign journal\n")
        journal_path.unlink()
        journal_path.mkdir()
        (journal_path / "keep.txt").write_text("keep\n", encoding="utf-8")
        self._assert_all_lifecycle_operations_blocked(
            active_commit,
            expected_status="invalid",
            expected_error_fragment="not a regular file",
        )
        self.assertTrue(journal_path.is_dir())
        self.assertEqual(
            (journal_path / "keep.txt").read_text(encoding="utf-8"), "keep\n"
        )

    def test_uninspectable_pending_journal_blocks_lifecycle_operations(self):
        active_commit, target_commit = self._prepare_guard_baseline()
        before_bytes = self._state_bytes()
        after_bytes = self._serialized_state(target_commit, active_commit)
        journal_path, payload = self._publish_pending_journal(
            active_commit, before_bytes, target_commit, after_bytes
        )
        before = snapshot_tree(self.home)
        real_open = Path.open

        def failing_open(path, *args, **kwargs):
            if path == journal_path:
                raise PermissionError("simulated journal read failure")
            return real_open(path, *args, **kwargs)

        with patch.object(Path, "open", failing_open):
            self._assert_all_lifecycle_operations_blocked(
                active_commit,
                expected_status="inspection_error",
                expected_error_fragment="simulated journal read failure",
                snapshot_each=False,
            )

        self.assertEqual(snapshot_tree(self.home), before)
        self.assertEqual(journal_path.read_bytes(), payload)

    def test_status_reports_pending_journal_without_mutation_git_or_snapshot(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_bytes = self._state_bytes()
        journal_path, payload = self._publish_pending_journal(
            self.sha1,
            state_bytes,
            sha2,
            self._serialized_state(sha2, self.sha1),
        )
        before = snapshot_tree(self.home)

        with patch(
            "subprocess.run",
            side_effect=AssertionError("status must not invoke Git or harness"),
        ):
            status = self._status(repo_root=self.repo)

        self.assertEqual(snapshot_tree(self.home), before)
        self.assertEqual(journal_path.read_bytes(), payload)
        transaction = status["transaction"]
        self.assertEqual(transaction["path"], str(journal_path))
        self.assertEqual(transaction["status"], "valid")
        self.assertTrue(transaction["valid"])
        self.assertEqual(transaction["operation"], "upgrade")
        self.assertEqual(transaction["before_commit"], self.sha1)
        self.assertEqual(transaction["after_commit"], sha2)
        self.assertEqual(
            transaction["before_current_target"], f"releases/{self.sha1}"
        )
        self.assertEqual(
            transaction["after_current_target"], f"releases/{sha2}"
        )
        for key in (
            "raw",
            "journal",
            "state_bytes",
            "state_bytes_b64",
            "before",
            "after",
            "error",
        ):
            self.assertNotIn(key, transaction)
        serialized = json.dumps(status)
        self.assertNotIn(
            base64.b64encode(state_bytes).decode("ascii"), serialized
        )
        self.assertNotIn("state_bytes_b64", serialized)

        journal_path.write_bytes(b"{not valid json\n")
        before = snapshot_tree(self.home)
        with patch(
            "subprocess.run",
            side_effect=AssertionError("status must not invoke Git or harness"),
        ):
            malformed = self._status(repo_root=self.repo)
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertEqual(malformed["transaction"]["status"], "invalid")
        self.assertFalse(malformed["transaction"]["valid"])
        self.assertIn(
            "Malformed transaction journal JSON",
            malformed["transaction"]["error"],
        )
        self.assertNotIn("raw", malformed["transaction"])
        self.assertNotIn("journal", malformed["transaction"])

        external = self.root / "status-foreign-journal.json"
        external.write_bytes(b"foreign content\n")
        journal_path.unlink()
        journal_path.symlink_to(external)
        before = snapshot_tree(self.home)
        with patch(
            "subprocess.run",
            side_effect=AssertionError("status must not invoke Git or harness"),
        ):
            symlinked = self._status(repo_root=self.repo)
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertEqual(symlinked["transaction"]["status"], "invalid")
        self.assertIn("symlink", symlinked["transaction"]["error"])
        self.assertTrue(journal_path.is_symlink())
        self.assertEqual(external.read_bytes(), b"foreign content\n")

    def test_upgrade_materialization_preserves_typed_diagnostics(self):
        self._install()
        self._write_and_commit("README.txt", "v2\n", "second")
        before = snapshot_tree(self.home)
        cases = (
            (
                self.mod.ReleaseUnavailableError,
                "unavailable",
                "simulated unavailable target",
            ),
            (self.mod.ReleaseInvalidError, "invalid", "simulated invalid target"),
            (
                self.mod.ReleaseInspectionError,
                "inspection_error",
                "simulated inspection target",
            ),
            (
                self.mod.ReleaseError,
                "materialization_error",
                "simulated generic materialization failure",
            ),
        )
        for error_class, expected_status, message in cases:
            with self.subTest(status=expected_status):
                with patch.object(
                    self.mod,
                    "materialize_release",
                    side_effect=error_class(message),
                ):
                    result = self._upgrade()
                self.assertFalse(result["ok"])
                self.assertEqual(result["target"]["status"], expected_status)
                self.assertEqual(result["release"]["status"], expected_status)
                self.assertIn(message, result["error"])
                self.assertIn(message, result["target"]["error"])
                self.assertIn("Failed to materialize", result["error"])
                self.assertIs(result["local_changed"], False)
                self.assertEqual(snapshot_tree(self.home), before)
        self.assertNotIn("corrupt", result["error"].lower())
        self.assertEqual(result["target"]["status"], "materialization_error")

    def test_redundant_inherited_history_is_diagnosed_without_rewriting(self):
        self._install()
        state_path = self.data_root / "state.json"
        state_before = self._write_state_file(
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": self.sha1,
            }
        ).read_bytes()
        current_before = os.readlink(self.current)
        paths = self._managed_paths()
        link_targets = {key: os.readlink(path) for key, path in paths.items()}
        before = snapshot_tree(self.home)

        status = self._status()
        self.assertEqual(status["state"]["history_status"], "redundant")
        self.assertIn("redundant", status["state"]["history_error"])
        self.assertEqual(
            status["state"]["rollback_target"]["status"], "redundant_history"
        )
        self.assertFalse(status["state"]["previous_commit_available"])
        self.assertEqual(snapshot_tree(self.home), before)

        noop_upgrade = self._upgrade()
        self.assertTrue(noop_upgrade["ok"])
        self.assertTrue(noop_upgrade["no_op"])
        self.assertEqual(noop_upgrade["state"]["status"], "unchanged")
        self.assertEqual(noop_upgrade["state"]["history_status"], "redundant")
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(snapshot_tree(self.home), before)

        noop_rollback = self._rollback(commit=self.sha1)
        self.assertTrue(noop_rollback["ok"])
        self.assertTrue(noop_rollback["no_op"])
        self.assertEqual(noop_rollback["state"]["status"], "unchanged")
        self.assertEqual(noop_rollback["state"]["history_status"], "redundant")
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(snapshot_tree(self.home), before)

        default_rollback = self._rollback()
        self.assertFalse(default_rollback["ok"])
        self.assertEqual(default_rollback["target"]["reason"], "redundant_history")
        self.assertEqual(default_rollback["target"]["history_status"], "redundant")
        self.assertIn("redundant", default_rollback["error"])
        self.assertIn("previous commit equals active commit", default_rollback["error"])
        self.assertEqual(default_rollback["state"]["history_status"], "redundant")
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(os.readlink(self.current), current_before)
        for key, path in paths.items():
            self.assertEqual(os.readlink(path), link_targets[key])
        self.assertEqual(snapshot_tree(self.home), before)

        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        upgraded = self._upgrade()
        self.assertTrue(upgraded["ok"])
        self.assertNotEqual(
            upgraded["state"]["active_commit"],
            upgraded["state"]["previous_commit"],
        )
        self.assertEqual(upgraded["state"]["active_commit"], sha2)
        self.assertEqual(upgraded["state"]["previous_commit"], self.sha1)
        self.assertEqual(
            json.loads(state_path.read_text(encoding="utf-8")),
            {
                "schema_version": 1,
                "active_commit": sha2,
                "previous_commit": self.sha1,
            },
        )

    def test_switch_state_failure_preserves_foreign_current_path(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        state_before = self._state_bytes()

        def failing_publish_state(state_path, payload):
            self.current.unlink()
            self.current.symlink_to("releases/foreign")
            raise OSError("simulated state publication failure")

        with patch.object(
            self.mod, "_publish_state_bytes", side_effect=failing_publish_state
        ):
            result = self._upgrade()

        self.assertFalse(result["ok"])
        self.assertEqual(result["original_error"], "simulated state publication failure")
        self.assertIn("simulated state publication failure", result["error"])
        self.assertNotIn("Refusing to overwrite", result["error"])
        self.assertEqual(result["current"]["status"], "unexpected_target")
        self.assertEqual(result["current"]["observed_target"], "releases/foreign")
        self.assertEqual(self._state_bytes(), state_before)
        self.assertTrue(self.current.is_symlink())
        self.assertEqual(os.readlink(self.current), "releases/foreign")
        self.assertTrue(result["transaction"]["present"])
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["before"]["state_bytes"], state_before)
        self.assertNotIn("recovery", result)
        self.assertNotIn("restoration_failures", result)

    def test_dry_run_upgrade_and_rollback_do_not_mutate(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        before = snapshot_tree(self.home)

        preview = self._upgrade(dry_run=True, agy_bin=str(self.fake_agy))

        self.assertTrue(preview["ok"])
        self.assertEqual(preview["release"]["status"], "planned")
        self.assertFalse(preview["release"]["valid"])
        self.assertFalse(preview["release"]["validated"])
        self.assertFalse(preview["release"]["materialized"])
        self.assertTrue(preview["release"]["prospective"])
        self.assertEqual(preview["target"]["status"], "planned")
        self.assertEqual(preview["state"]["active_commit"], sha2)
        self.assertEqual(preview["state"]["previous_commit"], self.sha1)
        self.assertEqual(preview["current"]["target"], f"releases/{sha2}")
        self.assertEqual(preview["current"]["status"], "linked")
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertFalse((self.data_root / "releases" / sha2).exists())
        self.assertFalse(self.agy_log.exists())

        self.mod.materialize_release(
            repo_root=self.repo, data_root=self.data_root, commit=sha2
        )
        before = snapshot_tree(self.home)

        materialized_preview = self._upgrade(dry_run=True)

        self.assertTrue(materialized_preview["ok"])
        self.assertEqual(materialized_preview["release"]["status"], "valid")
        self.assertTrue(materialized_preview["release"]["valid"])
        self.assertTrue(materialized_preview["release"]["validated"])
        self.assertTrue(materialized_preview["release"]["materialized"])
        self.assertTrue(materialized_preview["release"]["reused"])
        self.assertFalse(materialized_preview["release"]["prospective"])
        self.assertEqual(materialized_preview["target"]["status"], "available")
        self.assertEqual(snapshot_tree(self.home), before)

        self._upgrade()
        before = snapshot_tree(self.home)

        rollback_preview = self._rollback(
            dry_run=True, agy_bin=str(self.fake_agy)
        )

        self.assertTrue(rollback_preview["ok"])
        self.assertEqual(rollback_preview["release"]["status"], "valid")
        self.assertEqual(rollback_preview["target"]["status"], "available")
        self.assertEqual(rollback_preview["state"]["active_commit"], self.sha1)
        self.assertEqual(rollback_preview["state"]["previous_commit"], sha2)
        self.assertEqual(rollback_preview["current"]["target"], f"releases/{self.sha1}")
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertFalse(self.agy_log.exists())

    def test_switch_explicit_skip_reports_skip_and_never_invokes_agy(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")

        upgraded = self._upgrade(agy_bin=str(self.fake_agy))
        self.assertTrue(upgraded["ok"])
        self.assertEqual(upgraded["antigravity_plugin"]["status"], "skipped_by_flag")
        self.assertEqual(
            upgraded["antigravity_plugin"]["reason"], "skipped_by_flag"
        )
        self.assertTrue(upgraded["antigravity_skipped"])
        rolled = self._rollback(agy_bin=str(self.fake_agy))
        self.assertTrue(rolled["ok"])
        self.assertEqual(rolled["antigravity_plugin"]["status"], "skipped_by_flag")
        self.assertEqual(rolled["antigravity_plugin"]["reason"], "skipped_by_flag")
        self.assertEqual(rolled["state"]["active_commit"], self.sha1)
        self.assertEqual(rolled["state"]["previous_commit"], sha2)
        self.assertFalse(self.agy_log.exists())

    def test_cli_upgrade_and_rollback_parsing_and_failure_exit_codes(self):
        parser = self.mod.build_parser()
        for command in ("upgrade", "rollback"):
            args = parser.parse_args(
                [
                    command,
                    "--home",
                    str(self.home),
                    "--bin-dir",
                    str(self.root / "bin"),
                    "--agy-bin",
                    "agy-custom",
                    "--skip-agy",
                    "--dry-run",
                    "--commit",
                    self.sha1,
                ]
            )
            self.assertEqual(args.command, command)
            self.assertEqual(args.home, self.home)
            self.assertEqual(args.bin_dir, self.root / "bin")
            self.assertEqual(args.agy_bin, "agy-custom")
            self.assertTrue(args.skip_agy_plugin)
            self.assertTrue(args.dry_run)
            self.assertEqual(args.commit, self.sha1)
        alias = parser.parse_args(["upgrade", "--skip-agy-plugin"])
        self.assertTrue(alias.skip_agy_plugin)

        self._install()
        before = snapshot_tree(self.home)

        invalid_commit = subprocess.run(
            [
                sys.executable,
                str(INSTALL_PY),
                "upgrade",
                "--skip-agy",
                "--home",
                str(self.home),
                "--commit",
                "HEAD",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(invalid_commit.returncode, 1)
        self.assertIn("ERROR", invalid_commit.stderr)
        self.assertEqual(snapshot_tree(self.home), before)

        rollback_cli = subprocess.run(
            [
                sys.executable,
                str(INSTALL_PY),
                "rollback",
                "--skip-agy",
                "--home",
                str(self.home),
                "--dry-run",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(rollback_cli.returncode, 1)
        payload = json.loads(rollback_cli.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["target"]["reason"], "no_previous_commit")
        self.assertEqual(snapshot_tree(self.home), before)

    def test_status_and_uninstall_work_after_upgrade(self):
        self._install()
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        self._upgrade()

        status = self._status()
        self.assertEqual(status["state"]["status"], "valid")
        self.assertTrue(status["state"]["consistent"])
        self.assertEqual(status["state"]["active_commit"], sha2)
        self.assertEqual(status["state"]["previous_commit"], self.sha1)
        self.assertEqual(status["state"]["rollback_target"]["status"], "available")
        self.assertEqual(status["current"]["status"], "installed")

        uninstalled = self._uninstall()
        self.assertTrue(uninstalled["ok"])
        self.assertFalse(os.path.lexists(self.current))
        self.assertFalse(os.path.lexists(self.data_root / "state.json"))
        self.assertTrue((self.data_root / "releases" / self.sha1).is_dir())
        self.assertTrue((self.data_root / "releases" / sha2).is_dir())


class TransactionJournalTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_installer()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.data_root = self.home / ".local" / "share" / "superpowers-hybrid"
        self.data_root.mkdir(parents=True)
        self.journal_path = self.data_root / "transaction.json"
        self.sha_a = "a" * 40
        self.sha_b = "b" * 40
        self.sha_c = "c" * 40
        self.target_a = f"releases/{self.sha_a}"
        self.target_b = f"releases/{self.sha_b}"

    def tearDown(self):
        self.tmp.cleanup()

    def _state_dict(self, active, previous=None):
        return {
            "schema_version": 1,
            "active_commit": active,
            "previous_commit": previous,
        }

    def _state_bytes(
        self, active, previous=None, *, indent=2, sort_keys=True, suffix="\n"
    ):
        return (
            json.dumps(
                self._state_dict(active, previous),
                indent=indent,
                sort_keys=sort_keys,
            )
            + suffix
        ).encode("utf-8")

    def _shape_journal(
        self,
        *,
        operation="upgrade",
        schema=1,
        before_target=None,
        after_target=None,
        before_bytes=None,
        after_bytes=None,
    ):
        if before_bytes is None:
            before_bytes = self._state_bytes(self.sha_a, None)
        if after_bytes is None:
            after_bytes = self._state_bytes(self.sha_b, self.sha_a)
        return {
            "schema_version": schema,
            "operation": operation,
            "before": {
                "current_target": (
                    self.target_a if before_target is None else before_target
                ),
                "state_bytes_b64": base64.b64encode(before_bytes).decode("ascii"),
            },
            "after": {
                "current_target": (
                    self.target_b if after_target is None else after_target
                ),
                "state_bytes_b64": base64.b64encode(after_bytes).decode("ascii"),
            },
        }

    def _valid_journal(self, **kwargs):
        return self.mod._build_transaction_journal(
            kwargs.get("operation", "upgrade"),
            kwargs.get("before_target", self.target_a),
            kwargs.get(
                "before_bytes", self._state_bytes(self.sha_a, None)
            ),
            kwargs.get("after_target", self.target_b),
            kwargs.get(
                "after_bytes", self._state_bytes(self.sha_b, self.sha_a)
            ),
        )

    def _write_raw(self, raw, root=None):
        target = (
            self.journal_path
            if root is None
            else Path(root) / "transaction.json"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(raw, bytes):
            payload = raw
        elif isinstance(raw, str):
            payload = raw.encode("utf-8")
        else:
            payload = json.dumps(raw).encode("utf-8")
        target.write_bytes(payload)
        return target

    def _temp_entries(self, root=None):
        directory = self.data_root if root is None else Path(root)
        return [
            path.name
            for path in directory.iterdir()
            if path.name.startswith(".transaction.json.tmp-")
        ]

    def test_valid_upgrade_and_rollback_round_trip_exact_state_bytes(self):
        before_bytes = self._state_bytes(self.sha_a, self.sha_c)
        after_bytes = self._state_bytes(self.sha_b, self.sha_a)
        for operation in ("upgrade", "rollback"):
            with self.subTest(operation=operation):
                root = self.root / f"data-{operation}"
                root.mkdir()
                journal = self.mod._build_transaction_journal(
                    operation,
                    self.target_a,
                    before_bytes,
                    self.target_b,
                    after_bytes,
                    path=root / "transaction.json",
                )
                self.assertEqual(journal["schema_version"], 1)
                self.assertEqual(
                    set(journal),
                    {"schema_version", "operation", "before", "after"},
                )
                self.assertEqual(
                    set(journal["before"]),
                    {"current_target", "state_bytes"},
                )
                self.assertEqual(journal["before"]["state_bytes"], before_bytes)
                self.assertEqual(journal["after"]["state_bytes"], after_bytes)
                self.mod._publish_transaction_journal(root, journal)
                path = root / "transaction.json"
                self.assertTrue(path.is_file())
                self.assertFalse(path.is_symlink())
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertFalse((root / "releases").exists())
                self.assertEqual(self._temp_entries(root), [])

                inspected = self.mod._inspect_transaction_journal(root)
                self.assertEqual(inspected["kind"], "valid")
                self.assertIsNone(inspected["error"])
                self.assertEqual(inspected["raw"], path.read_bytes())
                valid = inspected["journal"]
                self.assertEqual(
                    set(valid),
                    {"schema_version", "operation", "before", "after"},
                )
                self.assertEqual(valid["operation"], operation)
                self.assertEqual(
                    set(valid["before"]),
                    {"current_target", "state_bytes"},
                )
                self.assertEqual(
                    set(valid["after"]),
                    {"current_target", "state_bytes"},
                )
                self.assertEqual(
                    valid["before"]["current_target"], self.target_a
                )
                self.assertEqual(
                    valid["after"]["current_target"], self.target_b
                )
                self.assertEqual(valid["before"]["state_bytes"], before_bytes)
                self.assertEqual(valid["after"]["state_bytes"], after_bytes)
                self.assertEqual(
                    self.mod._parse_state_bytes(
                        valid["before"]["state_bytes"],
                        Path(f"{path} (before snapshot)"),
                    ),
                    self._state_dict(self.sha_a, self.sha_c),
                )
                self.assertEqual(
                    self.mod._parse_state_bytes(
                        valid["after"]["state_bytes"],
                        Path(f"{path} (after snapshot)"),
                    ),
                    self._state_dict(self.sha_b, self.sha_a),
                )

                published = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(
                    set(published), {"schema_version", "operation", "before", "after"}
                )
                self.assertEqual(
                    set(published["before"]),
                    {"current_target", "state_bytes_b64"},
                )
                self.assertEqual(published["operation"], operation)
                self.assertEqual(
                    base64.b64decode(published["before"]["state_bytes_b64"]),
                    before_bytes,
                )
                self.assertEqual(
                    base64.b64decode(published["after"]["state_bytes_b64"]),
                    after_bytes,
                )

    def test_noncanonical_valid_state_json_bytes_are_preserved(self):
        before_bytes = (
            b'{ "previous_commit" : null,\n'
            b'  "active_commit" : "' + self.sha_a.encode() + b'", '
            b'"schema_version": 1 }'
        )
        after_bytes = (
            b'{"active_commit": "' + self.sha_b.encode() + b'",'
            b'"schema_version": 1,"previous_commit": "' + self.sha_a.encode() + b'"}'
        )
        self.assertNotEqual(
            before_bytes.decode("utf-8"),
            json.dumps(self._state_dict(self.sha_a, None), indent=2) + "\n",
        )
        journal = self.mod._build_transaction_journal(
            "upgrade",
            self.target_a,
            before_bytes,
            self.target_b,
            after_bytes,
        )
        self.mod._publish_transaction_journal(self.data_root, journal)
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        valid = inspected["journal"]
        self.assertEqual(valid["before"]["state_bytes"], before_bytes)
        self.assertEqual(valid["after"]["state_bytes"], after_bytes)
        self.assertNotEqual(valid["before"]["state_bytes"], b"{}")
        self.assertNotIn(b"\n", after_bytes)

        republished = self.mod._serialize_transaction_journal(
            valid, self.journal_path
        )
        schema = json.loads(republished)
        self.assertEqual(
            base64.b64decode(schema["before"]["state_bytes_b64"]),
            before_bytes,
        )
        self.assertEqual(
            base64.b64decode(schema["after"]["state_bytes_b64"]),
            after_bytes,
        )

    def test_serializer_rejects_wire_and_derived_internal_representations(self):
        journal = self._valid_journal()
        encoded_before = base64.b64encode(journal["before"]["state_bytes"]).decode(
            "ascii"
        )
        payload = self.mod._serialize_transaction_journal(journal, self.journal_path)
        wire = json.loads(payload)
        self.assertEqual(wire["before"]["state_bytes_b64"], encoded_before)
        self.assertEqual(
            set(wire["before"]), {"current_target", "state_bytes_b64"}
        )

        before = journal["before"]
        after = journal["after"]
        variants = [
            (
                "conflicting derived base64",
                {
                    **journal,
                    "before": {**before, "state_bytes_b64": encoded_before},
                },
                "unexpected: state_bytes_b64",
            ),
            (
                "conflicting decoded state",
                {
                    **journal,
                    "before": {
                        **before,
                        "state": self._state_dict(self.sha_a, None),
                    },
                },
                "unexpected: state",
            ),
            (
                "persistent wire snapshot passed to serializer",
                {
                    **journal,
                    "before": {
                        "current_target": before["current_target"],
                        "state_bytes_b64": encoded_before,
                    },
                },
                "missing: state_bytes",
            ),
            (
                "unexpected top-level field",
                {**journal, "state_bytes_b64": encoded_before},
                "unexpected: state_bytes_b64",
            ),
            (
                "non-bytes authoritative content",
                {**journal, "after": {**after, "state_bytes": encoded_before}},
                "must be bytes",
            ),
        ]
        for label, candidate, pattern in variants:
            with self.subTest(label=label):
                with self.assertRaises(self.mod.JournalInvalidError) as ctx:
                    self.mod._serialize_transaction_journal(
                        candidate, self.journal_path
                    )
                self.assertIn(pattern, str(ctx.exception))
        self.assertFalse(self.journal_path.exists())

    def test_redundant_inherited_before_history_is_valid(self):
        before_bytes = self._state_bytes(self.sha_a, self.sha_a)
        after_bytes = self._state_bytes(self.sha_b, self.sha_a)
        journal = self.mod._build_transaction_journal(
            "upgrade",
            self.target_a,
            before_bytes,
            self.target_b,
            after_bytes,
        )
        self.mod._publish_transaction_journal(self.data_root, journal)
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        valid = inspected["journal"]
        parsed = self.mod._parse_state_bytes(
            valid["before"]["state_bytes"], self.journal_path
        )
        self.assertEqual(parsed["previous_commit"], self.sha_a)
        self.assertEqual(parsed["active_commit"], self.sha_a)
        self.assertEqual(valid["before"]["state_bytes"], before_bytes)

    def test_noop_and_inconsistent_transitions_are_rejected(self):
        before_bytes = self._state_bytes(self.sha_a, None)
        after_bytes = self._state_bytes(self.sha_b, self.sha_a)
        cases = [
            (
                "noop",
                "upgrade",
                self.target_a,
                before_bytes,
                self.target_a,
                self._state_bytes(self.sha_a, self.sha_a),
                "does not change active_commit",
            ),
            (
                "before target mismatch",
                "upgrade",
                self.target_b,
                before_bytes,
                self.target_b,
                after_bytes,
                "Before current_target",
            ),
            (
                "after target mismatch",
                "upgrade",
                self.target_a,
                before_bytes,
                self.target_a,
                after_bytes,
                "After current_target",
            ),
            (
                "after previous None",
                "upgrade",
                self.target_a,
                before_bytes,
                self.target_b,
                self._state_bytes(self.sha_b, None),
                "After previous_commit",
            ),
            (
                "after previous wrong",
                "upgrade",
                self.target_a,
                before_bytes,
                self.target_b,
                self._state_bytes(self.sha_b, self.sha_c),
                "After previous_commit",
            ),
        ]
        for (
            name,
            operation,
            before_target,
            bbytes,
            after_target,
            after_value,
            pattern,
        ) in cases:
            with self.subTest(case=name):
                with self.assertRaisesRegex(
                    self.mod.JournalInvalidError, pattern
                ):
                    self.mod._build_transaction_journal(
                        operation,
                        before_target,
                        bbytes,
                        after_target,
                        after_value,
                    )
        bad_journal = {
            "schema_version": 1,
            "operation": "upgrade",
            "before": {
                "current_target": self.target_a,
                "state_bytes": before_bytes,
            },
            "after": {
                "current_target": self.target_a,
                "state_bytes": self._state_bytes(self.sha_a, self.sha_a),
            },
        }
        with self.assertRaisesRegex(
            self.mod.JournalInvalidError, "does not change active_commit"
        ):
            self.mod._publish_transaction_journal(self.data_root, bad_journal)
        self.assertFalse(self.journal_path.exists())
        self.assertEqual(self._temp_entries(), [])

    def test_strict_schema_type_and_duplicate_key_validation(self):
        base = self._shape_journal()
        b64_before = base["before"]["state_bytes_b64"]

        def variant(mutate):
            data = json.loads(json.dumps(base))
            mutate(data)
            return data

        invalid_cases = [
            ("invalid utf8", b"\xff\xfe", "UTF-8"),
            ("malformed json", b"{", "Malformed transaction journal JSON"),
            (
                "duplicate top key",
                '{"schema_version": 1, "schema_version": 1, '
                '"operation": "upgrade", "before": {}, "after": {}}',
                "Duplicate key",
            ),
            (
                "duplicate nested key",
                '{"schema_version": 1, "operation": "upgrade", "before": '
                '{"current_target": "' + self.target_a + '", '
                '"current_target": "' + self.target_a + '", '
                '"state_bytes_b64": "' + b64_before + '"}, "after": '
                + json.dumps(base["after"])
                + "}",
                "Duplicate key",
            ),
            ("missing field", variant(lambda d: d.pop("after")), "missing: after"),
            (
                "unexpected top field",
                variant(lambda d: d.__setitem__("extra", 1)),
                "unexpected: extra",
            ),
            (
                "unexpected snapshot field",
                variant(lambda d: d["before"].__setitem__("extra", 1)),
                "Invalid before snapshot structure",
            ),
            (
                "schema version 2",
                variant(lambda d: d.__setitem__("schema_version", 2)),
                "schema version",
            ),
            (
                "schema version string",
                variant(lambda d: d.__setitem__("schema_version", "1")),
                "schema version",
            ),
            (
                "schema version bool",
                variant(lambda d: d.__setitem__("schema_version", True)),
                "schema version",
            ),
            (
                "unsupported operation",
                variant(lambda d: d.__setitem__("operation", "install")),
                "operation",
            ),
            (
                "operation wrong type",
                variant(lambda d: d.__setitem__("operation", 123)),
                "operation",
            ),
            (
                "before wrong type",
                variant(lambda d: d.__setitem__("before", [])),
                "Before snapshot",
            ),
            (
                "after wrong type",
                variant(lambda d: d.__setitem__("after", "x")),
                "After snapshot",
            ),
            (
                "current target uppercase",
                variant(
                    lambda d: d["before"].__setitem__(
                        "current_target", f"releases/{self.sha_a.upper()}"
                    )
                ),
                "current_target",
            ),
            (
                "current target short sha",
                variant(
                    lambda d: d["before"].__setitem__(
                        "current_target", "releases/abc"
                    )
                ),
                "current_target",
            ),
            (
                "current target absolute",
                variant(
                    lambda d: d["before"].__setitem__(
                        "current_target", f"/{self.target_a}"
                    )
                ),
                "current_target",
            ),
            (
                "current target trailing slash",
                variant(
                    lambda d: d["before"].__setitem__(
                        "current_target", f"{self.target_a}/"
                    )
                ),
                "current_target",
            ),
            (
                "current target nested path",
                variant(
                    lambda d: d["before"].__setitem__(
                        "current_target", f"{self.target_a}/extra"
                    )
                ),
                "current_target",
            ),
            (
                "current target wrong prefix",
                variant(
                    lambda d: d["before"].__setitem__(
                        "current_target", f"other/{self.sha_a}"
                    )
                ),
                "current_target",
            ),
            (
                "current target wrong type",
                variant(lambda d: d["before"].__setitem__("current_target", 1)),
                "current_target",
            ),
            (
                "base64 wrong type",
                variant(lambda d: d["before"].__setitem__("state_bytes_b64", 1)),
                "state_bytes_b64",
            ),
        ]
        for label, raw, pattern in invalid_cases:
            with self.subTest(label=label):
                self._write_raw(raw)
                before = self.journal_path.read_bytes()
                result = self.mod._inspect_transaction_journal(self.data_root)
                self.assertEqual(result["kind"], "invalid", result)
                self.assertIsNone(result["journal"])
                self.assertIn(pattern, result["error"])
                self.assertEqual(self.journal_path.read_bytes(), before)

    def test_invalid_and_noncanonical_base64_are_rejected(self):
        # Find a valid state byte string whose Base64 ends in padding.
        padded_state = None
        for extra in ("", " ", "  "):
            candidate = self._state_bytes(
                self.sha_a, None, suffix="\n" + extra
            )
            encoded = base64.b64encode(candidate).decode("ascii")
            if encoded.endswith("="):
                padded_state = candidate
                canonical_padded = encoded
                break
        self.assertIsNotNone(padded_state)
        base = self._shape_journal(before_bytes=padded_state)
        canonical = base["before"]["state_bytes_b64"]
        self.assertEqual(canonical, canonical_padded)

        def with_before_b64(value):
            data = json.loads(json.dumps(base))
            data["before"]["state_bytes_b64"] = value
            return data

        alphabet = (
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
        )
        if canonical_padded.endswith("=="):
            idx = len(canonical_padded) - 3
        else:
            idx = len(canonical_padded) - 2
        alt_char = alphabet[(alphabet.index(canonical_padded[idx]) + 1) % 64]
        noncanonical_padding = (
            canonical_padded[:idx] + alt_char + canonical_padded[idx + 1:]
        )
        self.assertNotEqual(noncanonical_padding, canonical_padded)
        self.assertEqual(
            base64.b64decode(noncanonical_padding, validate=True),
            padded_state,
        )

        invalid_values = [
            "not base64!",
            canonical + "\n",
            canonical + " ",
            canonical.rstrip("="),
            canonical + "=",
            noncanonical_padding,
        ]
        for index, value in enumerate(invalid_values):
            with self.subTest(index=index, value=value):
                self._write_raw(with_before_b64(value))
                result = self.mod._inspect_transaction_journal(self.data_root)
                self.assertEqual(result["kind"], "invalid", result)
                self.assertIn("Base64", result["error"])

    def test_invalid_decoded_state_snapshots_are_rejected(self):
        base = self._shape_journal()
        before_state = self._state_dict(self.sha_a, None)
        invalid_snapshots = [
            ("not json", b"not json"),
            ("not object", b"[]"),
            (
                "unsupported schema",
                json.dumps({**before_state, "schema_version": 2}).encode(),
            ),
            (
                "duplicate state key",
                (
                    '{"schema_version": 1, "schema_version": 1, '
                    f'"active_commit": "{self.sha_a}", "previous_commit": null}}'
                ).encode(),
            ),
            (
                "missing state key",
                json.dumps(
                    {"schema_version": 1, "active_commit": self.sha_a}
                ).encode(),
            ),
            (
                "uppercase active commit",
                json.dumps(
                    {
                        **before_state,
                        "active_commit": self.sha_a.upper(),
                    }
                ).encode(),
            ),
            (
                "invalid previous commit",
                json.dumps({**before_state, "previous_commit": "abc"}).encode(),
            ),
            (
                "extra state key",
                json.dumps({**before_state, "extra": 1}).encode(),
            ),
            (
                "bool state schema",
                json.dumps({**before_state, "schema_version": True}).encode(),
            ),
        ]
        for label, raw_state in invalid_snapshots:
            with self.subTest(label=label):
                journal = json.loads(json.dumps(base))
                journal["before"]["state_bytes_b64"] = base64.b64encode(
                    raw_state
                ).decode("ascii")
                self._write_raw(journal)
                result = self.mod._inspect_transaction_journal(self.data_root)
                self.assertEqual(result["kind"], "invalid", result)
                self.assertIn("state snapshot", result["error"])

    def test_deeply_nested_json_content_is_classified_invalid(self):
        nested = b"[" * 100000 + b"]" * 100000
        self.assertLessEqual(len(nested), self.mod.MAX_STATE_SNAPSHOT_BYTES)
        state_path = self.data_root / "state.json"
        state_path.write_bytes(nested)
        state_result = self.mod._inspect_state(self.data_root)
        self.assertEqual(state_result["kind"], "invalid")
        self.assertIn("Malformed state JSON", state_result["error"])
        self.assertRegex(
            state_result["error"].lower(), r"recursion|stack overflow"
        )
        state_path.unlink()

        self._write_raw(nested)
        journal_result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(journal_result["kind"], "invalid")
        self.assertIn("Malformed transaction journal JSON", journal_result["error"])
        self.assertRegex(
            journal_result["error"].lower(), r"recursion|stack overflow"
        )

        journal = self._shape_journal(before_bytes=nested)
        self._write_raw(journal)
        snapshot_result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(snapshot_result["kind"], "invalid")
        self.assertIn("Invalid before state snapshot", snapshot_result["error"])
        self.assertRegex(
            snapshot_result["error"].lower(), r"recursion|stack overflow"
        )

    def test_integer_conversion_limit_is_classified_invalid(self):
        get_limit = getattr(sys, "get_int_max_str_digits", None)
        limit = get_limit() if get_limit is not None else 0
        state_path = self.data_root / "state.json"
        if limit:
            digits = "9" * (limit + 10)
            self.assertLess(len(digits), self.mod.MAX_STATE_SNAPSHOT_BYTES)
            invalid_state = (
                '{"schema_version": 1, "active_commit": "'
                + self.sha_a
                + '", "previous_commit": '
                + digits
                + "}"
            ).encode("utf-8")
            state_path.write_bytes(invalid_state)
            state_result = self.mod._inspect_state(self.data_root)
            self.assertEqual(state_result["kind"], "invalid")
            self.assertIn("Malformed state JSON", state_result["error"])
            self.assertIn("limit", state_result["error"].lower())
            state_path.unlink()

            journal = self._shape_journal(before_bytes=invalid_state)
            self._write_raw(journal)
            snapshot_result = self.mod._inspect_transaction_journal(self.data_root)
            self.assertEqual(snapshot_result["kind"], "invalid")
            self.assertIn("Invalid before state snapshot", snapshot_result["error"])
            self.assertIn("limit", snapshot_result["error"].lower())

            raw_journal = (
                b'{"schema_version": '
                + digits.encode("ascii")
                + b', "operation": "upgrade", "before": {}, "after": {}}'
            )
            self._write_raw(raw_journal)
            journal_result = self.mod._inspect_transaction_journal(self.data_root)
            self.assertEqual(journal_result["kind"], "invalid")
            self.assertIn(
                "Malformed transaction journal JSON", journal_result["error"]
            )
            self.assertIn("limit", journal_result["error"].lower())
            return

        state_path.write_bytes(self._state_bytes(self.sha_a, None))
        with patch.object(
            self.mod.json,
            "loads",
            side_effect=ValueError("simulated integer conversion limit"),
        ):
            state_result = self.mod._inspect_state(self.data_root)
        self.assertEqual(state_result["kind"], "invalid")
        self.assertIn("simulated integer conversion limit", state_result["error"])

        self._write_raw(self._shape_journal())
        with patch.object(
            self.mod.json,
            "loads",
            side_effect=ValueError("simulated journal integer conversion limit"),
        ):
            journal_result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(journal_result["kind"], "invalid")
        self.assertIn(
            "simulated journal integer conversion limit", journal_result["error"]
        )

        real_loads = self.mod.json.loads
        calls = {"count": 0}

        def failing_snapshot_load(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise ValueError("simulated snapshot integer conversion limit")
            return real_loads(*args, **kwargs)

        with patch.object(
            self.mod.json, "loads", side_effect=failing_snapshot_load
        ):
            snapshot_result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(snapshot_result["kind"], "invalid")
        self.assertIn("Invalid before state snapshot", snapshot_result["error"])
        self.assertIn(
            "simulated snapshot integer conversion limit",
            snapshot_result["error"],
        )

    def test_oversized_journal_and_decoded_snapshot_are_rejected(self):
        self._write_raw(b" " * (self.mod.MAX_JOURNAL_BYTES + 1))
        with patch.object(
            Path,
            "open",
            side_effect=AssertionError("must reject oversized journal before reading"),
        ):
            result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(result["kind"], "invalid")
        self.assertIn("maximum size", result["error"])
        self.assertIn("Transaction journal", result["error"])

        base_state = self._state_bytes(self.sha_a, None)
        oversized_state = base_state + b" " * (
            self.mod.MAX_STATE_SNAPSHOT_BYTES - len(base_state) + 1
        )
        journal = self._shape_journal(before_bytes=oversized_state)
        self._write_raw(journal)
        result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(result["kind"], "invalid")
        self.assertIn("exceeds maximum decoded size", result["error"])

        with self.assertRaisesRegex(
            self.mod.JournalInvalidError, "exceeds maximum decoded size"
        ):
            self.mod._build_transaction_journal(
                "upgrade",
                self.target_a,
                oversized_state,
                self.target_b,
                self._state_bytes(self.sha_b, self.sha_a),
            )

    def test_missing_journal_versus_inspection_failure(self):
        missing_root = self.root / "missing-data-root"
        result = self.mod._inspect_transaction_journal(missing_root)
        self.assertEqual(result["kind"], "absent")
        self.assertIsNone(result["journal"])
        self.assertIsNone(result["error"])
        self.assertEqual(result["path"], missing_root / "transaction.json")
        self.assertFalse(missing_root.exists())

        result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(result["kind"], "absent")
        self.assertFalse(self.journal_path.exists())

        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == self.journal_path:
                raise PermissionError("simulated journal lstat failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(result["kind"], "inspection_error")
        self.assertIsNone(result["journal"])
        self.assertIn("simulated journal lstat failure", result["error"])

    def test_foreign_symlink_and_nonregular_journal_are_invalid(self):
        external = self.root / "external-journal.json"
        external.write_bytes(b"external foreign content")
        self.journal_path.symlink_to(external)
        before = snapshot_tree(self.home)
        result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(result["kind"], "invalid")
        self.assertIn("symlink", result["error"])
        self.assertEqual(snapshot_tree(self.home), before)
        with self.assertRaises((self.mod.JournalExistsError, FileExistsError)):
            self.mod._publish_transaction_journal(
                self.data_root, self._valid_journal()
            )
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertEqual(external.read_bytes(), b"external foreign content")
        self.assertTrue(self.journal_path.is_symlink())

        dir_root = self.root / "dir-root"
        dir_journal = dir_root / "transaction.json"
        dir_journal.mkdir(parents=True)
        result = self.mod._inspect_transaction_journal(dir_root)
        self.assertEqual(result["kind"], "invalid")
        self.assertIn("regular file", result["error"])
        with self.assertRaises((self.mod.JournalExistsError, FileExistsError)):
            self.mod._publish_transaction_journal(
                dir_root, self._valid_journal()
            )
        self.assertTrue(dir_journal.is_dir())
        self.assertEqual(self._temp_entries(dir_root), [])

        fifo_root = self.root / "fifo-root"
        fifo_root.mkdir()
        os.mkfifo(fifo_root / "transaction.json")
        result = self.mod._inspect_transaction_journal(fifo_root)
        self.assertEqual(result["kind"], "invalid")
        self.assertIn("regular file", result["error"])

    def test_read_failure_is_inspection_error_not_invalid(self):
        self.mod._publish_transaction_journal(
            self.data_root, self._valid_journal()
        )
        before = snapshot_tree(self.home)
        real_open = Path.open

        def failing_open(path, *args, **kwargs):
            if path == self.journal_path:
                raise PermissionError("simulated journal read failure")
            return real_open(path, *args, **kwargs)

        with patch.object(Path, "open", failing_open):
            result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(result["kind"], "inspection_error")
        self.assertIsNone(result["journal"])
        self.assertIn("simulated journal read failure", result["error"])
        self.assertEqual(snapshot_tree(self.home), before)

        self._write_raw(b"{not valid json")
        with patch.object(Path, "open", failing_open):
            result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(result["kind"], "inspection_error")
        result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(result["kind"], "invalid")

    def test_journal_read_is_bounded_and_rejects_growth_after_lstat(self):
        self.journal_path.write_bytes(b"{}")
        real_open = Path.open
        real_lstat = Path.lstat
        read_sizes = []

        class RecordingHandle:
            def __init__(self, handle):
                self._handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return self._handle.__exit__(*exc_info)

            def read(self, size=-1):
                read_sizes.append(size)
                return self._handle.read(size)

        def growing_lstat(path):
            info = real_lstat(path)
            if path == self.journal_path:
                with real_open(self.journal_path, "ab") as fh:
                    fh.write(b" " * (self.mod.MAX_JOURNAL_BYTES + 1))
            return info

        def recording_open(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            if path == self.journal_path:
                return RecordingHandle(handle)
            return handle

        with patch.object(Path, "lstat", growing_lstat), patch.object(
            Path, "open", recording_open
        ):
            result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(result["kind"], "invalid", result)
        self.assertIn("maximum size", result["error"])
        self.assertEqual(read_sizes, [self.mod.MAX_JOURNAL_BYTES + 1])
        self.assertTrue(
            all(size >= 0 and size <= self.mod.MAX_JOURNAL_BYTES + 1 for size in read_sizes)
        )

    def test_read_only_inspection_without_git_or_mutation(self):
        self.mod._publish_transaction_journal(
            self.data_root, self._valid_journal()
        )
        before = snapshot_tree(self.home)
        with patch(
            "subprocess.run",
            side_effect=AssertionError("inspection must not invoke Git"),
        ):
            result = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(result["kind"], "valid")
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertNotIn("state.json", [p.name for p in self.data_root.iterdir()])

    def test_successful_publication_uses_fsync_and_atomic_no_replace_link(self):
        events = []
        real_fsync = os.fsync
        real_link = os.link

        def record_fsync(fd):
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode):
                events.append(("fsync_dir", None))
            else:
                events.append(("fsync_file", stat.S_IMODE(st.st_mode)))
            return real_fsync(fd)

        def record_link(src, dst):
            src_path = Path(src)
            dst_path = Path(dst)
            events.append(
                (
                    "link",
                    src_path.parent == self.data_root,
                    src_path.name.startswith(".transaction.json.tmp-"),
                    dst_path == self.journal_path,
                    stat.S_IMODE(src_path.stat().st_mode),
                )
            )
            return real_link(src, dst)

        journal = self._valid_journal()
        with patch("os.replace", side_effect=AssertionError("must not replace")):
            with patch("os.fsync", side_effect=record_fsync):
                with patch("os.link", side_effect=record_link):
                    self.mod._publish_transaction_journal(
                        self.data_root, journal
                    )
        self.assertEqual(
            events,
            [
                ("fsync_file", 0o600),
                (
                    "link",
                    True,
                    True,
                    True,
                    0o600,
                ),
                ("fsync_dir", None),
            ],
        )
        self.assertTrue(self.journal_path.is_file())
        self.assertEqual(self._temp_entries(), [])
        self.assertEqual(
            self.mod._inspect_transaction_journal(self.data_root)["kind"],
            "valid",
        )

    def test_existing_journal_is_preserved_byte_for_byte(self):
        existing_root = self.root / "existing"
        existing_root.mkdir()
        existing_journal = self.mod._build_transaction_journal(
            "rollback",
            self.target_a,
            self._state_bytes(self.sha_a, self.sha_c),
            self.target_b,
            self._state_bytes(self.sha_b, self.sha_a),
            path=existing_root / "transaction.json",
        )
        existing_payload = json.loads(
            self.mod._serialize_transaction_journal(
                existing_journal, existing_root / "transaction.json"
            )
        )
        existing_bytes = (json.dumps(existing_payload, indent=4) + "\n\n").encode()
        existing_path = self._write_raw(existing_bytes, root=existing_root)
        before = snapshot_tree(existing_root)
        with self.assertRaises(
            (self.mod.JournalExistsError, FileExistsError)
        ) as ctx:
            self.mod._publish_transaction_journal(
                existing_root, self._valid_journal()
            )
        self.assertIsInstance(ctx.exception, self.mod.ReleaseError)
        self.assertIsInstance(ctx.exception.__cause__, FileExistsError)
        self.assertEqual(existing_path.read_bytes(), existing_bytes)
        self.assertEqual(snapshot_tree(existing_root), before)
        inspected = self.mod._inspect_transaction_journal(existing_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(inspected["journal"]["operation"], "rollback")

        invalid_bytes = b"foreign invalid journal bytes"
        existing_path.write_bytes(invalid_bytes)
        with self.assertRaises(
            (self.mod.JournalExistsError, FileExistsError)
        ):
            self.mod._publish_transaction_journal(
                existing_root, self._valid_journal()
            )
        self.assertEqual(existing_path.read_bytes(), invalid_bytes)
        self.assertEqual(self._temp_entries(existing_root), [])

    def test_publication_validation_failure_leaves_filesystem_untouched(self):
        before = snapshot_tree(self.home)
        invalid = {
            "schema_version": 1,
            "operation": "upgrade",
            "before": {
                "current_target": self.target_a,
                "state_bytes": self._state_bytes(self.sha_a, None),
            },
            "after": {
                "current_target": self.target_a,
                "state_bytes": self._state_bytes(self.sha_a, self.sha_a),
            },
        }
        with patch(
            "tempfile.mkstemp",
            side_effect=AssertionError("must validate before creating a temp file"),
        ):
            with self.assertRaisesRegex(
                self.mod.JournalInvalidError, "does not change active_commit"
            ):
                self.mod._publish_transaction_journal(
                    self.data_root, invalid
                )
        self.assertEqual(snapshot_tree(self.home), before)

    def test_publication_failure_preserves_absence_and_cleans_owned_temp(self):
        foreign_temp = self.data_root / ".transaction.json.tmp-foreign"
        foreign_temp.write_bytes(b"foreign")
        with patch(
            "os.link",
            side_effect=OSError("simulated publication link failure"),
        ):
            with self.assertRaisesRegex(
                OSError, "simulated publication link failure"
            ):
                self.mod._publish_transaction_journal(
                    self.data_root, self._valid_journal()
                )
        self.assertFalse(self.journal_path.exists())
        self.assertEqual(self._temp_entries(), [foreign_temp.name])
        self.assertEqual(foreign_temp.read_bytes(), b"foreign")

    def test_file_synchronization_failure_precedes_publication(self):
        link_calls = []
        real_link = os.link

        def record_link(src, dst):
            link_calls.append((src, dst))
            return real_link(src, dst)

        calls = []

        def fail_file_fsync(fd):
            calls.append(fd)
            raise OSError("simulated file fsync failure")

        with patch("os.fsync", side_effect=fail_file_fsync):
            with patch("os.link", side_effect=record_link):
                with self.assertRaisesRegex(
                    OSError, "simulated file fsync failure"
                ):
                    self.mod._publish_transaction_journal(
                        self.data_root, self._valid_journal()
                    )
        self.assertEqual(len(calls), 1)
        self.assertEqual(link_calls, [])
        self.assertFalse(self.journal_path.exists())
        self.assertEqual(self._temp_entries(), [])

    def test_directory_synchronization_failure_after_publication_preserves_journal(self):
        calls = []
        real_fsync = os.fsync

        def fail_dir_fsync(fd):
            calls.append(fd)
            if len(calls) == 2:
                raise OSError("simulated directory fsync failure")
            return real_fsync(fd)

        with patch("os.fsync", side_effect=fail_dir_fsync):
            with self.assertRaises(
                self.mod.JournalDurabilityError
            ) as ctx:
                self.mod._publish_transaction_journal(
                    self.data_root, self._valid_journal()
                )
        message = str(ctx.exception)
        self.assertIn("published", message)
        self.assertIn("durability could not be confirmed", message)
        self.assertIn("simulated directory fsync failure", message)
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self._temp_entries(), [])
        self.assertTrue(self.journal_path.is_file())
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")

    def test_original_and_cleanup_errors_are_preserved(self):
        foreign_temp = self.data_root / ".transaction.json.tmp-foreign"
        foreign_temp.write_bytes(b"foreign")
        real_unlink = Path.unlink

        def failing_cleanup_unlink(path, *args, **kwargs):
            if (
                path.parent == self.data_root
                and path.name.startswith(".transaction.json.tmp-")
                and path.name != foreign_temp.name
            ):
                raise OSError("simulated temporary cleanup failure")
            return real_unlink(path, *args, **kwargs)

        with patch(
            "os.link", side_effect=OSError("simulated publication failure")
        ):
            with patch.object(Path, "unlink", failing_cleanup_unlink):
                with self.assertRaises(self.mod.JournalError) as ctx:
                    self.mod._publish_transaction_journal(
                        self.data_root, self._valid_journal()
                    )
        message = str(ctx.exception)
        self.assertIn("simulated publication failure", message)
        self.assertIn("cleanup failed", message)
        self.assertIn("simulated temporary cleanup failure", message)
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertIn("simulated publication failure", str(ctx.exception.__cause__))
        self.assertFalse(self.journal_path.exists())
        self.assertEqual(foreign_temp.read_bytes(), b"foreign")
        leftovers = self._temp_entries()
        self.assertEqual(len(leftovers), 2)
        self.assertIn(foreign_temp.name, leftovers)

    def test_published_journal_is_preserved_when_post_publish_cleanup_fails(self):
        real_unlink = Path.unlink

        def failing_cleanup_unlink(path, *args, **kwargs):
            if (
                path.parent == self.data_root
                and path.name.startswith(".transaction.json.tmp-")
            ):
                raise OSError("simulated post-publish cleanup failure")
            return real_unlink(path, *args, **kwargs)

        expected_payload = self.mod._serialize_transaction_journal(
            self._valid_journal(), self.journal_path
        )
        with patch.object(Path, "unlink", failing_cleanup_unlink):
            with self.assertRaises(self.mod.JournalError) as ctx:
                self.mod._publish_transaction_journal(
                    self.data_root, self._valid_journal()
                )
        message = str(ctx.exception)
        self.assertIn("published", message)
        self.assertIn("temporary file cleanup failed", message)
        self.assertIn("simulated post-publish cleanup failure", message)
        self.assertTrue(self.journal_path.is_file())
        self.assertEqual(self.journal_path.read_bytes(), expected_payload)
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")
        self.assertEqual(len(self._temp_entries()), 1)

    def test_cleanup_and_directory_sync_failures_are_both_reported(self):
        real_unlink = Path.unlink
        real_fsync = os.fsync
        events = []

        def failing_cleanup_unlink(path, *args, **kwargs):
            if (
                path.parent == self.data_root
                and path.name.startswith(".transaction.json.tmp-")
            ):
                events.append("cleanup")
                raise OSError("simulated post-publish cleanup failure")
            return real_unlink(path, *args, **kwargs)

        def failing_dir_fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                events.append("directory_fsync")
                raise OSError("simulated directory fsync failure")
            return real_fsync(fd)

        expected_payload = self.mod._serialize_transaction_journal(
            self._valid_journal(), self.journal_path
        )
        with patch.object(
            Path, "unlink", failing_cleanup_unlink
        ), patch("os.fsync", side_effect=failing_dir_fsync):
            with self.assertRaises(self.mod.JournalDurabilityError) as ctx:
                self.mod._publish_transaction_journal(
                    self.data_root, self._valid_journal()
                )
        message = str(ctx.exception)
        self.assertIn("published", message)
        self.assertIn("durability could not be confirmed", message)
        self.assertIn("simulated directory fsync failure", message)
        self.assertIn("simulated post-publish cleanup failure", message)
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertIn(
            "simulated directory fsync failure", str(ctx.exception.__cause__)
        )
        self.assertEqual(events, ["cleanup", "directory_fsync"])
        self.assertTrue(self.journal_path.is_file())
        self.assertEqual(self.journal_path.read_bytes(), expected_payload)
        inspected = self.mod._inspect_transaction_journal(self.data_root)
        self.assertEqual(inspected["kind"], "valid")

    def test_directory_sync_preserves_fsync_and_close_failures(self):
        calls = []

        def fake_open(directory, flags):
            calls.append(("open", Path(directory), flags))
            return 4242

        def fake_fsync(fd):
            calls.append(("fsync", fd))
            raise OSError("simulated directory fsync failure")

        def fake_close(fd):
            calls.append(("close", fd))
            raise OSError("simulated descriptor close failure")

        with patch("os.open", side_effect=fake_open), patch(
            "os.fsync", side_effect=fake_fsync
        ), patch("os.close", side_effect=fake_close):
            with self.assertRaises(OSError) as ctx:
                self.mod._sync_directory(self.root)
        message = str(ctx.exception)
        self.assertIn("simulated directory fsync failure", message)
        self.assertIn("simulated descriptor close failure", message)
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertIn(
            "simulated directory fsync failure", str(ctx.exception.__cause__)
        )
        self.assertEqual([call[0] for call in calls], ["open", "fsync", "close"])

    def test_directory_sync_reports_close_failure_after_successful_fsync(self):
        with patch("os.open", return_value=4242), patch("os.fsync"), patch(
            "os.close",
            side_effect=OSError("simulated descriptor close failure"),
        ):
            with self.assertRaisesRegex(
                OSError, "simulated descriptor close failure"
            ):
                self.mod._sync_directory(self.root)


class RecoveryClassificationTests(unittest.TestCase):
    LINK_RELS = {
        "delegate_cli": "bin/delegate-cli",
        "delegate_chain": "bin/delegate-chain",
        "codex_skill": "skills/superpowers-hybrid",
        "claude_skill": "skills/superpowers-hybrid",
        "opencode_skill": "skills/superpowers-hybrid",
        "opencode_reader_agent": "opencode/agents/hybrid-reader.md",
    }

    def setUp(self):
        self.mod = load_installer()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "worker@example.invalid")
        self._git("config", "user.name", "Worker")
        copy_real_release_files(self.repo)
        (self.repo / "README.txt").write_text("v1\n", encoding="utf-8")
        self.sha1 = self._commit_all("initial")
        self.data_root = self.home / ".local" / "share" / "superpowers-hybrid"
        self.current = self.data_root / "current"
        self.state_path = self.data_root / "state.json"
        self.journal_path = self.data_root / "transaction.json"
        installed = self.mod.install_all(
            home=self.home,
            repo_root=self.repo,
            skip_agy_plugin=True,
        )
        self.assertTrue(installed["ok"])
        self.state_a = self.state_path.read_bytes()
        (self.repo / "README.txt").write_text("v2\n", encoding="utf-8")
        self.sha2 = self._commit_all("second")
        self.mod.materialize_release(
            repo_root=self.repo,
            data_root=self.data_root,
            commit=self.sha2,
        )
        self.state_b = self._state_bytes_for(self.sha2, self.sha1)
        self.target_a = f"releases/{self.sha1}"
        self.target_b = f"releases/{self.sha2}"

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def _commit_all(self, message):
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD").strip()

    def _state_bytes_for(self, active, previous):
        return self.mod._serialize_state(
            {
                "schema_version": 1,
                "active_commit": active,
                "previous_commit": previous,
            },
            self.state_path,
        )

    def _managed_paths(self):
        (
            cli,
            chain,
            codex,
            claude,
            opencode,
            reader,
            _config,
        ) = self.mod._targets(self.home, None, self.home / ".config")
        return {
            "delegate_cli": cli,
            "delegate_chain": chain,
            "codex_skill": codex,
            "claude_skill": claude,
            "opencode_skill": opencode,
            "opencode_reader_agent": reader,
        }

    def _managed_specs(self):
        targets = self.mod._targets(self.home, None, self.home / ".config")
        return self.mod._managed_links(
            targets, data_root=self.data_root, repo_root=self.repo
        )

    @staticmethod
    def _remove_path(path):
        if not os.path.lexists(path):
            return
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()

    def _set_current(self, target):
        self._remove_path(self.current)
        if target is not None:
            self.current.symlink_to(target)

    def _set_state(self, content):
        self._remove_path(self.state_path)
        if content is None:
            return
        if isinstance(content, str):
            content = content.encode("utf-8")
        self.state_path.write_bytes(content)

    def _relink_managed(self):
        for spec in self._managed_specs():
            path = Path(spec["path"])
            self._remove_path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(spec["expected_target"])

    def _publish_journal(self, operation="upgrade"):
        if operation == "upgrade":
            before_commit = self.sha1
            before_state = self.state_a
            after_commit = self.sha2
            after_state = self.state_b
        elif operation == "rollback":
            before_commit = self.sha2
            before_state = self.state_b
            after_commit = self.sha1
            after_state = self._state_bytes_for(self.sha1, self.sha2)
        else:
            raise AssertionError(f"unsupported operation: {operation}")
        self._remove_path(self.journal_path)
        journal = self.mod._build_transaction_journal(
            operation,
            f"releases/{before_commit}",
            before_state,
            f"releases/{after_commit}",
            after_state,
            path=self.journal_path,
        )
        self.mod._publish_transaction_journal(self.data_root, journal)
        return before_commit, before_state, after_commit, after_state

    def _assert_no_state_payloads(self, result):
        rendered = json.dumps(result, sort_keys=True)
        self.assertNotIn('"state_bytes"', rendered)
        self.assertNotIn('"state_bytes_b64"', rendered)
        for payload in (self.state_a, self.state_b):
            self.assertNotIn(payload.decode("utf-8"), rendered)
            self.assertNotIn(
                base64.b64encode(payload).decode("ascii"), rendered
            )

    def _status(self, **kwargs):
        kwargs.setdefault("home", self.home)
        kwargs.setdefault("repo_root", self.repo)
        kwargs.setdefault("skip_agy_plugin", True)
        return self.mod.check_status(**kwargs)

    def _run_cli(self, argv):
        with patch("sys.stdout", new=io.StringIO()) as out, patch(
            "sys.stderr", new=io.StringIO()
        ) as err:
            code = self.mod.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _assert_no_recovery_cli_payloads(self, result, journal_bytes=None):
        self._assert_no_state_payloads(result)
        rendered = json.dumps(result, sort_keys=True)
        if journal_bytes is not None:
            self.assertNotIn(journal_bytes.decode("utf-8"), rendered)
            self.assertNotIn(
                base64.b64encode(journal_bytes).decode("ascii"), rendered
            )

        def check_keys(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    self.assertNotIn(
                        key,
                        (
                            "raw",
                            "state_bytes",
                            "state_bytes_b64",
                            "journal_bytes",
                            "bytes",
                        ),
                    )
                    check_keys(item)
            elif isinstance(value, list):
                for item in value:
                    check_keys(item)

        check_keys(result)

    def _assert_no_recovery_payloads(self, result):
        self._assert_no_state_payloads(result)
        rendered = json.dumps(result, sort_keys=True)
        if self.journal_path.is_file() and not self.journal_path.is_symlink():
            raw = self.journal_path.read_bytes()
            self.assertNotIn(raw.decode("utf-8"), rendered)
            self.assertNotIn(
                base64.b64encode(raw).decode("ascii"), rendered
            )
        for section in (
            result.get("transaction", {}),
            result.get("recovery", {}).get("journal", {}),
        ):
            for key in (
                "raw",
                "journal",
                "state_bytes",
                "state_bytes_b64",
                "before",
                "after",
            ):
                self.assertNotIn(key, section)

    def _classify(self, *, repo_root=None):
        before = snapshot_tree(self.home)
        result = self.mod.classify_recovery(
            home=self.home,
            repo_root=self.repo if repo_root is None else repo_root,
        )
        self.assertEqual(
            snapshot_tree(self.home),
            before,
            "recovery classification mutated filesystem artifacts",
        )
        self._assert_no_state_payloads(result)
        self.assertIn(result["action"], self.mod.RECOVERY_ACTIONS)
        return result

    def _execute(self, *, repo_root=None):
        return self.mod.execute_recovery(
            home=self.home,
            repo_root=self.repo if repo_root is None else repo_root,
        )

    def _execute_without_mutation(self, *, repo_root=None):
        prohibited = []
        with ExitStack() as stack:
            for name, label in (
                ("_publish_symlink", "current publication"),
                ("_publish_state_bytes", "state publication"),
                ("_publish_transaction_journal", "journal publication"),
                ("_sync_regular_file_read_only", "state synchronization"),
                ("_sync_directory", "directory synchronization"),
                ("_run_git", "git invocation"),
            ):
                prohibited.append(
                    (
                        stack.enter_context(
                            patch.object(
                                self.mod,
                                name,
                                side_effect=AssertionError(
                                    f"prohibited helper called by recovery: "
                                    f"{label}"
                                ),
                            )
                        ),
                        label,
                    )
                )
            prohibited.append(
                (
                    stack.enter_context(
                        patch.object(
                            Path,
                            "unlink",
                            side_effect=AssertionError(
                                "prohibited helper called by recovery: "
                                "path removal"
                            ),
                        )
                    ),
                    "path removal",
                )
            )
            result = self._execute(repo_root=repo_root)
        for mocked, label in prohibited:
            self.assertEqual(
                mocked.call_count,
                0,
                f"prohibited mutation helper was called by recovery: {label}",
            )
        return result

    def _execute_tracked(
        self,
        *,
        repo_root=None,
        after_dir_sync=None,
        before_dir_sync=None,
        before_publish_current=None,
        after_publish_current=None,
        before_state_sync=None,
        before_unlink=None,
        after_unlink=None,
    ):
        calls = {
            "publish_current": [],
            "unlink": [],
            "dir_sync": [],
            "state_sync": [],
        }
        real_publish = self.mod._publish_symlink

        def publish(path, target):
            path_obj = Path(path)
            calls["publish_current"].append((path_obj, target))
            if before_publish_current is not None:
                before_publish_current(path_obj, target)
            result = real_publish(path_obj, target)
            if after_publish_current is not None:
                after_publish_current(path_obj, target)
            return result

        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            path_obj = Path(path)
            calls["unlink"].append(path_obj)
            if before_unlink is not None:
                before_unlink(path_obj)
            result = real_unlink(path_obj, *args, **kwargs)
            if after_unlink is not None:
                after_unlink(path_obj)
            return result

        real_sync_dir = self.mod._sync_directory

        def sync_dir(path):
            directory = Path(path)
            calls["dir_sync"].append(directory)
            if before_dir_sync is not None:
                before_dir_sync(directory)
            result = real_sync_dir(directory)
            if after_dir_sync is not None:
                after_dir_sync(directory)
            return result

        real_sync_state = self.mod._sync_regular_file_read_only

        def sync_state(path):
            path_obj = Path(path)
            calls["state_sync"].append(path_obj)
            if before_state_sync is not None:
                before_state_sync(path_obj)
            return real_sync_state(path_obj)

        with patch.object(
            self.mod, "_publish_symlink", side_effect=publish
        ), patch.object(
            self.mod,
            "_publish_state_bytes",
            side_effect=AssertionError(
                "recovery must not rewrite state through its publication helper"
            ),
        ) as publish_state, patch.object(
            self.mod,
            "_publish_transaction_journal",
            side_effect=AssertionError(
                "recovery must not publish a transaction journal"
            ),
        ) as publish_journal, patch.object(
            self.mod,
            "_run_git",
            side_effect=AssertionError("recovery must not invoke Git"),
        ) as run_git, patch.object(
            self.mod, "_sync_directory", side_effect=sync_dir
        ), patch.object(
            self.mod,
            "_sync_regular_file_read_only",
            side_effect=sync_state,
        ), patch.object(Path, "unlink", new=unlink):
            try:
                result = self._execute(repo_root=repo_root)
            finally:
                self.assertEqual(
                    publish_state.call_count,
                    0,
                    "recovery must not rewrite state through its "
                    "publication helper",
                )
                self.assertEqual(
                    publish_journal.call_count,
                    0,
                    "recovery must not publish a transaction journal",
                )
                self.assertEqual(
                    run_git.call_count,
                    0,
                    "recovery must not invoke Git",
                )
        return result, calls

    @staticmethod
    def _file_signature(path):
        info = path.lstat()
        return (info.st_ino, info.st_mtime_ns, info.st_size)

    def _prepare_recovery_case(self, operation, case_name):
        (
            before_commit,
            before_state,
            after_commit,
            after_state,
        ) = self._publish_journal(operation)
        before_target = f"releases/{before_commit}"
        after_target = f"releases/{after_commit}"
        if case_name == "restore_current":
            self._set_current(after_target)
            self._set_state(before_state)
            action = self.mod.RECOVERY_ACTION_RESTORE_CURRENT
        elif case_name == "finalize":
            self._set_current(before_target)
            self._set_state(before_state)
            action = self.mod.RECOVERY_ACTION_FINALIZE
        elif case_name == "applied":
            self._set_current(after_target)
            self._set_state(after_state)
            action = self.mod.RECOVERY_ACTION_FINALIZE
        else:
            raise AssertionError(f"unsupported recovery case: {case_name}")
        return {
            "operation": operation,
            "case": case_name,
            "action": action,
            "before_commit": before_commit,
            "before_state": before_state,
            "after_commit": after_commit,
            "after_state": after_state,
            "before_target": before_target,
            "after_target": after_target,
        }

    def _assert_no_action_retry(
        self,
        expected_state_bytes,
        expected_state_signature,
        expected_current_target,
    ):
        before = snapshot_tree(self.home)
        result = self._execute_without_mutation()
        self.assertEqual(snapshot_tree(self.home), before)
        self._assert_no_state_payloads(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "no_action")
        self.assertEqual(result["action"], self.mod.RECOVERY_ACTION_NONE)
        self.assertFalse(result["blocked"])
        self.assertFalse(result["finalized"])
        self.assertFalse(result["restored_current"])
        self.assertFalse(result["mutated"])
        self.assertFalse(result["mutation_uncertain"])
        self.assertIsNone(result["error"])
        journal = result["journal"]
        self.assertEqual(journal["observed_classification"], "absent")
        self.assertEqual(journal["observed_change"], "absent")
        self.assertFalse(journal["present"])
        self.assertFalse(journal["removal_attempted"])
        self.assertFalse(journal["removed"])
        self.assertFalse(journal["removal_confirmed"])
        self.assertFalse(journal["removal_durability_confirmed"])
        self.assertIn(
            "does not establish installation health",
            " ".join(result["diagnostics"]),
        )
        self.assertFalse(os.path.lexists(self.journal_path))
        self.assertEqual(self.state_path.read_bytes(), expected_state_bytes)
        self.assertEqual(
            self._file_signature(self.state_path), expected_state_signature
        )
        self.assertEqual(
            os.readlink(self.current), expected_current_target
        )
        return result

    def test_recovery_matrix_for_upgrade_and_rollback_journals(self):
        for operation in ("upgrade", "rollback"):
            with self.subTest(operation=operation):
                before_commit, before_state, after_commit, after_state = (
                    self._publish_journal(operation)
                )
                cases = (
                    (
                        "not_applied",
                        f"releases/{before_commit}",
                        before_state,
                        "before",
                        "before",
                        "not_applied",
                        "finalize",
                        before_commit,
                        False,
                    ),
                    (
                        "partially_applied",
                        f"releases/{after_commit}",
                        before_state,
                        "after",
                        "before",
                        "partially_applied",
                        "restore_current",
                        before_commit,
                        False,
                    ),
                    (
                        "applied",
                        f"releases/{after_commit}",
                        after_state,
                        "after",
                        "after",
                        "applied",
                        "finalize",
                        after_commit,
                        False,
                    ),
                    (
                        "conflicting",
                        f"releases/{before_commit}",
                        after_state,
                        "before",
                        "after",
                        "conflicting",
                        "blocked",
                        None,
                        True,
                    ),
                )
                for (
                    label,
                    current_target,
                    state_bytes,
                    expected_current,
                    expected_state,
                    expected_application,
                    expected_action,
                    expected_required_commit,
                    expected_blocked,
                ) in cases:
                    with self.subTest(case=label):
                        self._set_current(current_target)
                        self._set_state(state_bytes)
                        result = self._classify()
                        self.assertEqual(
                            result["journal"]["classification"], "valid"
                        )
                        self.assertEqual(
                            result["journal"]["operation"], operation
                        )
                        self.assertEqual(
                            result["before_commit"], before_commit
                        )
                        self.assertEqual(result["after_commit"], after_commit)
                        self.assertEqual(
                            result["current"]["classification"],
                            expected_current,
                        )
                        self.assertEqual(
                            result["state"]["classification"],
                            expected_state,
                        )
                        self.assertEqual(
                            result["application_state"],
                            expected_application,
                        )
                        self.assertEqual(result["action"], expected_action)
                        self.assertEqual(
                            result["blocked"], expected_blocked
                        )
                        required = result["required_release"]
                        if expected_required_commit is None:
                            self.assertFalse(required["required"])
                            self.assertEqual(
                                required["status"], "not_required"
                            )
                            self.assertFalse(required["valid"])
                        else:
                            self.assertTrue(required["required"])
                            self.assertEqual(
                                required["commit"], expected_required_commit
                            )
                            self.assertEqual(required["status"], "valid")
                            self.assertTrue(required["valid"])
                        self.assertTrue(result["managed_links"]["valid"])
                        if expected_blocked:
                            self.assertNotEqual(
                                result["blocking_reasons"], []
                            )
                        else:
                            self.assertEqual(result["blocking_reasons"], [])
                        # The classifier never executes the permitted action.
                        self.assertEqual(
                            os.readlink(self.current), current_target
                        )
                        self.assertEqual(
                            self.state_path.read_bytes(), state_bytes
                        )
                        self.assertTrue(self.journal_path.is_file())

    def test_missing_current_and_missing_state_block_recovery(self):
        self._publish_journal("upgrade")
        for label, current_target, state_bytes, expected in (
            ("missing current", None, self.state_a, ("missing", "before")),
            ("missing state", self.target_a, None, ("before", "missing")),
        ):
            with self.subTest(case=label):
                self._set_current(current_target)
                self._set_state(state_bytes)
                result = self._classify()
                self.assertEqual(
                    result["current"]["classification"], expected[0]
                )
                self.assertEqual(
                    result["state"]["classification"], expected[1]
                )
                self.assertEqual(
                    result["application_state"], "indeterminate"
                )
                self.assertTrue(result["blocked"])
                self.assertEqual(result["action"], "blocked")
                self.assertEqual(
                    result["required_release"]["status"], "not_required"
                )
                self.assertTrue(self.journal_path.is_file())
                self.assertEqual(
                    os.path.lexists(self.current), current_target is not None
                )
                self.assertEqual(
                    self.state_path.exists(), state_bytes is not None
                )

    def test_unknown_current_target_and_unknown_state_bytes_block_recovery(self):
        self._publish_journal("upgrade")
        with self.subTest(case="unknown current target"):
            self._set_current(f"releases/{'c' * 40}")
            self._set_state(self.state_a)
            result = self._classify()
            self.assertEqual(
                result["current"]["classification"], "unknown"
            )
            self.assertEqual(result["state"]["classification"], "before")
            self.assertEqual(result["application_state"], "indeterminate")
            self.assertTrue(result["blocked"])
            self.assertEqual(result["action"], "blocked")
        with self.subTest(case="unknown state bytes"):
            self._set_current(self.target_a)
            self._set_state(
                self._state_bytes_for("c" * 40, self.sha1)
            )
            result = self._classify()
            self.assertEqual(
                result["current"]["classification"], "before"
            )
            self.assertEqual(result["state"]["classification"], "unknown")
            self.assertEqual(result["application_state"], "indeterminate")
            self.assertTrue(result["blocked"])
            self.assertEqual(result["action"], "blocked")

    def test_foreign_symlinks_and_nonregular_paths_block_recovery(self):
        self._publish_journal("upgrade")
        foreign_target = self.root / "foreign-target"
        foreign_target.mkdir()
        with self.subTest(case="foreign current symlink"):
            self._set_current(foreign_target)
            self._set_state(self.state_a)
            result = self._classify()
            self.assertEqual(
                result["current"]["classification"], "foreign_symlink"
            )
            self.assertEqual(result["state"]["classification"], "before")
            self.assertTrue(result["blocked"])
            self.assertEqual(result["action"], "blocked")
        foreign_state = self.root / "foreign-state.json"
        foreign_state.write_bytes(self.state_a)
        with self.subTest(case="foreign state symlink"):
            self._set_current(self.target_a)
            self._remove_path(self.state_path)
            self.state_path.symlink_to(foreign_state)
            result = self._classify()
            self.assertEqual(
                result["current"]["classification"], "before"
            )
            self.assertEqual(
                result["state"]["classification"], "foreign_symlink"
            )
            self.assertTrue(result["blocked"])
            self.assertEqual(foreign_state.read_bytes(), self.state_a)
        with self.subTest(case="nonregular current path"):
            self._set_current(None)
            self.current.mkdir()
            self._set_state(self.state_a)
            result = self._classify()
            self.assertEqual(
                result["current"]["classification"], "non_regular"
            )
            self.assertEqual(result["state"]["classification"], "before")
            self.assertTrue(result["blocked"])
        with self.subTest(case="nonregular state path"):
            self._set_current(self.target_a)
            self._remove_path(self.state_path)
            self.state_path.mkdir()
            result = self._classify()
            self.assertEqual(
                result["current"]["classification"], "before"
            )
            self.assertEqual(
                result["state"]["classification"], "non_regular"
            )
            self.assertTrue(result["blocked"])
        self._set_state(self.state_a)

    def test_foreign_journal_symlink_is_not_followed(self):
        self._publish_journal("upgrade")
        expected_journal_bytes = self.journal_path.read_bytes()
        external = self.root / "external-journal.json"
        external.write_bytes(expected_journal_bytes)
        self._remove_path(self.journal_path)
        self.journal_path.symlink_to(external)
        self._set_current(self.target_b)
        self._set_state(self.state_a)
        result = self._classify()
        self.assertEqual(result["journal"]["classification"], "invalid")
        self.assertIn("symlink", result["journal"]["error"])
        self.assertTrue(result["blocked"])
        self.assertEqual(result["action"], "blocked")
        self.assertEqual(
            result["required_release"]["status"], "not_required"
        )
        self.assertTrue(self.journal_path.is_symlink())
        self.assertEqual(external.read_bytes(), expected_journal_bytes)
        self.assertTrue(external.is_file())

    def test_absent_journal_has_no_recorded_transaction(self):
        self.assertFalse(os.path.lexists(self.journal_path))
        installed_result = self._classify()
        self.assertEqual(
            installed_result["journal"]["classification"], "absent"
        )
        self.assertEqual(installed_result["action"], "none")
        self.assertFalse(installed_result["blocked"])
        self.assertIsNone(installed_result["application_state"])
        self.assertEqual(
            installed_result["required_release"]["status"], "not_required"
        )
        self.assertTrue(installed_result["managed_links"]["valid"])
        self.assertIn(
            "does not establish installation health",
            " ".join(installed_result["diagnostics"]),
        )

        empty_home = self.root / "empty-home"
        empty_home.mkdir()
        before = snapshot_tree(empty_home)
        empty_result = self.mod.classify_recovery(
            home=empty_home, repo_root=self.repo
        )
        self.assertEqual(snapshot_tree(empty_home), before)
        self.assertEqual(
            empty_result["journal"]["classification"], "absent"
        )
        self.assertEqual(empty_result["action"], "none")
        self.assertFalse(empty_result["blocked"])
        self.assertEqual(
            empty_result["current"]["classification"], "missing"
        )
        self.assertEqual(empty_result["state"]["classification"], "missing")
        self.assertFalse(empty_result["managed_links"]["valid"])
        self.assertFalse(
            (empty_home / ".local" / "share" / "superpowers-hybrid").exists()
        )

    def test_invalid_journal_blocks_recovery(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        self.journal_path.write_text("{not valid json", encoding="utf-8")
        result = self._classify()
        self.assertEqual(result["journal"]["classification"], "invalid")
        self.assertTrue(result["blocked"])
        self.assertEqual(result["action"], "blocked")
        self.assertEqual(
            result["required_release"]["status"], "not_required"
        )
        self.assertEqual(
            self.journal_path.read_text(encoding="utf-8"),
            "{not valid json",
        )

    def test_uninspectable_journal_blocks_recovery(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        before = snapshot_tree(self.home)
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == self.journal_path:
                raise OSError("simulated journal lstat failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            result = self.mod.classify_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertEqual(snapshot_tree(self.home), before)
        self._assert_no_state_payloads(result)
        self.assertEqual(
            result["journal"]["classification"], "inspection_error"
        )
        self.assertIn(
            "simulated journal lstat failure", result["journal"]["error"]
        )
        self.assertTrue(result["blocked"])
        self.assertEqual(result["action"], "blocked")

    def test_required_release_unavailable_blocks_recovery(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        release_dir = self.data_root / "releases" / self.sha1
        manifest = self.data_root / "releases" / f"{self.sha1}.json"
        shutil.rmtree(release_dir)
        manifest.unlink()
        result = self._classify()
        self.assertEqual(result["application_state"], "not_applied")
        required = result["required_release"]
        self.assertEqual(required["commit"], self.sha1)
        self.assertEqual(required["status"], "unavailable")
        self.assertFalse(required["valid"])
        self.assertTrue(result["blocked"])
        self.assertEqual(result["action"], "blocked")
        self.assertFalse(release_dir.exists())
        self.assertFalse(manifest.exists())

    def test_required_release_invalid_blocks_recovery(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        release_dir = self.data_root / "releases" / self.sha1
        (release_dir / "extra.txt").write_text(
            "unexpected\n", encoding="utf-8"
        )
        result = self._classify()
        required = result["required_release"]
        self.assertEqual(required["commit"], self.sha1)
        self.assertEqual(required["status"], "invalid")
        self.assertFalse(required["valid"])
        self.assertIn("unexpected file", required["error"])
        self.assertTrue(result["blocked"])
        self.assertEqual(result["action"], "blocked")
        self.assertEqual(
            (release_dir / "extra.txt").read_text(encoding="utf-8"),
            "unexpected\n",
        )

    def test_required_release_inspection_failure_blocks_recovery(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        release_dir = self.data_root / "releases" / self.sha1
        before = snapshot_tree(self.home)
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == release_dir:
                raise OSError("simulated release lstat failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            result = self.mod.classify_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertEqual(snapshot_tree(self.home), before)
        self._assert_no_state_payloads(result)
        required = result["required_release"]
        self.assertEqual(required["commit"], self.sha1)
        self.assertEqual(required["status"], "inspection_error")
        self.assertFalse(required["valid"])
        self.assertIn(
            "simulated release lstat failure", required["error"]
        )
        self.assertTrue(result["blocked"])
        self.assertEqual(result["action"], "blocked")

    def test_unavailable_unused_release_does_not_block_valid_required_release(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_b)
        self._set_state(self.state_a)
        unused_release_dir = self.data_root / "releases" / self.sha2
        unused_manifest = self.data_root / "releases" / f"{self.sha2}.json"
        shutil.rmtree(unused_release_dir)
        unused_manifest.unlink()
        result = self._classify()
        self.assertEqual(
            result["current"]["classification"], "after"
        )
        self.assertEqual(result["state"]["classification"], "before")
        self.assertEqual(result["application_state"], "partially_applied")
        self.assertEqual(result["action"], "restore_current")
        self.assertFalse(result["blocked"])
        self.assertTrue(result["managed_links"]["valid"])
        required = result["required_release"]
        self.assertEqual(required["commit"], self.sha1)
        self.assertEqual(required["status"], "valid")
        self.assertTrue(required["valid"])
        self.assertFalse(unused_release_dir.exists())
        self.assertFalse(unused_manifest.exists())
        self.assertEqual(os.readlink(self.current), self.target_b)
        self.assertEqual(self.state_path.read_bytes(), self.state_a)

    def test_missing_foreign_and_uninspectable_managed_links_block_recovery(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        paths = self._managed_paths()
        link_path = paths["codex_skill"]
        with self.subTest(case="missing managed link"):
            self._remove_path(link_path)
            result = self._classify()
            self.assertFalse(result["managed_links"]["valid"])
            self.assertEqual(
                result["managed_links"]["links"]["codex_skill"][
                    "classification"
                ],
                "missing",
            )
            self.assertEqual(result["application_state"], "not_applied")
            self.assertTrue(result["blocked"])
            self.assertEqual(result["action"], "blocked")
            self.assertFalse(os.path.lexists(link_path))
        self._relink_managed()
        with self.subTest(case="foreign managed link"):
            self._remove_path(link_path)
            foreign = self.root / "foreign-link-target"
            foreign.write_text("foreign\n", encoding="utf-8")
            link_path.symlink_to(foreign)
            result = self._classify()
            self.assertFalse(result["managed_links"]["valid"])
            self.assertEqual(
                result["managed_links"]["links"]["codex_skill"][
                    "classification"
                ],
                "foreign",
            )
            self.assertTrue(result["blocked"])
            self.assertEqual(os.readlink(link_path), str(foreign))
        self._relink_managed()
        with self.subTest(case="non-symlink managed link path"):
            self._remove_path(link_path)
            link_path.mkdir()
            result = self._classify()
            self.assertFalse(result["managed_links"]["valid"])
            self.assertEqual(
                result["managed_links"]["links"]["codex_skill"][
                    "classification"
                ],
                "non_symlink",
            )
            self.assertTrue(result["blocked"])
            self.assertTrue(link_path.is_dir())
        self._relink_managed()
        with self.subTest(case="legacy managed link"):
            self._remove_path(link_path)
            link_path.symlink_to((self.repo / "skills" / "superpowers-hybrid").resolve())
            result = self._classify()
            self.assertFalse(result["managed_links"]["valid"])
            self.assertEqual(
                result["managed_links"]["links"]["codex_skill"][
                    "classification"
                ],
                "legacy",
            )
            self.assertTrue(result["blocked"])
        self._relink_managed()
        with self.subTest(case="uninspectable managed link"):
            before = snapshot_tree(self.home)
            real_lstat = Path.lstat

            def failing_lstat(path):
                if path == link_path:
                    raise OSError("simulated managed link lstat failure")
                return real_lstat(path)

            with patch.object(Path, "lstat", failing_lstat):
                result = self.mod.classify_recovery(
                    home=self.home, repo_root=self.repo
                )
            self.assertEqual(snapshot_tree(self.home), before)
            self._assert_no_state_payloads(result)
            self.assertFalse(result["managed_links"]["valid"])
            self.assertEqual(
                result["managed_links"]["links"]["codex_skill"][
                    "classification"
                ],
                "inspection_error",
            )
            self.assertIn(
                "simulated managed link lstat failure",
                result["managed_links"]["links"]["codex_skill"]["error"],
            )
            self.assertTrue(result["blocked"])
            self.assertEqual(result["action"], "blocked")
            self.assertTrue(link_path.is_symlink())

    def test_managed_link_aggregate_classification_precedence(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        paths = self._managed_paths()
        link_path = paths["codex_skill"]

        valid = self._classify()["managed_links"]
        self.assertEqual(valid["status"], "valid")
        self.assertTrue(valid["valid"])
        self.assertEqual(valid["errors"], [])
        self.assertEqual(
            {
                entry["classification"]
                for entry in valid["links"].values()
            },
            {"managed"},
        )

        for issue in ("missing", "foreign"):
            with self.subTest(aggregate="invalid", issue=issue):
                self._relink_managed()
                self._remove_path(link_path)
                if issue == "foreign":
                    foreign = self.root / f"r21-foreign-{issue}"
                    foreign.write_text("foreign\n", encoding="utf-8")
                    link_path.symlink_to(foreign)
                result = self._classify()
                managed = result["managed_links"]
                self.assertEqual(managed["status"], "invalid")
                self.assertFalse(managed["valid"])
                self.assertEqual(
                    managed["links"]["codex_skill"]["classification"],
                    issue,
                )
                self.assertEqual(len(managed["errors"]), 1)
                self.assertTrue(result["blocked"])
                self.assertEqual(result["action"], "blocked")

        self._relink_managed()
        before = snapshot_tree(self.home)
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == link_path:
                raise OSError("simulated R21 link inspection failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            inspected = self.mod.classify_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertEqual(snapshot_tree(self.home), before)
        self._assert_no_state_payloads(inspected)
        managed = inspected["managed_links"]
        self.assertEqual(managed["status"], "inspection_error")
        self.assertFalse(managed["valid"])
        self.assertEqual(
            managed["links"]["codex_skill"]["classification"],
            "inspection_error",
        )
        self.assertIn(
            "simulated R21 link inspection failure",
            managed["links"]["codex_skill"]["error"],
        )
        self.assertEqual(len(managed["errors"]), 1)
        self.assertTrue(inspected["blocked"])
        self.assertEqual(inspected["action"], "blocked")

        missing_path = paths["delegate_cli"]
        self._remove_path(missing_path)
        before = snapshot_tree(self.home)
        with patch.object(Path, "lstat", failing_lstat):
            mixed = self.mod.classify_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertEqual(snapshot_tree(self.home), before)
        self._assert_no_state_payloads(mixed)
        managed = mixed["managed_links"]
        self.assertEqual(managed["status"], "inspection_error")
        self.assertFalse(managed["valid"])
        self.assertEqual(
            managed["links"]["codex_skill"]["classification"],
            "inspection_error",
        )
        self.assertEqual(
            managed["links"]["delegate_cli"]["classification"],
            "missing",
        )
        self.assertEqual(len(managed["errors"]), 2)
        self.assertTrue(
            any(
                "codex_skill" in error
                and "simulated R21 link inspection failure" in error
                for error in managed["errors"]
            )
        )
        self.assertTrue(
            any(
                "delegate_cli" in error and "is missing" in error
                for error in managed["errors"]
            )
        )
        self.assertTrue(mixed["blocked"])
        self.assertEqual(mixed["action"], "blocked")

    def test_semantically_equal_state_json_with_different_bytes_blocks(self):
        self._publish_journal("upgrade")
        alt_a = (
            json.dumps(
                {
                    "schema_version": 1,
                    "active_commit": self.sha1,
                    "previous_commit": None,
                },
                indent=4,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        alt_b = (
            json.dumps(
                {
                    "schema_version": 1,
                    "active_commit": self.sha2,
                    "previous_commit": self.sha1,
                },
                separators=(",", ":"),
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        self.assertEqual(
            self.mod._parse_state_bytes(alt_a, self.state_path),
            self.mod._parse_state_bytes(self.state_a, self.state_path),
        )
        self.assertEqual(
            self.mod._parse_state_bytes(alt_b, self.state_path),
            self.mod._parse_state_bytes(self.state_b, self.state_path),
        )
        self.assertNotEqual(alt_a, self.state_a)
        self.assertNotEqual(alt_b, self.state_b)
        for label, current_target, state_bytes in (
            ("before bytes variant", self.target_a, alt_a),
            ("after bytes variant", self.target_b, alt_b),
        ):
            with self.subTest(case=label):
                self._set_current(current_target)
                self._set_state(state_bytes)
                result = self._classify()
                self.assertEqual(
                    result["state"]["classification"], "unknown"
                )
                self.assertEqual(
                    result["application_state"], "indeterminate"
                )
                self.assertTrue(result["blocked"])
                self.assertEqual(result["action"], "blocked")
                self.assertEqual(
                    os.readlink(self.current), current_target
                )
                self.assertEqual(self.state_path.read_bytes(), state_bytes)

    def test_noncanonical_current_target_resolving_to_same_path_blocks(self):
        self._publish_journal("upgrade")
        noncanonical = f"./releases/{self.sha1}"
        release_a = self.data_root / "releases" / self.sha1
        self.assertEqual(
            (self.data_root / noncanonical).resolve(), release_a.resolve()
        )
        self._set_current(noncanonical)
        self._set_state(self.state_a)
        result = self._classify()
        self.assertEqual(result["current"]["classification"], "foreign_symlink")
        self.assertEqual(result["current"]["raw_target"], noncanonical)
        self.assertEqual(result["state"]["classification"], "before")
        self.assertEqual(result["application_state"], "indeterminate")
        self.assertTrue(result["blocked"])
        self.assertEqual(result["action"], "blocked")
        self.assertEqual(os.readlink(self.current), noncanonical)

    def test_current_and_state_inspection_failures_block_recovery(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        for label, failing_path in (
            ("current", self.current),
            ("state", self.state_path),
        ):
            with self.subTest(case=label):
                before = snapshot_tree(self.home)
                real_lstat = Path.lstat

                def failing_lstat(path):
                    if path == failing_path:
                        raise OSError(f"simulated {label} lstat failure")
                    return real_lstat(path)

                with patch.object(Path, "lstat", failing_lstat):
                    result = self.mod.classify_recovery(
                        home=self.home, repo_root=self.repo
                    )
                self.assertEqual(snapshot_tree(self.home), before)
                self._assert_no_state_payloads(result)
                self.assertEqual(
                    result[label]["classification"], "inspection_error"
                )
                self.assertIn(
                    f"simulated {label} lstat failure",
                    result[label]["error"],
                )
                self.assertEqual(
                    result["application_state"], "indeterminate"
                )
                self.assertTrue(result["blocked"])
                self.assertEqual(result["action"], "blocked")
                self.assertEqual(os.readlink(self.current), self.target_a)
                self.assertEqual(self.state_path.read_bytes(), self.state_a)

    def test_classification_without_git_or_source_checkout(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_b)
        self._set_state(self.state_a)
        self.repo.rename(self.root / "source-checkout-removed")
        before = snapshot_tree(self.home)
        with patch.object(
            self.mod,
            "_run_git",
            side_effect=AssertionError("git must not be invoked"),
        ), patch(
            "subprocess.run",
            side_effect=AssertionError("subprocess must not be invoked"),
        ):
            result = self.mod.classify_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertEqual(snapshot_tree(self.home), before)
        self._assert_no_state_payloads(result)
        self.assertEqual(result["journal"]["classification"], "valid")
        self.assertEqual(result["application_state"], "partially_applied")
        self.assertEqual(result["action"], "restore_current")
        self.assertFalse(result["blocked"])
        self.assertEqual(result["required_release"]["status"], "valid")
        self.assertFalse(self.repo.exists())

    def test_status_exposes_recovery_matrix_and_absent_journal(self):
        status = self._status()
        self._assert_no_recovery_payloads(status)
        json.loads(json.dumps(status))
        recovery = status["recovery"]
        self.assertEqual(recovery["journal"]["classification"], "absent")
        self.assertEqual(recovery["action"], "none")
        self.assertFalse(recovery["blocked"])
        self.assertIsNone(recovery["application_state"])
        self.assertEqual(
            recovery["required_release"]["status"], "not_required"
        )
        self.assertEqual(recovery["managed_links"]["status"], "valid")
        self.assertTrue(recovery["managed_links"]["valid"])
        self.assertIn(
            "does not establish installation health",
            " ".join(recovery["diagnostics"]),
        )
        self.assertEqual(status["release"]["status"], "valid")
        self.assertEqual(status["current"]["status"], "installed")
        self.assertEqual(status["transaction"]["status"], "absent")

        paths = self._managed_paths()
        self._remove_path(paths["codex_skill"])
        broken = self._status()
        self._assert_no_recovery_payloads(broken)
        broken_recovery = broken["recovery"]
        self.assertEqual(
            broken_recovery["journal"]["classification"], "absent"
        )
        self.assertEqual(broken_recovery["action"], "none")
        self.assertFalse(broken_recovery["blocked"])
        self.assertEqual(broken_recovery["managed_links"]["status"], "invalid")
        self.assertFalse(broken_recovery["managed_links"]["valid"])
        self.assertIn(
            "does not establish installation health",
            " ".join(broken_recovery["diagnostics"]),
        )
        self._relink_managed()

        self._publish_journal("upgrade")
        cases = (
            (
                "not_applied",
                self.target_a,
                self.state_a,
                "before",
                "before",
                "not_applied",
                "finalize",
                self.sha1,
                False,
            ),
            (
                "partially_applied",
                self.target_b,
                self.state_a,
                "after",
                "before",
                "partially_applied",
                "restore_current",
                self.sha1,
                False,
            ),
            (
                "applied",
                self.target_b,
                self.state_b,
                "after",
                "after",
                "applied",
                "finalize",
                self.sha2,
                False,
            ),
            (
                "conflicting",
                self.target_a,
                self.state_b,
                "before",
                "after",
                "conflicting",
                "blocked",
                None,
                True,
            ),
        )
        for (
            label,
            current_target,
            state_bytes,
            current_class,
            state_class,
            application_state,
            action,
            required_commit,
            blocked,
        ) in cases:
            with self.subTest(case=label):
                self._set_current(current_target)
                self._set_state(state_bytes)
                before = snapshot_tree(self.home)
                status = self._status()
                self.assertEqual(snapshot_tree(self.home), before)
                self._assert_no_recovery_payloads(status)
                self.assertEqual(status["transaction"]["status"], "valid")
                recovery = status["recovery"]
                self.assertIn(recovery["action"], self.mod.RECOVERY_ACTIONS)
                self.assertEqual(
                    recovery["journal"]["classification"], "valid"
                )
                self.assertEqual(recovery["journal"]["operation"], "upgrade")
                self.assertEqual(
                    recovery["current"]["classification"], current_class
                )
                self.assertEqual(
                    recovery["state"]["classification"], state_class
                )
                self.assertEqual(
                    recovery["application_state"], application_state
                )
                self.assertEqual(recovery["action"], action)
                self.assertEqual(recovery["blocked"], blocked)
                required = recovery["required_release"]
                if required_commit is None:
                    self.assertFalse(required["required"])
                    self.assertEqual(required["status"], "not_required")
                    self.assertTrue(recovery["blocking_reasons"])
                else:
                    self.assertTrue(required["required"])
                    self.assertEqual(required["commit"], required_commit)
                    self.assertEqual(required["status"], "valid")
                    self.assertTrue(required["valid"])
                    self.assertEqual(recovery["blocking_reasons"], [])

    def test_status_recovery_reports_invalid_and_uninspectable_journal(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        self.journal_path.write_text("{not valid json", encoding="utf-8")
        before = snapshot_tree(self.home)
        invalid = self._status()
        self.assertEqual(snapshot_tree(self.home), before)
        self._assert_no_recovery_payloads(invalid)
        recovery = invalid["recovery"]
        self.assertEqual(recovery["journal"]["classification"], "invalid")
        self.assertIn(
            "Malformed transaction journal JSON",
            recovery["journal"]["error"],
        )
        self.assertEqual(recovery["action"], "blocked")
        self.assertTrue(recovery["blocked"])
        self.assertTrue(recovery["blocking_reasons"])
        self.assertEqual(
            recovery["required_release"]["status"], "not_required"
        )
        self.assertEqual(invalid["transaction"]["status"], "invalid")

        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        before = snapshot_tree(self.home)
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == self.journal_path:
                raise OSError("simulated status journal lstat failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            uninspectable = self._status()
        self.assertEqual(snapshot_tree(self.home), before)
        self._assert_no_recovery_payloads(uninspectable)
        recovery = uninspectable["recovery"]
        self.assertEqual(
            recovery["journal"]["classification"], "inspection_error"
        )
        self.assertIn(
            "simulated status journal lstat failure",
            recovery["journal"]["error"],
        )
        self.assertEqual(recovery["action"], "blocked")
        self.assertTrue(recovery["blocked"])
        self.assertEqual(
            uninspectable["transaction"]["status"], "inspection_error"
        )

    def test_status_recovery_reports_required_release_issues(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        release_dir = self.data_root / "releases" / self.sha1
        manifest = self.data_root / "releases" / f"{self.sha1}.json"

        (release_dir / "extra.txt").write_text(
            "unexpected\n", encoding="utf-8"
        )
        invalid = self._status()
        self._assert_no_recovery_payloads(invalid)
        recovery = invalid["recovery"]
        self.assertEqual(recovery["application_state"], "not_applied")
        required = recovery["required_release"]
        self.assertEqual(required["commit"], self.sha1)
        self.assertEqual(required["status"], "invalid")
        self.assertFalse(required["valid"])
        self.assertIn("unexpected file", required["error"])
        self.assertEqual(recovery["action"], "blocked")
        self.assertTrue(recovery["blocked"])
        (release_dir / "extra.txt").unlink()

        shutil.rmtree(release_dir)
        manifest.unlink()
        missing = self._status()
        self._assert_no_recovery_payloads(missing)
        recovery = missing["recovery"]
        required = recovery["required_release"]
        self.assertEqual(required["commit"], self.sha1)
        self.assertEqual(required["status"], "unavailable")
        self.assertFalse(required["valid"])
        self.assertEqual(recovery["action"], "blocked")
        self.assertTrue(recovery["blocked"])

    def test_status_recovery_reports_managed_link_issues(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        link_path = self._managed_paths()["codex_skill"]

        self._remove_path(link_path)
        invalid = self._status()
        self._assert_no_recovery_payloads(invalid)
        recovery = invalid["recovery"]
        managed = recovery["managed_links"]
        self.assertEqual(managed["status"], "invalid")
        self.assertFalse(managed["valid"])
        self.assertEqual(
            managed["links"]["codex_skill"]["classification"], "missing"
        )
        self.assertTrue(managed["errors"])
        self.assertEqual(recovery["action"], "blocked")
        self.assertTrue(recovery["blocked"])
        self._relink_managed()

        before = snapshot_tree(self.home)
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == link_path:
                raise OSError("simulated status link lstat failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            uninspectable = self._status()
        self.assertEqual(snapshot_tree(self.home), before)
        self._assert_no_recovery_payloads(uninspectable)
        recovery = uninspectable["recovery"]
        managed = recovery["managed_links"]
        self.assertEqual(managed["status"], "inspection_error")
        self.assertFalse(managed["valid"])
        self.assertEqual(
            managed["links"]["codex_skill"]["classification"],
            "inspection_error",
        )
        self.assertIn(
            "simulated status link lstat failure",
            managed["links"]["codex_skill"]["error"],
        )
        self.assertEqual(recovery["action"], "blocked")
        self.assertTrue(recovery["blocked"])

    def test_status_recovery_is_read_only_git_independent_and_serializable(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_b)
        self._set_state(self.state_a)
        self.repo.rename(self.root / "status-source-checkout-removed")
        before = snapshot_tree(self.home)
        prohibited = []
        with ExitStack() as stack:
            for name, label in (
                ("execute_recovery", "recovery execution"),
                ("materialize_release", "release materialization"),
                ("_publish_symlink", "current publication"),
                ("_publish_state_bytes", "state publication"),
                ("_publish_transaction_journal", "journal publication"),
                ("_sync_regular_file_read_only", "state synchronization"),
                ("_sync_directory", "directory synchronization"),
                ("_run_git", "git invocation"),
            ):
                prohibited.append(
                    (
                        stack.enter_context(
                            patch.object(
                                self.mod,
                                name,
                                side_effect=AssertionError(
                                    f"prohibited helper called by status: "
                                    f"{label}"
                                ),
                            )
                        ),
                        label,
                    )
                )
            prohibited.append(
                (
                    stack.enter_context(
                        patch.object(
                            Path,
                            "unlink",
                            side_effect=AssertionError(
                                "prohibited helper called by status: "
                                "path removal"
                            ),
                        )
                    ),
                    "path removal",
                )
            )
            prohibited.append(
                (
                    stack.enter_context(
                        patch(
                            "subprocess.run",
                            side_effect=AssertionError(
                                "prohibited helper called by status: "
                                "subprocess"
                            ),
                        )
                    ),
                    "subprocess",
                )
            )
            status = self._status(repo_root=self.repo)
        for mocked, label in prohibited:
            self.assertEqual(
                mocked.call_count,
                0,
                f"prohibited helper was called by status: {label}",
            )
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertFalse(self.repo.exists())
        self._assert_no_recovery_payloads(status)
        json.loads(json.dumps(status))
        recovery = status["recovery"]
        self.assertEqual(recovery["journal"]["classification"], "valid")
        self.assertEqual(recovery["application_state"], "partially_applied")
        self.assertEqual(recovery["action"], "restore_current")
        self.assertFalse(recovery["blocked"])
        self.assertEqual(os.readlink(self.current), self.target_b)
        self.assertEqual(self.state_path.read_bytes(), self.state_a)
        self.assertTrue(self.journal_path.is_file())

    def test_status_recovery_uses_same_home_bin_and_env_context(self):
        custom_data = self.root / "r21-custom-data"
        custom_config = self.root / "r21-custom-config"
        custom_bin = self.root / "r21-custom-bin"
        env = {
            "XDG_DATA_HOME": str(custom_data),
            "XDG_CONFIG_HOME": str(custom_config),
        }
        before = snapshot_tree(self.home)
        status = self._status(bin_dir=custom_bin, env=env)
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertFalse(custom_data.exists())
        self.assertFalse(custom_config.exists())
        self.assertFalse(custom_bin.exists())
        self._assert_no_recovery_payloads(status)
        custom_root = custom_data / "superpowers-hybrid"
        self.assertEqual(
            status["transaction"]["path"],
            str(custom_root / "transaction.json"),
        )
        recovery = status["recovery"]
        self.assertEqual(
            recovery["journal"]["path"],
            str(custom_root / "transaction.json"),
        )
        self.assertEqual(
            recovery["current"]["path"], str(custom_root / "current")
        )
        self.assertEqual(
            recovery["state"]["path"], str(custom_root / "state.json")
        )
        self.assertEqual(
            recovery["managed_links"]["links"]["delegate_cli"]["path"],
            str(custom_bin / "delegate-cli"),
        )
        self.assertEqual(
            status["delegate_cli"]["path"], str(custom_bin / "delegate-cli")
        )

    def test_cli_recover_parser_and_incompatible_options(self):
        parser = self.mod.build_parser()
        defaults = parser.parse_args(["recover"])
        self.assertEqual(defaults.command, "recover")
        self.assertIsNone(defaults.home)
        self.assertIsNone(defaults.bin_dir)
        self.assertFalse(defaults.dry_run)

        custom_bin = self.root / "parser-bin"
        parsed = parser.parse_args(
            [
                "recover",
                "--home",
                str(self.home),
                "--bin-dir",
                str(custom_bin),
                "--dry-run",
            ]
        )
        self.assertEqual(parsed.home, self.home)
        self.assertEqual(parsed.bin_dir, custom_bin)
        self.assertTrue(parsed.dry_run)

        for option in (
            ("--commit", self.sha1),
            ("--force",),
            ("--init-config",),
            ("--agy-bin", "agy-custom"),
            ("--skip-agy",),
            ("--skip-agy-plugin",),
        ):
            with self.subTest(option=option):
                with patch("sys.stdout", new=io.StringIO()), patch(
                    "sys.stderr", new=io.StringIO()
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        self.mod.main(["recover", *option])
                    self.assertEqual(ctx.exception.code, 2)

    def test_cli_recover_dispatches_execute_recovery_with_context(self):
        custom_bin = self.root / "dispatch-bin"
        execution = {
            "ok": True,
            "status": "finalized",
            "action": "restore_current",
            "blocked": False,
            "finalized": True,
            "restored_current": True,
            "mutated": True,
            "mutation_uncertain": False,
            "error": None,
            "before": {
                "action": "restore_current",
                "blocked": False,
                "blocking_reasons": [],
                "diagnostics": [],
            },
            "observed": {"journal": {"classification": "absent"}},
            "journal": {
                "observed_classification": "absent",
                "removed": True,
                "removal_confirmed": True,
                "removal_durability_confirmed": True,
            },
        }
        with patch.object(
            self.mod, "execute_recovery", return_value=execution
        ) as execute, patch.object(
            self.mod,
            "classify_recovery",
            side_effect=AssertionError(
                "effective recovery must not pre-classify in the CLI"
            ),
        ) as classify:
            code, stdout, stderr = self._run_cli(
                [
                    "recover",
                    "--home",
                    str(self.home),
                    "--bin-dir",
                    str(custom_bin),
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        execute.assert_called_once_with(home=self.home, bin_dir=custom_bin)
        classify.assert_not_called()
        payload = json.loads(stdout)
        self.assertEqual(payload["command"], "recover")
        self.assertFalse(payload["dry_run"])
        self.assertEqual(payload["proposed_action"], "restore_current")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "finalized")
        self.assertTrue(payload["finalized"])
        self.assertTrue(payload["restored_current"])
        self.assertEqual(
            payload["observed"]["journal"]["classification"], "absent"
        )
        self.assertTrue(payload["journal"]["removal_durability_confirmed"])
        self._assert_no_recovery_cli_payloads(payload)

    def test_cli_recover_dry_run_reports_classification_without_execution(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_b)
        self._set_state(self.state_a)
        before = snapshot_tree(self.home)
        journal_bytes = self.journal_path.read_bytes()
        with patch.object(
            self.mod,
            "execute_recovery",
            side_effect=AssertionError("dry-run must not execute recovery"),
        ) as execute:
            code, stdout, stderr = self._run_cli(
                ["recover", "--home", str(self.home), "--dry-run"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        execute.assert_not_called()
        self.assertEqual(snapshot_tree(self.home), before)
        payload = json.loads(stdout)
        self.assertEqual(payload["command"], "recover")
        self.assertTrue(payload["dry_run"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "restore_current")
        self.assertEqual(payload["proposed_action"], "restore_current")
        self.assertEqual(payload["classification"]["action"], "restore_current")
        self.assertEqual(payload["journal"]["classification"], "valid")
        self.assertEqual(
            payload["classification"]["journal"]["classification"], "valid"
        )
        self.assertEqual(payload["application_state"], "partially_applied")
        self.assertFalse(payload["blocked"])
        self.assertEqual(payload["blocking_reasons"], [])
        self.assertFalse(payload["executed"])
        self.assertFalse(payload["finalized"])
        self.assertFalse(payload["restored_current"])
        self.assertFalse(payload["mutated"])
        self.assertFalse(payload["operation_confirmed"])
        self.assertFalse(payload["durability_confirmed"])
        self.assertIn("Read-only classification only", " ".join(payload["diagnostics"]))
        self.assertIn(
            "Read-only classification only",
            " ".join(payload["classification"]["diagnostics"]),
        )
        self._assert_no_recovery_cli_payloads(payload, journal_bytes)

    def test_cli_recover_dry_run_no_journal_and_blocked_exit_codes(self):
        code, stdout, stderr = self._run_cli(
            ["recover", "--home", str(self.home), "--dry-run"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertTrue(payload["dry_run"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "none")
        self.assertEqual(payload["proposed_action"], "none")
        self.assertFalse(payload["blocked"])
        self.assertIn(
            "does not establish installation health",
            " ".join(payload["diagnostics"]),
        )
        self.assertFalse(payload["executed"])
        self.assertFalse(payload["finalized"])

        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        self.journal_path.write_text("{not valid json", encoding="utf-8")
        invalid_bytes = self.journal_path.read_bytes()
        before = snapshot_tree(self.home)
        code, stdout, stderr = self._run_cli(
            ["recover", "--home", str(self.home), "--dry-run"]
        )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertEqual(snapshot_tree(self.home), before)
        payload = json.loads(stdout)
        self.assertTrue(payload["dry_run"])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["action"], "blocked")
        self.assertEqual(payload["proposed_action"], "blocked")
        self.assertTrue(payload["blocked"])
        self.assertTrue(payload["blocking_reasons"])
        self.assertEqual(payload["journal"]["classification"], "invalid")
        self.assertIn(
            "Malformed transaction journal JSON", payload["journal"]["error"]
        )
        self.assertFalse(payload["executed"])
        self._assert_no_recovery_cli_payloads(payload, invalid_bytes)

    def test_cli_recover_dry_run_prohibits_mutation_and_harness_calls(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_b)
        self._set_state(self.state_a)
        before = snapshot_tree(self.home)
        prohibited = []
        with ExitStack() as stack:
            for name, label in (
                ("execute_recovery", "recovery execution"),
                ("materialize_release", "release materialization"),
                ("_publish_symlink", "current publication"),
                ("_publish_state_bytes", "state publication"),
                ("_publish_transaction_journal", "journal publication"),
                ("_sync_regular_file_read_only", "state synchronization"),
                ("_sync_directory", "directory synchronization"),
                ("_run_git", "git invocation"),
                ("_run_agy", "harness invocation"),
            ):
                prohibited.append(
                    (
                        stack.enter_context(
                            patch.object(
                                self.mod,
                                name,
                                side_effect=AssertionError(
                                    f"prohibited helper called by dry-run: {label}"
                                ),
                            )
                        ),
                        label,
                    )
                )
            prohibited.append(
                (
                    stack.enter_context(
                        patch.object(
                            Path,
                            "unlink",
                            side_effect=AssertionError(
                                "prohibited helper called by dry-run: path removal"
                            ),
                        )
                    ),
                    "path removal",
                )
            )
            prohibited.append(
                (
                    stack.enter_context(
                        patch(
                            "subprocess.run",
                            side_effect=AssertionError(
                                "prohibited helper called by dry-run: subprocess"
                            ),
                        )
                    ),
                    "subprocess",
                )
            )
            code, stdout, stderr = self._run_cli(
                ["recover", "--home", str(self.home), "--dry-run"]
            )
        for mocked, label in prohibited:
            self.assertEqual(
                mocked.call_count,
                0,
                f"prohibited helper was called by dry-run: {label}",
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(snapshot_tree(self.home), before)
        payload = json.loads(stdout)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["action"], "restore_current")
        self.assertFalse(payload["executed"])
        self.assertFalse(payload["finalized"])

    def test_cli_recover_dry_run_forwards_context_and_uses_environment_paths(self):
        custom_home = self.root / "cli-context-home"
        custom_bin = self.root / "cli-context-bin"
        fake_classification = {
            "journal": {"path": "journal", "classification": "absent"},
            "current": {"path": "current"},
            "state": {"path": "state"},
            "before_commit": None,
            "after_commit": None,
            "application_state": None,
            "action": "none",
            "blocked": False,
            "blocking_reasons": [],
            "required_release": {
                "required": False,
                "status": "not_required",
                "valid": False,
            },
            "managed_links": {
                "status": "valid",
                "valid": True,
                "expected_count": 0,
                "valid_count": 0,
                "links": {},
                "errors": [],
            },
            "diagnostics": ["classification diagnostics preserved"],
        }
        with patch.object(
            self.mod, "classify_recovery", return_value=fake_classification
        ) as classify, patch.object(
            self.mod,
            "execute_recovery",
            side_effect=AssertionError("dry-run must not execute recovery"),
        ) as execute:
            code, stdout, stderr = self._run_cli(
                [
                    "recover",
                    "--home",
                    str(custom_home),
                    "--bin-dir",
                    str(custom_bin),
                    "--dry-run",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertFalse(custom_home.exists())
        self.assertFalse(custom_bin.exists())
        classify.assert_called_once_with(home=custom_home, bin_dir=custom_bin)
        execute.assert_not_called()
        payload = json.loads(stdout)
        self.assertEqual(
            payload["diagnostics"], ["classification diagnostics preserved"]
        )

        custom_data = self.root / "cli-env-data"
        custom_config = self.root / "cli-env-config"
        env = {
            "HOME": str(custom_home),
            "XDG_DATA_HOME": str(custom_data),
            "XDG_CONFIG_HOME": str(custom_config),
        }
        with patch.dict(os.environ, env, clear=False):
            code, stdout, stderr = self._run_cli(["recover", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        custom_root = custom_data / "superpowers-hybrid"
        self.assertEqual(
            payload["journal"]["path"], str(custom_root / "transaction.json")
        )
        self.assertEqual(
            payload["current"]["path"], str(custom_root / "current")
        )
        self.assertEqual(
            payload["state"]["path"], str(custom_root / "state.json")
        )
        self.assertEqual(
            payload["managed_links"]["links"]["delegate_cli"]["path"],
            str(custom_home / ".local" / "bin" / "delegate-cli"),
        )
        self.assertEqual(
            payload["managed_links"]["links"]["opencode_skill"]["path"],
            str(custom_config / "opencode" / "skills" / "superpowers-hybrid"),
        )
        self.assertFalse(custom_data.exists())
        self.assertFalse(custom_config.exists())

    def test_cli_recover_effective_execution_and_no_action_json_exit_codes(self):
        case = self._prepare_recovery_case("upgrade", "restore_current")
        journal_bytes = self.journal_path.read_bytes()
        with patch.object(
            self.mod,
            "classify_recovery",
            side_effect=AssertionError(
                "effective recovery must invoke execute_recovery, not pre-classify"
            ),
        ):
            code, stdout, stderr = self._run_cli(
                ["recover", "--home", str(self.home)]
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertEqual(payload["command"], "recover")
        self.assertFalse(payload["dry_run"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "finalized")
        self.assertEqual(payload["action"], "restore_current")
        self.assertEqual(payload["proposed_action"], "restore_current")
        self.assertTrue(payload["finalized"])
        self.assertTrue(payload["restored_current"])
        self.assertTrue(payload["mutated"])
        self.assertFalse(payload["mutation_uncertain"])
        self.assertTrue(payload["journal"]["removal_confirmed"])
        self.assertTrue(payload["journal"]["removal_durability_confirmed"])
        self.assertEqual(
            payload["observed"]["journal"]["classification"], "absent"
        )
        self.assertEqual(payload["journal"]["observed_classification"], "absent")
        self.assertFalse(os.path.lexists(self.journal_path))
        self.assertEqual(os.readlink(self.current), case["before_target"])
        self.assertEqual(self.state_path.read_bytes(), case["before_state"])
        self._assert_no_recovery_cli_payloads(payload, journal_bytes)

        code, stdout, stderr = self._run_cli(
            ["recover", "--home", str(self.home)]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "no_action")
        self.assertEqual(payload["action"], "none")
        self.assertFalse(payload["blocked"])
        self.assertFalse(payload["finalized"])
        self.assertFalse(payload["mutated"])
        self.assertIn(
            "does not establish installation health",
            " ".join(payload["diagnostics"]),
        )
        self._assert_no_recovery_cli_payloads(payload)

    def test_cli_recover_blocked_and_operational_failure_exit_codes(self):
        self.journal_path.write_text("{invalid journal", encoding="utf-8")
        invalid_bytes = self.journal_path.read_bytes()
        before = snapshot_tree(self.home)
        code, stdout, stderr = self._run_cli(
            ["recover", "--home", str(self.home)]
        )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertEqual(snapshot_tree(self.home), before)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["status"], "blocked")
        self.assertTrue(payload["blocked"])
        self.assertFalse(payload["finalized"])
        self.assertFalse(payload["mutated"])
        self.assertTrue(payload["error"])
        self.assertEqual(
            payload["classification"]["journal"]["classification"], "invalid"
        )
        self._assert_no_recovery_cli_payloads(payload, invalid_bytes)

        partial = {
            "ok": False,
            "status": "error",
            "action": "restore_current",
            "blocked": False,
            "finalized": False,
            "restored_current": False,
            "mutated": True,
            "mutation_uncertain": False,
            "error": "directory synchronization failed",
            "original_error": "OSError",
            "failure_stage": "current_restoration_directory_sync",
            "diagnostics": ["directory synchronization failed"],
            "observed": {"journal": {"classification": "valid"}},
            "journal": {
                "observed_classification": "valid",
                "removed": False,
                "removal_confirmed": False,
                "removal_durability_confirmed": False,
            },
            "before": {
                "action": "restore_current",
                "blocked": False,
                "blocking_reasons": [],
                "diagnostics": [],
            },
        }
        with patch.object(
            self.mod, "execute_recovery", return_value=partial
        ) as execute:
            code, stdout, stderr = self._run_cli(
                ["recover", "--home", str(self.home)]
            )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        execute.assert_called_once_with(home=self.home, bin_dir=None)
        payload = json.loads(stdout)
        self.assertEqual(payload["command"], "recover")
        self.assertFalse(payload["dry_run"])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["status"], "error")
        self.assertTrue(payload["mutated"])
        self.assertFalse(payload["finalized"])
        self.assertEqual(payload["error"], "directory synchronization failed")
        self.assertEqual(payload["original_error"], "OSError")
        self.assertEqual(
            payload["failure_stage"], "current_restoration_directory_sync"
        )
        self.assertEqual(
            payload["observed"]["journal"]["classification"], "valid"
        )
        self.assertFalse(payload["journal"]["removal_durability_confirmed"])
        self._assert_no_recovery_cli_payloads(payload)

    def test_cli_recover_interruptions_are_not_swallowed(self):
        for exc_type in (KeyboardInterrupt, SystemExit):
            for dry_run in (False, True):
                with self.subTest(exc=exc_type.__name__, dry_run=dry_run):
                    target = (
                        "classify_recovery"
                        if dry_run
                        else "execute_recovery"
                    )
                    error = exc_type() if exc_type is KeyboardInterrupt else exc_type(7)
                    argv = ["recover", "--home", str(self.home)]
                    if dry_run:
                        argv.append("--dry-run")
                    with patch.object(
                        self.mod, target, side_effect=error
                    ), patch("sys.stdout", new=io.StringIO()) as out, patch(
                        "sys.stderr", new=io.StringIO()
                    ):
                        with self.assertRaises(exc_type) as ctx:
                            self.mod.main(argv)
                    if exc_type is SystemExit:
                        self.assertEqual(ctx.exception.code, 7)
                    self.assertEqual(out.getvalue(), "")

    def test_execute_recovery_matrix_for_upgrade_and_rollback_journals(self):
        for operation in ("upgrade", "rollback"):
            for case in (
                "before_before",
                "after_before",
                "after_after",
                "before_after",
            ):
                with self.subTest(operation=operation, case=case):
                    (
                        before_commit,
                        before_state,
                        after_commit,
                        after_state,
                    ) = self._publish_journal(operation)
                    before_target = f"releases/{before_commit}"
                    after_target = f"releases/{after_commit}"
                    journal_bytes = self.journal_path.read_bytes()
                    if case == "before_before":
                        self._set_current(before_target)
                        self._set_state(before_state)
                    elif case == "after_before":
                        self._set_current(after_target)
                        self._set_state(before_state)
                    elif case == "after_after":
                        self._set_current(after_target)
                        self._set_state(after_state)
                    else:
                        self._set_current(before_target)
                        self._set_state(after_state)

                    if case == "before_after":
                        before_tree = snapshot_tree(self.home)
                        state_signature = self._file_signature(self.state_path)
                        current_signature = self._file_signature(self.current)
                        result = self._execute_without_mutation()
                        self.assertEqual(snapshot_tree(self.home), before_tree)
                        self.assertFalse(result["ok"])
                        self.assertEqual(result["status"], "blocked")
                        self.assertEqual(result["action"], "blocked")
                        self.assertTrue(result["blocked"])
                        self.assertEqual(
                            result["before"]["application_state"], "conflicting"
                        )
                        self.assertFalse(result["finalized"])
                        self.assertFalse(result["restored_current"])
                        self.assertFalse(result["mutated"])
                        self.assertFalse(result["mutation_uncertain"])
                        self.assertIn("conflicting", result["error"])
                        journal = result["journal"]
                        self.assertFalse(journal["removal_attempted"])
                        self.assertFalse(journal["removed"])
                        self.assertFalse(journal["removal_confirmed"])
                        self.assertTrue(journal["present"])
                        self.assertEqual(
                            journal["observed_classification"], "valid"
                        )
                        self.assertEqual(journal["observed_change"], "unchanged")
                        self.assertTrue(journal["content_matches_captured"])
                        self.assertFalse(
                            journal["observed_changed_from_before"]
                        )
                        self.assertEqual(
                            self.journal_path.read_bytes(), journal_bytes
                        )
                        self.assertEqual(
                            self.state_path.read_bytes(), after_state
                        )
                        self.assertEqual(
                            os.readlink(self.current), before_target
                        )
                        self.assertEqual(
                            self._file_signature(self.state_path),
                            state_signature,
                        )
                        self.assertEqual(
                            self._file_signature(self.current),
                            current_signature,
                        )
                        continue

                    state_signature = self._file_signature(self.state_path)
                    current_signature = self._file_signature(self.current)
                    result, calls = self._execute_tracked()
                    self._assert_no_state_payloads(result)
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["status"], "finalized")
                    self.assertFalse(result["blocked"])
                    self.assertTrue(result["finalized"])
                    self.assertTrue(result["mutated"])
                    self.assertFalse(result["mutation_uncertain"])
                    self.assertIsNone(result["error"])
                    self.assertEqual(
                        result["journal"]["observed_change"], "removed"
                    )
                    self.assertTrue(
                        result["journal"]["observed_changed_from_before"]
                    )
                    self.assertTrue(
                        result["journal"]["removal_operation_confirmed"]
                    )
                    self.assertTrue(
                        result["journal"]["removal_durability_confirmed"]
                    )
                    self.assertTrue(result["journal"]["removed"])
                    self.assertTrue(
                        result["journal"]["removal_confirmed"]
                    )
                    self.assertFalse(result["journal"]["present"])
                    self.assertEqual(
                        result["journal"]["observed_classification"], "absent"
                    )
                    self.assertEqual(
                        result["observed"]["journal"]["classification"],
                        "absent",
                    )
                    self.assertEqual(calls["unlink"], [self.journal_path])
                    self.assertEqual(calls["state_sync"], [self.state_path])
                    self.assertTrue(calls["dir_sync"])
                    self.assertTrue(
                        all(
                            directory == self.data_root
                            for directory in calls["dir_sync"]
                        )
                    )
                    self.assertFalse(os.path.lexists(self.journal_path))
                    self.assertEqual(
                        self.state_path.read_bytes(),
                        before_state
                        if case in ("before_before", "after_before")
                        else after_state,
                    )
                    self.assertEqual(
                        self._file_signature(self.state_path),
                        state_signature,
                    )

                    if case == "after_before":
                        self.assertEqual(result["action"], "restore_current")
                        self.assertTrue(result["restored_current"])
                        self.assertEqual(
                            calls["publish_current"],
                            [(self.current, before_target)],
                        )
                        self.assertEqual(len(calls["dir_sync"]), 3)
                        self.assertEqual(
                            os.readlink(self.current), before_target
                        )
                    else:
                        self.assertEqual(result["action"], "finalize")
                        self.assertFalse(result["restored_current"])
                        self.assertFalse(
                            result["current_publication"]["attempted"]
                        )
                        self.assertEqual(calls["publish_current"], [])
                        self.assertEqual(len(calls["dir_sync"]), 2)
                        self.assertEqual(
                            os.readlink(self.current),
                            before_target
                            if case == "before_before"
                            else after_target,
                        )
                        self.assertEqual(
                            self._file_signature(self.current),
                            current_signature,
                        )

    def test_execute_recovery_with_absent_journal_has_no_action(self):
        self.assertFalse(os.path.lexists(self.journal_path))
        before_tree = snapshot_tree(self.home)
        result = self._execute_without_mutation()
        self.assertEqual(snapshot_tree(self.home), before_tree)
        self._assert_no_state_payloads(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "no_action")
        self.assertEqual(result["action"], "none")
        self.assertFalse(result["blocked"])
        self.assertFalse(result["finalized"])
        self.assertFalse(result["restored_current"])
        self.assertFalse(result["mutated"])
        self.assertFalse(result["mutation_uncertain"])
        self.assertIsNone(result["error"])
        journal = result["journal"]
        self.assertEqual(journal["observed_classification"], "absent")
        self.assertEqual(journal["observed_change"], "absent")
        self.assertFalse(journal["observed_changed_from_before"])
        self.assertIsNone(journal["content_matches_captured"])
        self.assertFalse(journal["present"])
        self.assertFalse(journal["removal_attempted"])
        self.assertFalse(journal["removed"])
        self.assertIn(
            "does not establish installation health",
            " ".join(result["diagnostics"]),
        )
        self.assertFalse(os.path.lexists(self.journal_path))

    def test_execute_recovery_invalid_journal_blocks_and_preserves_evidence(self):
        self.journal_path.write_bytes(b"{invalid journal bytes\n")
        invalid_bytes = self.journal_path.read_bytes()
        before_tree = snapshot_tree(self.home)
        result = self._execute_without_mutation()
        self.assertEqual(snapshot_tree(self.home), before_tree)
        self._assert_no_state_payloads(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["action"], "blocked")
        self.assertTrue(result["blocked"])
        self.assertFalse(result["finalized"])
        self.assertFalse(result["restored_current"])
        self.assertFalse(result["mutated"])
        self.assertFalse(result["mutation_uncertain"])
        self.assertIn("invalid", result["error"])
        journal = result["journal"]
        self.assertEqual(journal["observed_classification"], "invalid")
        self.assertEqual(journal["observed_change"], "unchanged")
        self.assertTrue(journal["content_matches_captured"])
        self.assertFalse(journal["observed_changed_from_before"])
        self.assertTrue(journal["present"])
        self.assertFalse(journal["removed"])
        self.assertFalse(journal["removal_attempted"])
        self.assertEqual(self.journal_path.read_bytes(), invalid_bytes)

    def test_execute_recovery_unverifiable_journal_reports_unknown_content(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_b)
        self._set_state(self.state_a)
        journal_bytes = self.journal_path.read_bytes()
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == self.journal_path:
                raise PermissionError("simulated journal read failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            result = self._execute_without_mutation()
        self._assert_no_state_payloads(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["action"], "blocked")
        self.assertTrue(result["blocked"])
        self.assertIn("simulated journal read failure", result["error"])
        journal = result["journal"]
        self.assertEqual(
            journal["observed_classification"], "inspection_error"
        )
        self.assertEqual(journal["observed_change"], "unverifiable")
        self.assertIsNone(journal["content_matches_captured"])
        self.assertIsNone(journal["observed_changed_from_before"])
        self.assertIsNone(journal["present"])
        self.assertFalse(journal["removal_attempted"])
        self.assertFalse(journal["removed"])
        self.assertIsNone(journal["observed_sha256"])
        self.assertIsNone(journal["observed_byte_length"])
        self.assertIsNone(journal["captured_sha256"])
        self.assertIsNone(journal["captured_byte_length"])
        self.assertIn(
            "simulated journal read failure", journal["observation_error"]
        )
        self.assertEqual(self.journal_path.read_bytes(), journal_bytes)
        self.assertEqual(self.state_path.read_bytes(), self.state_a)
        self.assertEqual(os.readlink(self.current), self.target_b)

    def test_execute_recovery_blocks_changed_current_and_state_before_mutation(self):
        for operation in ("upgrade", "rollback"):
            for artifact in ("current", "state"):
                with self.subTest(operation=operation, artifact=artifact):
                    (
                        before_commit,
                        before_state,
                        after_commit,
                        after_state,
                    ) = self._publish_journal(operation)
                    before_target = f"releases/{before_commit}"
                    after_target = f"releases/{after_commit}"
                    self._set_current(after_target)
                    self._set_state(before_state)
                    journal_bytes = self.journal_path.read_bytes()
                    real_classify = self.mod._classify_recovery_from_journal
                    calls = {"n": 0}

                    def classify_then_change(
                        data_root, specs, inspected, *, _artifact=artifact
                    ):
                        classified = real_classify(
                            data_root, specs, inspected
                        )
                        calls["n"] += 1
                        if calls["n"] == 1:
                            if _artifact == "current":
                                os.unlink(self.current)
                                os.symlink(before_target, self.current)
                            else:
                                self.state_path.write_bytes(after_state)
                        return classified

                    with patch.object(
                        self.mod,
                        "_classify_recovery_from_journal",
                        side_effect=classify_then_change,
                    ):
                        result = self._execute_without_mutation()
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(result["action"], "restore_current")
                    self.assertTrue(result["blocked"])
                    self.assertEqual(
                        result["failure_stage"],
                        "pre_mutation_revalidation",
                    )
                    self.assertIn(
                        "Refusing recovery before mutation", result["error"]
                    )
                    self.assertIsNotNone(result["original_error"])
                    self.assertFalse(result["finalized"])
                    self.assertFalse(result["restored_current"])
                    self.assertFalse(result["mutated"])
                    self.assertFalse(result["mutation_uncertain"])
                    self.assertFalse(
                        result["journal"]["removal_attempted"]
                    )
                    self.assertFalse(result["journal"]["removed"])
                    self.assertTrue(result["journal"]["present"])
                    self.assertEqual(
                        result["journal"]["observed_change"], "unchanged"
                    )
                    self.assertEqual(
                        self.journal_path.read_bytes(), journal_bytes
                    )
                    if artifact == "current":
                        self.assertEqual(
                            os.readlink(self.current), before_target
                        )
                        self.assertEqual(
                            self.state_path.read_bytes(), before_state
                        )
                    else:
                        self.assertEqual(os.readlink(self.current), after_target)
                        self.assertEqual(
                            self.state_path.read_bytes(), after_state
                        )

    def test_execute_recovery_blocks_changed_journal_contents_while_present(self):
        for operation in ("upgrade", "rollback"):
            for replacement_kind in ("same_transaction_bytes", "invalid_bytes"):
                with self.subTest(
                    operation=operation, replacement=replacement_kind
                ):
                    (
                        before_commit,
                        before_state,
                        after_commit,
                        _after_state,
                    ) = self._publish_journal(operation)
                    before_target = f"releases/{before_commit}"
                    after_target = f"releases/{after_commit}"
                    self._set_current(after_target)
                    self._set_state(before_state)
                    original = self.journal_path.read_bytes()
                    if replacement_kind == "same_transaction_bytes":
                        replacement = original[:-1] + (
                            b" " if original.endswith(b"\n") else b"\n"
                        )
                    else:
                        replacement = b'{"operation": "upgrade", "broken": '
                    self.assertNotEqual(replacement, original)
                    real_classify = self.mod._classify_recovery_from_journal
                    calls = {"n": 0}

                    def classify_then_replace(data_root, specs, inspected):
                        classified = real_classify(
                            data_root, specs, inspected
                        )
                        calls["n"] += 1
                        if calls["n"] == 1:
                            self.journal_path.write_bytes(replacement)
                        return classified

                    with patch.object(
                        self.mod,
                        "_classify_recovery_from_journal",
                        side_effect=classify_then_replace,
                    ):
                        result = self._execute_without_mutation()
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(result["action"], "restore_current")
                    self.assertTrue(result["blocked"])
                    self.assertEqual(
                        result["failure_stage"],
                        "pre_mutation_revalidation",
                    )
                    self.assertIn(
                        "Refusing recovery before mutation", result["error"]
                    )
                    if replacement_kind == "same_transaction_bytes":
                        self.assertIn(
                            "captured journal", result["original_error"]
                        )
                    else:
                        self.assertIn(
                            "no longer valid", result["original_error"]
                        )
                        self.assertIn(
                            "Malformed transaction journal JSON",
                            result["original_error"],
                        )
                    self.assertFalse(result["finalized"])
                    self.assertFalse(result["mutated"])
                    self.assertFalse(result["mutation_uncertain"])
                    journal = result["journal"]
                    self.assertTrue(journal["present"])
                    self.assertFalse(journal["removed"])
                    self.assertFalse(journal["removal_attempted"])
                    self.assertEqual(
                        journal["observed_classification"],
                        "valid"
                        if replacement_kind == "same_transaction_bytes"
                        else "invalid",
                    )
                    if replacement_kind == "invalid_bytes":
                        self.assertIn(
                            "Malformed transaction journal JSON",
                            journal["observation_error"],
                        )
                    self.assertEqual(journal["observed_change"], "changed")
                    self.assertTrue(journal["observed_changed_from_before"])
                    self.assertFalse(journal["content_matches_captured"])
                    self.assertEqual(
                        journal["observed_sha256"],
                        hashlib.sha256(replacement).hexdigest(),
                    )
                    self.assertEqual(
                        journal["observed_byte_length"], len(replacement)
                    )
                    self.assertEqual(
                        journal["captured_sha256"],
                        hashlib.sha256(original).hexdigest(),
                    )
                    self.assertEqual(
                        journal["captured_byte_length"], len(original)
                    )
                    self.assertEqual(
                        self.journal_path.read_bytes(), replacement
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), before_state
                    )
                    self.assertEqual(os.readlink(self.current), after_target)
                    self.assertNotIn(
                        replacement.decode("utf-8", errors="ignore"),
                        json.dumps(result),
                    )

    def test_execute_recovery_blocks_invalid_required_release_without_mutation(self):
        for operation in ("upgrade", "rollback"):
            with self.subTest(operation=operation):
                (
                    before_commit,
                    before_state,
                    _after_commit,
                    _after_state,
                ) = self._publish_journal(operation)
                before_target = f"releases/{before_commit}"
                self._set_current(before_target)
                self._set_state(before_state)
                release_dir = self.data_root / "releases" / before_commit
                extra = release_dir / "extra-invalid.txt"
                extra.write_text("unexpected release file\n", encoding="utf-8")
                journal_bytes = self.journal_path.read_bytes()
                before_tree = snapshot_tree(self.home)
                result = self._execute_without_mutation()
                self.assertEqual(snapshot_tree(self.home), before_tree)
                self._assert_no_state_payloads(result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["action"], "blocked")
                self.assertTrue(result["blocked"])
                self.assertFalse(result["finalized"])
                self.assertFalse(result["mutated"])
                self.assertIn("Required release", result["error"])
                required = result["before"]["required_release"]
                self.assertEqual(required["commit"], before_commit)
                self.assertEqual(required["status"], "invalid")
                self.assertFalse(required["valid"])
                self.assertEqual(
                    result["journal"]["observed_change"], "unchanged"
                )
                self.assertTrue(result["journal"]["content_matches_captured"])
                self.assertEqual(
                    self.journal_path.read_bytes(), journal_bytes
                )
                self.assertEqual(
                    extra.read_text(encoding="utf-8"),
                    "unexpected release file\n",
                )
                self.assertEqual(
                    self.state_path.read_bytes(), before_state
                )
                self.assertEqual(os.readlink(self.current), before_target)

    def test_execute_recovery_blocks_invalid_managed_links_without_mutation(self):
        for operation in ("upgrade", "rollback"):
            for link_issue in ("foreign", "missing"):
                with self.subTest(
                    operation=operation, link_issue=link_issue
                ):
                    (
                        before_commit,
                        before_state,
                        _after_commit,
                        _after_state,
                    ) = self._publish_journal(operation)
                    before_target = f"releases/{before_commit}"
                    self._set_current(before_target)
                    self._set_state(before_state)
                    link_path = self._managed_paths()["codex_skill"]
                    self._relink_managed()
                    self._remove_path(link_path)
                    if link_issue == "foreign":
                        foreign = self.root / f"foreign-{operation}"
                        foreign.write_text("foreign\n", encoding="utf-8")
                        link_path.symlink_to(foreign)
                    journal_bytes = self.journal_path.read_bytes()
                    before_tree = snapshot_tree(self.home)
                    result = self._execute_without_mutation()
                    self.assertEqual(snapshot_tree(self.home), before_tree)
                    self._assert_no_state_payloads(result)
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["status"], "blocked")
                    self.assertEqual(result["action"], "blocked")
                    self.assertTrue(result["blocked"])
                    self.assertFalse(result["finalized"])
                    self.assertFalse(result["mutated"])
                    self.assertIn(
                        "Managed link ownership check failed",
                        result["error"],
                    )
                    links = result["before"]["managed_links"]
                    self.assertFalse(links["valid"])
                    self.assertEqual(
                        links["links"]["codex_skill"]["classification"],
                        link_issue,
                    )
                    self.assertEqual(
                        self.journal_path.read_bytes(), journal_bytes
                    )
                    if link_issue == "foreign":
                        self.assertEqual(
                            os.readlink(link_path),
                            str(foreign),
                        )
                        self.assertEqual(
                            foreign.read_text(encoding="utf-8"),
                            "foreign\n",
                        )
                    else:
                        self.assertFalse(os.path.lexists(link_path))
                    self.assertFalse(os.path.lexists(self.journal_path) is False)

    def test_execute_recovery_without_git_or_source_checkout(self):
        self.repo.rename(self.root / "source-checkout-removed")
        for operation in ("upgrade", "rollback"):
            with self.subTest(operation=operation):
                (
                    before_commit,
                    before_state,
                    after_commit,
                    _after_state,
                ) = self._publish_journal(operation)
                before_target = f"releases/{before_commit}"
                after_target = f"releases/{after_commit}"
                self._set_current(after_target)
                self._set_state(before_state)
                state_signature = self._file_signature(self.state_path)
                with patch.object(
                    self.mod,
                    "_run_git",
                    side_effect=AssertionError("git must not be invoked"),
                ), patch(
                    "subprocess.run",
                    side_effect=AssertionError(
                        "subprocess must not be invoked"
                    ),
                ):
                    result, calls = self._execute_tracked(
                        repo_root=self.repo
                    )
                self.assertFalse(self.repo.exists())
                self.assertTrue(result["ok"])
                self.assertEqual(result["status"], "finalized")
                self.assertEqual(result["action"], "restore_current")
                self.assertTrue(result["finalized"])
                self.assertTrue(result["restored_current"])
                self.assertTrue(result["mutated"])
                self.assertFalse(result["mutation_uncertain"])
                self.assertEqual(calls["unlink"], [self.journal_path])
                self.assertEqual(
                    calls["publish_current"],
                    [(self.current, before_target)],
                )
                self.assertEqual(os.readlink(self.current), before_target)
                self.assertEqual(
                    self.state_path.read_bytes(), before_state
                )
                self.assertEqual(
                    self._file_signature(self.state_path), state_signature
                )
                self.assertFalse(os.path.lexists(self.journal_path))

    def test_execute_recovery_restore_reports_latest_current_observation(self):
        for operation in ("upgrade", "rollback"):
            with self.subTest(operation=operation):
                (
                    before_commit,
                    before_state,
                    after_commit,
                    _after_state,
                ) = self._publish_journal(operation)
                before_target = f"releases/{before_commit}"
                after_target = f"releases/{after_commit}"
                self._set_current(after_target)
                self._set_state(before_state)
                mutated = {"done": False}

                def revert_current_after_journal_sync(directory):
                    if (
                        directory == self.data_root
                        and not os.path.lexists(self.journal_path)
                        and not mutated["done"]
                    ):
                        mutated["done"] = True
                        os.unlink(self.current)
                        os.symlink(after_target, self.current)

                result, calls = self._execute_tracked(
                    after_dir_sync=revert_current_after_journal_sync
                )
                self.assertTrue(mutated["done"])
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "error")
                self.assertFalse(result["finalized"])
                self.assertTrue(result["mutated"])
                self.assertFalse(result["mutation_uncertain"])
                self.assertIsNone(result["original_error"])
                self.assertIn(before_target, result["error"])
                self.assertIn("final current pointer", result["error"])
                self.assertEqual(
                    result["mutation_diagnostics"]["observation_errors"], []
                )
                publication = result["current_publication"]
                self.assertTrue(publication["attempted"])
                self.assertTrue(publication["operation_confirmed"])
                self.assertTrue(publication["directory_sync_confirmed"])
                self.assertTrue(publication["durability_confirmed"])
                self.assertFalse(publication["published"])
                self.assertFalse(result["restored_current"])
                self.assertFalse(
                    publication["observed"]["matches_expected_target"]
                )
                self.assertFalse(
                    publication["observed"]["changed_from_before"]
                )
                self.assertEqual(
                    result["observed"]["current"]["target"], after_target
                )
                self.assertFalse(
                    result["observed"]["current"]["matches_expected_target"]
                )
                self.assertFalse(
                    result["mutation_diagnostics"][
                        "current_changed_from_before"
                    ]
                )
                self.assertTrue(result["journal"]["removed"])
                self.assertTrue(
                    result["journal"]["removal_operation_confirmed"]
                )
                self.assertTrue(
                    result["journal"]["removal_durability_confirmed"]
                )
                self.assertTrue(
                    result["state_synchronization"]["state_file_confirmed"]
                )
                self.assertTrue(
                    result["state_synchronization"][
                        "containing_directory_confirmed"
                    ]
                )
                self.assertFalse(os.path.lexists(self.journal_path))
                self.assertEqual(os.readlink(self.current), after_target)
                self.assertEqual(
                    self.state_path.read_bytes(), before_state
                )
                self.assertEqual(calls["unlink"], [self.journal_path])

    def test_execute_recovery_finalize_reports_replaced_journal_observation(self):
        for operation in ("upgrade", "rollback"):
            with self.subTest(operation=operation):
                (
                    before_commit,
                    before_state,
                    _after_commit,
                    _after_state,
                ) = self._publish_journal(operation)
                before_target = f"releases/{before_commit}"
                self._set_current(before_target)
                self._set_state(before_state)
                original = self.journal_path.read_bytes()
                replacement = original[:-1] + (
                    b" " if original.endswith(b"\n") else b"\n"
                )
                self.assertNotEqual(replacement, original)
                replaced = {"done": False}

                def replace_after_removal_sync(directory):
                    if (
                        directory == self.data_root
                        and not os.path.lexists(self.journal_path)
                        and not replaced["done"]
                    ):
                        replaced["done"] = True
                        self.journal_path.write_bytes(replacement)

                result, calls = self._execute_tracked(
                    after_dir_sync=replace_after_removal_sync
                )
                self.assertTrue(replaced["done"])
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "error")
                self.assertFalse(result["finalized"])
                self.assertTrue(result["mutated"])
                self.assertFalse(result["mutation_uncertain"])
                self.assertIsNone(result["original_error"])
                self.assertIn("final transaction journal", result["error"])
                self.assertIn("still present", result["error"])
                self.assertEqual(
                    result["mutation_diagnostics"]["observation_errors"], []
                )
                journal = result["journal"]
                self.assertTrue(journal["removal_attempted"])
                self.assertTrue(journal["removal_operation_confirmed"])
                self.assertTrue(journal["removal_durability_confirmed"])
                self.assertFalse(journal["removed"])
                self.assertFalse(journal["removal_confirmed"])
                self.assertTrue(journal["present"])
                self.assertEqual(journal["observed_classification"], "valid")
                self.assertEqual(journal["observed_change"], "changed")
                self.assertTrue(journal["observed_changed_from_before"])
                self.assertFalse(journal["content_matches_captured"])
                self.assertEqual(
                    journal["observed_sha256"],
                    hashlib.sha256(replacement).hexdigest(),
                )
                self.assertEqual(
                    journal["observed_byte_length"], len(replacement)
                )
                self.assertEqual(
                    journal["captured_sha256"],
                    hashlib.sha256(original).hexdigest(),
                )
                self.assertEqual(
                    self.journal_path.read_bytes(), replacement
                )
                self.assertEqual(calls["unlink"], [self.journal_path])
                self.assertEqual(
                    self.state_path.read_bytes(), before_state
                )
                self.assertEqual(os.readlink(self.current), before_target)

    def test_execute_recovery_rejects_final_state_bytes_changed_after_removal(self):
        for operation in ("upgrade", "rollback"):
            with self.subTest(operation=operation):
                (
                    before_commit,
                    before_state,
                    after_commit,
                    _after_state,
                ) = self._publish_journal(operation)
                before_target = f"releases/{before_commit}"
                after_target = f"releases/{after_commit}"
                self._set_current(after_target)
                self._set_state(before_state)
                changed = {"done": False}

                def change_state_after_removal_sync(directory):
                    if (
                        directory == self.data_root
                        and not os.path.lexists(self.journal_path)
                        and not changed["done"]
                    ):
                        changed["done"] = True
                        self.state_path.write_bytes(before_state + b" ")

                result, calls = self._execute_tracked(
                    after_dir_sync=change_state_after_removal_sync
                )
                self.assertTrue(changed["done"])
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "error")
                self.assertFalse(result["finalized"])
                self.assertTrue(result["mutated"])
                self.assertFalse(result["mutation_uncertain"])
                self.assertIsNone(result["original_error"])
                self.assertIn("final state file", result["error"])
                self.assertEqual(
                    result["mutation_diagnostics"]["observation_errors"], []
                )
                self.assertTrue(result["restored_current"])
                publication = result["current_publication"]
                self.assertTrue(publication["operation_confirmed"])
                self.assertTrue(publication["directory_sync_confirmed"])
                self.assertTrue(publication["durability_confirmed"])
                self.assertTrue(publication["published"])
                self.assertTrue(result["journal"]["removed"])
                self.assertTrue(
                    result["journal"]["removal_operation_confirmed"]
                )
                self.assertTrue(
                    result["journal"]["removal_durability_confirmed"]
                )
                self.assertTrue(
                    result["state_synchronization"]["state_file_confirmed"]
                )
                self.assertTrue(
                    result["state_synchronization"][
                        "containing_directory_confirmed"
                    ]
                )
                self.assertEqual(calls["unlink"], [self.journal_path])
                self.assertFalse(os.path.lexists(self.journal_path))
                self.assertEqual(
                    self.state_path.read_bytes(), before_state + b" "
                )
                self.assertEqual(os.readlink(self.current), before_target)

    def test_execute_recovery_reports_observation_failures_after_return(self):
        for operation in ("upgrade", "rollback"):
            for target in ("current", "journal"):
                with self.subTest(operation=operation, target=target):
                    (
                        before_commit,
                        before_state,
                        after_commit,
                        _after_state,
                    ) = self._publish_journal(operation)
                    before_target = f"releases/{before_commit}"
                    after_target = f"releases/{after_commit}"
                    if target == "current":
                        self._set_current(after_target)
                    else:
                        self._set_current(before_target)
                    self._set_state(before_state)
                    active = {"on": False}

                    def activate_after_journal_sync(directory):
                        if (
                            directory == self.data_root
                            and not os.path.lexists(self.journal_path)
                        ):
                            active["on"] = True

                    real_lstat = Path.lstat
                    failing_path = (
                        self.current if target == "current" else self.journal_path
                    )

                    def failing_lstat(path):
                        if active["on"] and Path(path) == failing_path:
                            raise PermissionError(
                                f"simulated {target} observation failure "
                                "after finalization"
                            )
                        return real_lstat(path)

                    with patch.object(Path, "lstat", failing_lstat):
                        result, calls = self._execute_tracked(
                            after_dir_sync=activate_after_journal_sync
                        )
                    self.assertTrue(active["on"])
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["status"], "error")
                    self.assertFalse(result["finalized"])
                    self.assertTrue(result["mutated"])
                    self.assertTrue(result["mutation_uncertain"])
                    self.assertFalse(result["restored_current"])
                    self.assertIsNone(result["original_error"])
                    self.assertTrue(
                        result["state_synchronization"]["state_file_confirmed"]
                    )
                    self.assertTrue(
                        result["state_synchronization"][
                            "containing_directory_confirmed"
                        ]
                    )
                    self.assertIn(
                        f"simulated {target} observation failure", result["error"]
                    )
                    self.assertTrue(
                        any(
                            f"simulated {target} observation failure" in message
                            for message in result["diagnostics"]
                        )
                    )
                    self.assertEqual(calls["unlink"], [self.journal_path])
                    self.assertFalse(os.path.lexists(self.journal_path))
                    self.assertEqual(
                        self.state_path.read_bytes(), before_state
                    )
                    if target == "current":
                        self.assertEqual(result["action"], "restore_current")
                        publication = result["current_publication"]
                        self.assertTrue(publication["attempted"])
                        self.assertTrue(publication["operation_confirmed"])
                        self.assertTrue(publication["directory_sync_confirmed"])
                        self.assertFalse(publication["published"])
                        self.assertEqual(
                            publication["observed"]["observation"],
                            "unverifiable",
                        )
                        self.assertEqual(
                            publication["observed"]["kind"],
                            "inspection_error",
                        )
                        self.assertIn(
                            "simulated current observation failure",
                            publication["observed"]["error"],
                        )
                        self.assertTrue(result["journal"]["removed"])
                        self.assertEqual(
                            result["journal"]["observed_change"], "removed"
                        )
                        self.assertEqual(
                            os.readlink(self.current), before_target
                        )
                    else:
                        self.assertEqual(result["action"], "finalize")
                        journal = result["journal"]
                        self.assertTrue(
                            journal["removal_operation_confirmed"]
                        )
                        self.assertTrue(
                            journal["removal_durability_confirmed"]
                        )
                        self.assertFalse(journal["removed"])
                        self.assertFalse(journal["removal_confirmed"])
                        self.assertIsNone(journal["present"])
                        self.assertEqual(
                            journal["observed_change"], "unverifiable"
                        )
                        self.assertIsNone(
                            journal["observed_changed_from_before"]
                        )
                        self.assertIsNone(journal["content_matches_captured"])
                        self.assertEqual(
                            journal["observed_classification"],
                            "inspection_error",
                        )
                        self.assertIn(
                            "simulated journal observation failure",
                            journal["observation_error"],
                        )
                        self.assertIn(
                            "simulated journal observation failure",
                            result["mutation_diagnostics"]["observation_errors"][0],
                        )

    def test_execute_recovery_pre_removal_verification_failure_blocks_finalization(self):
        for operation in ("upgrade", "rollback"):
            with self.subTest(operation=operation):
                (
                    before_commit,
                    before_state,
                    _after_commit,
                    after_state,
                ) = self._publish_journal(operation)
                before_target = f"releases/{before_commit}"
                self._set_current(before_target)
                self._set_state(before_state)
                journal_bytes = self.journal_path.read_bytes()
                changed = {"done": False}

                def change_state_before_removal(directory):
                    if (
                        directory == self.data_root
                        and self.journal_path.exists()
                        and not changed["done"]
                    ):
                        changed["done"] = True
                        self.state_path.write_bytes(after_state)

                result, calls = self._execute_tracked(
                    after_dir_sync=change_state_before_removal
                )
                self.assertTrue(changed["done"])
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "error")
                self.assertEqual(result["action"], "finalize")
                self.assertTrue(result["blocked"])
                self.assertEqual(
                    result["failure_stage"], "pre_removal_verification"
                )
                self.assertIn(
                    "Final verification failed before journal removal",
                    result["error"],
                )
                self.assertIsNotNone(result["original_error"])
                self.assertFalse(result["finalized"])
                self.assertFalse(result["restored_current"])
                self.assertFalse(result["mutated"])
                self.assertFalse(result["mutation_uncertain"])
                self.assertFalse(
                    result["journal"]["removal_attempted"]
                )
                self.assertFalse(result["journal"]["removed"])
                self.assertTrue(result["journal"]["present"])
                self.assertEqual(
                    result["journal"]["observed_change"], "unchanged"
                )
                self.assertTrue(result["journal"]["content_matches_captured"])
                self.assertEqual(calls["publish_current"], [])
                self.assertEqual(calls["unlink"], [])
                self.assertEqual(
                    self.journal_path.read_bytes(), journal_bytes
                )
                self.assertEqual(os.readlink(self.current), before_target)
                self.assertEqual(
                    self.state_path.read_bytes(), after_state
                )


        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        read_sizes = []
        real_open = Path.open

        class RecordingHandle:
            def __init__(self, handle):
                self._handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return self._handle.__exit__(*exc_info)

            def read(self, size=-1):
                read_sizes.append(size)
                return self._handle.read(size)

        def recording_open(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            if path == self.state_path:
                return RecordingHandle(handle)
            return handle

        with patch.object(Path, "open", recording_open):
            observed = self.mod._observe_state_snapshot(self.state_path)
        self.assertEqual(observed["observation"], "observed")
        self.assertEqual(observed["kind"], "regular")
        self.assertEqual(observed["bytes"], self.state_a)
        self.assertEqual(
            read_sizes, [self.mod.MAX_STATE_SNAPSHOT_BYTES + 1]
        )

        padded = self.state_a + b" " * (
            self.mod.MAX_STATE_SNAPSHOT_BYTES - len(self.state_a)
        )
        self.assertEqual(len(padded), self.mod.MAX_STATE_SNAPSHOT_BYTES)
        self._set_state(padded)
        read_sizes.clear()
        with patch.object(Path, "open", recording_open):
            observed = self.mod._observe_state_snapshot(self.state_path)
        self.assertEqual(observed["observation"], "observed")
        self.assertEqual(observed["kind"], "regular")
        self.assertEqual(observed["bytes"], padded)
        self.assertEqual(
            read_sizes, [self.mod.MAX_STATE_SNAPSHOT_BYTES + 1]
        )

        self._set_state(self.state_a)
        result = self._classify()
        self.assertEqual(result["state"]["classification"], "before")
        self.assertEqual(
            result["state"]["sha256"],
            hashlib.sha256(self.state_a).hexdigest(),
        )
        self.assertEqual(result["state"]["byte_length"], len(self.state_a))
        self.assertEqual(os.readlink(self.current), self.target_a)
        self.assertTrue(self.journal_path.is_file())

    def test_state_snapshot_rejects_growth_after_initial_inspection(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        read_sizes = []
        real_lstat = Path.lstat
        real_open = Path.open

        class RecordingHandle:
            def __init__(self, handle):
                self._handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return self._handle.__exit__(*exc_info)

            def read(self, size=-1):
                read_sizes.append(size)
                return self._handle.read(size)

        def growing_lstat(path):
            info = real_lstat(path)
            if path == self.state_path:
                with real_open(self.state_path, "ab") as fh:
                    fh.write(
                        b" " * (self.mod.MAX_STATE_SNAPSHOT_BYTES + 1)
                    )
            return info

        def recording_open(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            if path == self.state_path:
                return RecordingHandle(handle)
            return handle

        with patch.object(Path, "lstat", growing_lstat), patch.object(
            Path, "open", recording_open
        ):
            observed = self.mod._observe_state_snapshot(self.state_path)
        self.assertEqual(observed["observation"], "observed")
        self.assertEqual(observed["kind"], "oversized")
        self.assertIsNone(observed["bytes"])
        self.assertIn("maximum size", observed["error"])
        self.assertEqual(
            read_sizes, [self.mod.MAX_STATE_SNAPSHOT_BYTES + 1]
        )
        self.assertTrue(
            all(
                0 <= size <= self.mod.MAX_STATE_SNAPSHOT_BYTES + 1
                for size in read_sizes
            )
        )
        self.assertGreater(
            self.state_path.stat().st_size,
            self.mod.MAX_STATE_SNAPSHOT_BYTES,
        )

    def test_oversized_state_is_distinct_and_blocks_classification_and_recovery(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        oversized = self.state_a + b" " * (
            self.mod.MAX_STATE_SNAPSHOT_BYTES - len(self.state_a) + 1
        )
        self._set_state(oversized)
        self.assertEqual(
            self.state_path.stat().st_size,
            self.mod.MAX_STATE_SNAPSHOT_BYTES + 1,
        )
        result = self._classify()
        self.assertEqual(result["state"]["observed_kind"], "oversized")
        self.assertEqual(result["state"]["classification"], "oversized")
        self.assertNotEqual(
            result["state"]["classification"], "inspection_error"
        )
        self.assertNotEqual(result["state"]["classification"], "unknown")
        self.assertIsNone(result["state"]["sha256"])
        self.assertIsNone(result["state"]["byte_length"])
        self.assertIn("maximum size", result["state"]["error"])
        self.assertEqual(result["application_state"], "indeterminate")
        self.assertTrue(result["blocked"])
        self.assertEqual(result["action"], "blocked")
        self.assertTrue(
            any(
                "oversized" in reason and "maximum size" in reason
                for reason in result["blocking_reasons"]
            )
        )
        self.assertTrue(self.journal_path.is_file())
        self.assertEqual(self.state_path.read_bytes(), oversized)

        before = snapshot_tree(self.home)
        recovered = self.mod.execute_recovery(
            home=self.home, repo_root=self.repo
        )
        self.assertFalse(recovered["ok"])
        self.assertEqual(recovered["status"], "blocked")
        self.assertEqual(recovered["action"], "blocked")
        self.assertTrue(recovered["blocked"])
        self.assertFalse(recovered["mutated"])
        self.assertFalse(recovered["current_publication"]["attempted"])
        self.assertFalse(recovered["journal"]["removal_attempted"])
        self.assertEqual(
            recovered["observed"]["state"]["kind"], "oversized"
        )
        self.assertIn(
            "maximum size", recovered["observed"]["state"]["error"]
        )
        self.assertEqual(snapshot_tree(self.home), before)

    def test_state_snapshot_read_failure_reports_diagnostics(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        real_open = Path.open

        def failing_open(path, *args, **kwargs):
            if path == self.state_path:
                raise PermissionError("simulated state snapshot read failure")
            return real_open(path, *args, **kwargs)

        before = snapshot_tree(self.home)
        with patch.object(Path, "open", failing_open):
            observed = self.mod._observe_state_snapshot(self.state_path)
            self.assertEqual(observed["observation"], "unverifiable")
            self.assertEqual(observed["kind"], "inspection_error")
            self.assertIsNone(observed["bytes"])
            self.assertIn(
                "simulated state snapshot read failure", observed["error"]
            )
            result = self.mod.classify_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertEqual(result["state"]["observed_kind"], "inspection_error")
        self.assertEqual(result["state"]["classification"], "inspection_error")
        self.assertIn(
            "simulated state snapshot read failure", result["state"]["error"]
        )
        self.assertTrue(result["blocked"])
        self.assertEqual(result["action"], "blocked")

        with patch.object(Path, "open", failing_open):
            recovered = self.mod.execute_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertFalse(recovered["ok"])
        self.assertEqual(recovered["status"], "blocked")
        self.assertEqual(
            recovered["observed"]["state"]["kind"], "inspection_error"
        )
        self.assertIn(
            "simulated state snapshot read failure",
            recovered["observed"]["state"]["error"],
        )
        self.assertIn(
            "simulated state snapshot read failure", recovered["error"]
        )
        self.assertEqual(snapshot_tree(self.home), before)

    def test_execute_recovery_reports_current_mutation_when_publication_raises(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_b)
        self._set_state(self.state_a)
        real_publish = self.mod._publish_symlink

        def publish_then_fail(path, target):
            real_publish(path, target)
            raise OSError("simulated publication failure after replace")

        with patch.object(
            self.mod, "_publish_symlink", side_effect=publish_then_fail
        ):
            result = self.mod.execute_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertFalse(result["ok"])
        self.assertEqual(
            result["failure_stage"], "current_restoration_publication"
        )
        self.assertEqual(
            result["original_error"],
            "simulated publication failure after replace",
        )
        self.assertIn(
            "simulated publication failure after replace", result["error"]
        )
        self.assertTrue(result["current_publication"]["attempted"])
        self.assertFalse(
            result["current_publication"]["operation_confirmed"]
        )
        self.assertTrue(result["restored_current"])
        self.assertTrue(result["mutated"])
        self.assertFalse(result["mutation_uncertain"])
        self.assertTrue(
            result["current_publication"]["observed"][
                "matches_expected_target"
            ]
        )
        self.assertTrue(
            result["current_publication"]["observed"]["changed_from_before"]
        )
        self.assertEqual(result["observed"]["current"]["target"], self.target_a)
        self.assertFalse(
            result["current_publication"]["directory_sync_confirmed"]
        )
        self.assertFalse(
            result["current_publication"]["durability_confirmed"]
        )
        self.assertFalse(result["finalized"])
        self.assertTrue(result["journal"]["present"])
        self.assertEqual(os.readlink(self.current), self.target_a)
        self.assertEqual(self.state_path.read_bytes(), self.state_a)
        self.assertTrue(self.journal_path.is_file())

    def test_execute_recovery_reports_current_publication_failure_without_mutation(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_b)
        self._set_state(self.state_a)
        with patch.object(
            self.mod,
            "_publish_symlink",
            side_effect=OSError("simulated publication failure before replace"),
        ):
            result = self.mod.execute_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertFalse(result["ok"])
        self.assertTrue(result["current_publication"]["attempted"])
        self.assertFalse(
            result["current_publication"]["operation_confirmed"]
        )
        self.assertFalse(result["restored_current"])
        self.assertFalse(result["mutated"])
        self.assertFalse(result["mutation_uncertain"])
        self.assertFalse(
            result["current_publication"]["observed"][
                "matches_expected_target"
            ]
        )
        self.assertFalse(
            result["current_publication"]["observed"]["changed_from_before"]
        )
        self.assertEqual(result["observed"]["current"]["target"], self.target_b)
        self.assertFalse(
            result["current_publication"]["directory_sync_confirmed"]
        )
        self.assertEqual(os.readlink(self.current), self.target_b)
        self.assertTrue(self.journal_path.is_file())

    def test_execute_recovery_reports_publication_and_observation_errors(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_b)
        self._set_state(self.state_a)
        real_publish = self.mod._publish_symlink
        real_lstat = Path.lstat
        active = {"on": False}

        def publish_then_fail(path, target):
            real_publish(path, target)
            active["on"] = True
            raise OSError("simulated publication failure after replace")

        def failing_lstat(path):
            if active["on"] and path == self.current:
                raise PermissionError("simulated current observation failure")
            return real_lstat(path)

        with patch.object(
            self.mod, "_publish_symlink", side_effect=publish_then_fail
        ), patch.object(Path, "lstat", failing_lstat):
            result = self.mod.execute_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertFalse(result["ok"])
        self.assertEqual(
            result["original_error"],
            "simulated publication failure after replace",
        )
        self.assertIn(
            "simulated publication failure after replace", result["error"]
        )
        self.assertIn("simulated current observation failure", result["error"])
        self.assertEqual(
            result["observed"]["current"]["observation"], "unverifiable"
        )
        self.assertEqual(
            result["observed"]["current"]["kind"], "inspection_error"
        )
        self.assertIn(
            "simulated current observation failure",
            result["observed"]["current"]["error"],
        )
        self.assertIn(
            "simulated current observation failure",
            result["current_publication"]["observed"]["error"],
        )
        self.assertTrue(result["mutation_uncertain"])
        self.assertTrue(result["mutation_diagnostics"]["uncertain"])
        self.assertTrue(
            any(
                "simulated current observation failure" in message
                for message in result["mutation_diagnostics"][
                    "observation_errors"
                ]
            )
        )
        self.assertFalse(result["current_publication"]["durability_confirmed"])
        self.assertEqual(os.readlink(self.current), self.target_a)
        self.assertTrue(self.journal_path.is_file())

    def test_execute_recovery_reports_journal_removal_after_unlink_raises(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        real_unlink = Path.unlink

        def unlink_then_fail(path, *args, **kwargs):
            result = real_unlink(path, *args, **kwargs)
            if Path(path) == self.journal_path:
                raise PermissionError(
                    "simulated journal removal failure after unlink"
                )
            return result

        with patch.object(Path, "unlink", unlink_then_fail):
            result = self.mod.execute_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_stage"], "journal_removal")
        self.assertEqual(
            result["original_error"],
            "simulated journal removal failure after unlink",
        )
        self.assertIn(
            "simulated journal removal failure after unlink",
            result["error"],
        )
        journal = result["journal"]
        self.assertTrue(journal["removal_attempted"])
        self.assertFalse(journal["removal_operation_confirmed"])
        self.assertTrue(journal["removal_confirmed"])
        self.assertTrue(journal["removed"])
        self.assertFalse(journal["removal_durability_confirmed"])
        self.assertFalse(journal["present"])
        self.assertEqual(journal["observed_classification"], "absent")
        self.assertTrue(journal["observed_changed_from_before"])
        self.assertTrue(result["mutated"])
        self.assertFalse(result["finalized"])
        self.assertFalse(os.path.lexists(self.journal_path))
        self.assertEqual(os.readlink(self.current), self.target_a)
        self.assertEqual(self.state_path.read_bytes(), self.state_a)

    def test_execute_recovery_does_not_claim_journal_removal_durability_without_sync(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        real_sync = self.mod._sync_directory

        def fail_after_removal(directory):
            if not os.path.lexists(self.journal_path):
                raise OSError(
                    "simulated journal removal directory sync failure"
                )
            return real_sync(directory)

        with patch.object(
            self.mod, "_sync_directory", side_effect=fail_after_removal
        ):
            result = self.mod.execute_recovery(
                home=self.home, repo_root=self.repo
            )
        self.assertFalse(result["ok"])
        self.assertEqual(
            result["failure_stage"], "journal_removal_directory_sync"
        )
        self.assertIn(
            "simulated journal removal directory sync failure",
            result["error"],
        )
        journal = result["journal"]
        self.assertTrue(journal["removal_attempted"])
        self.assertTrue(journal["removal_operation_confirmed"])
        self.assertTrue(journal["removal_confirmed"])
        self.assertTrue(journal["removed"])
        self.assertFalse(journal["removal_durability_confirmed"])
        self.assertFalse(journal["present"])
        self.assertTrue(result["mutated"])
        self.assertFalse(result["finalized"])
        self.assertFalse(os.path.lexists(self.journal_path))
        self.assertEqual(os.readlink(self.current), self.target_a)
        self.assertEqual(self.state_path.read_bytes(), self.state_a)

    def test_execute_recovery_restore_publication_failure_before_mutation_preserves_and_retries(self):
        for operation in ("upgrade", "rollback"):
            with self.subTest(operation=operation):
                case = self._prepare_recovery_case(
                    operation, "restore_current"
                )
                state_bytes = case["before_state"]
                state_signature = self._file_signature(self.state_path)
                journal_bytes = self.journal_path.read_bytes()
                journal_sha = hashlib.sha256(journal_bytes).hexdigest()
                link_targets = {
                    key: os.readlink(path)
                    for key, path in self._managed_paths().items()
                }

                def fail_before_publish(path, target):
                    raise OSError(
                        "simulated restore publication failure before replace"
                    )

                result, calls = self._execute_tracked(
                    before_publish_current=fail_before_publish
                )

                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "error")
                self.assertEqual(
                    result["action"],
                    self.mod.RECOVERY_ACTION_RESTORE_CURRENT,
                )
                self.assertFalse(result["blocked"])
                self.assertFalse(result["finalized"])
                self.assertFalse(result["restored_current"])
                self.assertFalse(result["mutated"])
                self.assertFalse(result["mutation_uncertain"])
                self.assertEqual(
                    result["failure_stage"],
                    "current_restoration_publication",
                )
                self.assertEqual(
                    result["original_error"],
                    "simulated restore publication failure before replace",
                )
                self.assertIn(
                    "Failed to restore current pointer", result["error"]
                )
                self.assertIn(
                    "simulated restore publication failure before replace",
                    result["error"],
                )
                publication = result["current_publication"]
                self.assertTrue(publication["attempted"])
                self.assertFalse(publication["operation_confirmed"])
                self.assertFalse(publication["published"])
                self.assertFalse(publication["directory_sync_confirmed"])
                self.assertFalse(publication["durability_confirmed"])
                self.assertEqual(
                    publication["observed"]["target"],
                    case["after_target"],
                )
                self.assertFalse(
                    publication["observed"]["matches_expected_target"]
                )
                self.assertFalse(
                    publication["observed"]["changed_from_before"]
                )
                self.assertEqual(
                    result["observed"]["current"]["target"],
                    case["after_target"],
                )
                journal = result["journal"]
                self.assertTrue(journal["present"])
                self.assertFalse(journal["removal_attempted"])
                self.assertFalse(journal["removed"])
                self.assertFalse(journal["removal_confirmed"])
                self.assertFalse(journal["removal_durability_confirmed"])
                self.assertEqual(journal["observed_change"], "unchanged")
                self.assertTrue(journal["content_matches_captured"])
                self.assertEqual(journal["captured_sha256"], journal_sha)
                self.assertEqual(journal["observed_sha256"], journal_sha)
                self.assertEqual(
                    self.journal_path.read_bytes(), journal_bytes
                )
                self.assertEqual(self.state_path.read_bytes(), state_bytes)
                self.assertEqual(
                    self._file_signature(self.state_path), state_signature
                )
                self.assertEqual(
                    os.readlink(self.current), case["after_target"]
                )
                for key, path in self._managed_paths().items():
                    self.assertEqual(os.readlink(path), link_targets[key])
                self.assertEqual(
                    calls["publish_current"],
                    [(self.current, case["before_target"])],
                )
                self.assertEqual(calls["unlink"], [])
                self.assertEqual(calls["state_sync"], [])
                self.assertEqual(calls["dir_sync"], [])
                self.assertEqual(
                    result["state_synchronization"],
                    {
                        "read_only": True,
                        "state_file_confirmed": False,
                        "containing_directory_confirmed": False,
                    },
                )

                retried, retry_calls = self._execute_tracked()
                self.assertTrue(retried["ok"])
                self.assertEqual(retried["status"], "finalized")
                self.assertEqual(
                    retried["action"],
                    self.mod.RECOVERY_ACTION_RESTORE_CURRENT,
                )
                self.assertTrue(retried["finalized"])
                self.assertTrue(retried["restored_current"])
                self.assertTrue(retried["mutated"])
                self.assertFalse(retried["mutation_uncertain"])
                self.assertEqual(
                    retry_calls["publish_current"],
                    [(self.current, case["before_target"])],
                )
                self.assertEqual(
                    retry_calls["state_sync"], [self.state_path]
                )
                self.assertEqual(
                    retry_calls["unlink"], [self.journal_path]
                )
                self.assertEqual(
                    retry_calls["dir_sync"],
                    [self.data_root, self.data_root, self.data_root],
                )
                self.assertFalse(os.path.lexists(self.journal_path))
                self.assertEqual(
                    os.readlink(self.current), case["before_target"]
                )
                self.assertEqual(self.state_path.read_bytes(), state_bytes)
                self.assertEqual(
                    self._file_signature(self.state_path), state_signature
                )

    def test_execute_recovery_publication_failure_after_mutation_preserves_and_retries(self):
        for operation in ("upgrade", "rollback"):
            with self.subTest(operation=operation):
                case = self._prepare_recovery_case(
                    operation, "restore_current"
                )
                state_bytes = case["before_state"]
                state_signature = self._file_signature(self.state_path)
                journal_bytes = self.journal_path.read_bytes()
                journal_sha = hashlib.sha256(journal_bytes).hexdigest()

                def fail_after_publish(path, target):
                    raise OSError(
                        "simulated restore publication failure after replace"
                    )

                result, calls = self._execute_tracked(
                    after_publish_current=fail_after_publish
                )

                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "error")
                self.assertEqual(
                    result["action"],
                    self.mod.RECOVERY_ACTION_RESTORE_CURRENT,
                )
                self.assertFalse(result["blocked"])
                self.assertFalse(result["finalized"])
                self.assertTrue(result["restored_current"])
                self.assertTrue(result["mutated"])
                self.assertFalse(result["mutation_uncertain"])
                self.assertEqual(
                    result["failure_stage"],
                    "current_restoration_publication",
                )
                self.assertEqual(
                    result["original_error"],
                    "simulated restore publication failure after replace",
                )
                self.assertIn(
                    "simulated restore publication failure after replace",
                    result["error"],
                )
                publication = result["current_publication"]
                self.assertTrue(publication["attempted"])
                self.assertFalse(publication["operation_confirmed"])
                self.assertTrue(publication["published"])
                self.assertTrue(
                    publication["observed"]["matches_expected_target"]
                )
                self.assertTrue(
                    publication["observed"]["changed_from_before"]
                )
                self.assertFalse(publication["directory_sync_confirmed"])
                self.assertFalse(publication["durability_confirmed"])
                self.assertEqual(
                    result["observed"]["current"]["target"],
                    case["before_target"],
                )
                self.assertEqual(
                    os.readlink(self.current), case["before_target"]
                )
                journal = result["journal"]
                self.assertTrue(journal["present"])
                self.assertFalse(journal["removal_attempted"])
                self.assertFalse(journal["removed"])
                self.assertFalse(journal["removal_confirmed"])
                self.assertFalse(journal["removal_durability_confirmed"])
                self.assertEqual(journal["observed_change"], "unchanged")
                self.assertTrue(journal["content_matches_captured"])
                self.assertEqual(journal["captured_sha256"], journal_sha)
                self.assertEqual(journal["observed_sha256"], journal_sha)
                self.assertEqual(
                    self.journal_path.read_bytes(), journal_bytes
                )
                self.assertEqual(self.state_path.read_bytes(), state_bytes)
                self.assertEqual(
                    self._file_signature(self.state_path), state_signature
                )
                self.assertEqual(
                    calls["publish_current"],
                    [(self.current, case["before_target"])],
                )
                self.assertEqual(calls["unlink"], [])
                self.assertEqual(calls["state_sync"], [])
                self.assertEqual(calls["dir_sync"], [])

                classified = self._classify()
                self.assertEqual(
                    classified["application_state"], "not_applied"
                )
                self.assertEqual(
                    classified["action"],
                    self.mod.RECOVERY_ACTION_FINALIZE,
                )
                retried, retry_calls = self._execute_tracked()
                self.assertTrue(retried["ok"])
                self.assertEqual(retried["status"], "finalized")
                self.assertEqual(
                    retried["action"],
                    self.mod.RECOVERY_ACTION_FINALIZE,
                )
                self.assertTrue(retried["finalized"])
                self.assertFalse(retried["restored_current"])
                self.assertTrue(retried["mutated"])
                self.assertFalse(retried["mutation_uncertain"])
                self.assertEqual(retry_calls["publish_current"], [])
                self.assertEqual(
                    retry_calls["state_sync"], [self.state_path]
                )
                self.assertEqual(
                    retry_calls["unlink"], [self.journal_path]
                )
                self.assertEqual(
                    retry_calls["dir_sync"],
                    [self.data_root, self.data_root],
                )
                self.assertFalse(os.path.lexists(self.journal_path))
                self.assertEqual(
                    os.readlink(self.current), case["before_target"]
                )
                self.assertEqual(self.state_path.read_bytes(), state_bytes)
                self.assertEqual(
                    self._file_signature(self.state_path), state_signature
                )

    def test_execute_recovery_current_directory_sync_failure_preserves_and_retries(self):
        for operation in ("upgrade", "rollback"):
            with self.subTest(operation=operation):
                case = self._prepare_recovery_case(
                    operation, "restore_current"
                )
                state_bytes = case["before_state"]
                state_signature = self._file_signature(self.state_path)
                journal_bytes = self.journal_path.read_bytes()
                journal_sha = hashlib.sha256(journal_bytes).hexdigest()
                sync_calls = {"count": 0}

                def fail_current_directory_sync(directory):
                    sync_calls["count"] += 1
                    if sync_calls["count"] == 1:
                        raise OSError(
                            "simulated current restoration directory sync "
                            "failure"
                        )

                result, calls = self._execute_tracked(
                    before_dir_sync=fail_current_directory_sync
                )

                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "error")
                self.assertEqual(
                    result["action"],
                    self.mod.RECOVERY_ACTION_RESTORE_CURRENT,
                )
                self.assertFalse(result["blocked"])
                self.assertFalse(result["finalized"])
                self.assertTrue(result["restored_current"])
                self.assertTrue(result["mutated"])
                self.assertFalse(result["mutation_uncertain"])
                self.assertEqual(
                    result["failure_stage"],
                    "current_restoration_directory_sync",
                )
                self.assertEqual(
                    result["original_error"],
                    "simulated current restoration directory sync failure",
                )
                self.assertIn("Restored current pointer", result["error"])
                self.assertIn(
                    "failed to synchronize directory", result["error"]
                )
                self.assertIn(
                    "simulated current restoration directory sync failure",
                    result["error"],
                )
                publication = result["current_publication"]
                self.assertTrue(publication["attempted"])
                self.assertTrue(publication["operation_confirmed"])
                self.assertTrue(publication["published"])
                self.assertFalse(publication["directory_sync_confirmed"])
                self.assertFalse(publication["durability_confirmed"])
                self.assertTrue(
                    publication["observed"]["matches_expected_target"]
                )
                self.assertTrue(
                    publication["observed"]["changed_from_before"]
                )
                self.assertEqual(
                    os.readlink(self.current), case["before_target"]
                )
                journal = result["journal"]
                self.assertTrue(journal["present"])
                self.assertFalse(journal["removal_attempted"])
                self.assertFalse(journal["removed"])
                self.assertFalse(journal["removal_confirmed"])
                self.assertFalse(journal["removal_durability_confirmed"])
                self.assertEqual(journal["observed_change"], "unchanged")
                self.assertTrue(journal["content_matches_captured"])
                self.assertEqual(journal["captured_sha256"], journal_sha)
                self.assertEqual(journal["observed_sha256"], journal_sha)
                self.assertEqual(
                    self.journal_path.read_bytes(), journal_bytes
                )
                self.assertEqual(self.state_path.read_bytes(), state_bytes)
                self.assertEqual(
                    self._file_signature(self.state_path), state_signature
                )
                self.assertEqual(
                    calls["publish_current"],
                    [(self.current, case["before_target"])],
                )
                self.assertEqual(calls["dir_sync"], [self.data_root])
                self.assertEqual(calls["state_sync"], [])
                self.assertEqual(calls["unlink"], [])
                self.assertEqual(
                    result["state_synchronization"],
                    {
                        "read_only": True,
                        "state_file_confirmed": False,
                        "containing_directory_confirmed": False,
                    },
                )

                retried, retry_calls = self._execute_tracked()
                self.assertTrue(retried["ok"])
                self.assertEqual(retried["status"], "finalized")
                self.assertEqual(
                    retried["action"],
                    self.mod.RECOVERY_ACTION_FINALIZE,
                )
                self.assertTrue(retried["finalized"])
                self.assertFalse(retried["restored_current"])
                self.assertTrue(retried["mutated"])
                self.assertFalse(retried["mutation_uncertain"])
                self.assertEqual(retry_calls["publish_current"], [])
                self.assertEqual(
                    retry_calls["state_sync"], [self.state_path]
                )
                self.assertEqual(
                    retry_calls["unlink"], [self.journal_path]
                )
                self.assertEqual(
                    retry_calls["dir_sync"],
                    [self.data_root, self.data_root],
                )
                self.assertFalse(os.path.lexists(self.journal_path))
                self.assertEqual(
                    os.readlink(self.current), case["before_target"]
                )
                self.assertEqual(self.state_path.read_bytes(), state_bytes)
                self.assertEqual(
                    self._file_signature(self.state_path), state_signature
                )

    def test_execute_recovery_state_file_sync_failure_preserves_and_retries(self):
        for operation in ("upgrade", "rollback"):
            for case_name in ("restore_current", "finalize"):
                with self.subTest(operation=operation, case=case_name):
                    case = self._prepare_recovery_case(operation, case_name)
                    state_bytes = case["before_state"]
                    state_signature = self._file_signature(self.state_path)
                    journal_bytes = self.journal_path.read_bytes()
                    journal_sha = hashlib.sha256(journal_bytes).hexdigest()
                    publishing = case_name == "restore_current"

                    def fail_state_file_sync(path):
                        raise OSError(
                            "simulated read-only state file synchronization "
                            "failure"
                        )

                    result, calls = self._execute_tracked(
                        before_state_sync=fail_state_file_sync
                    )

                    self.assertFalse(result["ok"])
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(result["action"], case["action"])
                    self.assertFalse(result["blocked"])
                    self.assertFalse(result["finalized"])
                    self.assertEqual(
                        result["restored_current"], publishing
                    )
                    self.assertEqual(result["mutated"], publishing)
                    self.assertFalse(result["mutation_uncertain"])
                    self.assertEqual(
                        result["failure_stage"], "state_file_sync"
                    )
                    self.assertEqual(
                        result["original_error"],
                        "simulated read-only state file synchronization "
                        "failure",
                    )
                    self.assertIn(
                        "Failed to synchronize state file", result["error"]
                    )
                    self.assertIn(
                        "simulated read-only state file synchronization "
                        "failure",
                        result["error"],
                    )
                    publication = result["current_publication"]
                    self.assertEqual(
                        publication["attempted"], publishing
                    )
                    self.assertEqual(
                        publication["operation_confirmed"], publishing
                    )
                    self.assertEqual(
                        publication["directory_sync_confirmed"], publishing
                    )
                    self.assertEqual(
                        publication["durability_confirmed"], publishing
                    )
                    self.assertEqual(publication["published"], publishing)
                    self.assertTrue(
                        publication["observed"][
                            "matches_expected_target"
                        ]
                    )
                    self.assertEqual(
                        os.readlink(self.current), case["before_target"]
                    )
                    journal = result["journal"]
                    self.assertTrue(journal["present"])
                    self.assertFalse(journal["removal_attempted"])
                    self.assertFalse(journal["removed"])
                    self.assertFalse(journal["removal_confirmed"])
                    self.assertFalse(
                        journal["removal_durability_confirmed"]
                    )
                    self.assertEqual(
                        journal["observed_change"], "unchanged"
                    )
                    self.assertTrue(journal["content_matches_captured"])
                    self.assertEqual(journal["captured_sha256"], journal_sha)
                    self.assertEqual(journal["observed_sha256"], journal_sha)
                    self.assertEqual(
                        self.journal_path.read_bytes(), journal_bytes
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), state_bytes
                    )
                    self.assertEqual(
                        self._file_signature(self.state_path),
                        state_signature,
                    )
                    self.assertEqual(
                        calls["publish_current"],
                        [(self.current, case["before_target"])]
                        if publishing
                        else [],
                    )
                    self.assertEqual(
                        calls["state_sync"], [self.state_path]
                    )
                    self.assertEqual(
                        calls["dir_sync"],
                        [self.data_root] if publishing else [],
                    )
                    self.assertEqual(calls["unlink"], [])
                    self.assertEqual(
                        result["state_synchronization"],
                        {
                            "read_only": True,
                            "state_file_confirmed": False,
                            "containing_directory_confirmed": False,
                        },
                    )

                    retried, retry_calls = self._execute_tracked()
                    self.assertTrue(retried["ok"])
                    self.assertEqual(retried["status"], "finalized")
                    self.assertEqual(
                        retried["action"],
                        self.mod.RECOVERY_ACTION_FINALIZE,
                    )
                    self.assertTrue(retried["finalized"])
                    self.assertEqual(retry_calls["publish_current"], [])
                    self.assertEqual(
                        retry_calls["state_sync"], [self.state_path]
                    )
                    self.assertEqual(
                        retry_calls["unlink"], [self.journal_path]
                    )
                    self.assertEqual(
                        retry_calls["dir_sync"],
                        [self.data_root, self.data_root],
                    )
                    self.assertFalse(os.path.lexists(self.journal_path))
                    self.assertEqual(
                        os.readlink(self.current), case["before_target"]
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), state_bytes
                    )
                    self.assertEqual(
                        self._file_signature(self.state_path),
                        state_signature,
                    )

    def test_execute_recovery_state_directory_sync_failure_preserves_and_retries(self):
        for operation in ("upgrade", "rollback"):
            for case_name in ("restore_current", "finalize"):
                with self.subTest(operation=operation, case=case_name):
                    case = self._prepare_recovery_case(operation, case_name)
                    state_bytes = case["before_state"]
                    state_signature = self._file_signature(self.state_path)
                    journal_bytes = self.journal_path.read_bytes()
                    journal_sha = hashlib.sha256(journal_bytes).hexdigest()
                    publishing = case_name == "restore_current"
                    fail_at = 2 if publishing else 1
                    sync_calls = {"count": 0}

                    def fail_state_directory_sync(directory):
                        sync_calls["count"] += 1
                        if sync_calls["count"] == fail_at:
                            raise OSError(
                                "simulated state directory synchronization "
                                "failure"
                            )

                    result, calls = self._execute_tracked(
                        before_dir_sync=fail_state_directory_sync
                    )

                    self.assertFalse(result["ok"])
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(result["action"], case["action"])
                    self.assertFalse(result["blocked"])
                    self.assertFalse(result["finalized"])
                    self.assertEqual(
                        result["restored_current"], publishing
                    )
                    self.assertEqual(result["mutated"], publishing)
                    self.assertFalse(result["mutation_uncertain"])
                    self.assertEqual(
                        result["failure_stage"], "state_directory_sync"
                    )
                    self.assertEqual(
                        result["original_error"],
                        "simulated state directory synchronization failure",
                    )
                    self.assertIn(
                        "Failed to synchronize state directory",
                        result["error"],
                    )
                    self.assertIn(
                        "simulated state directory synchronization failure",
                        result["error"],
                    )
                    publication = result["current_publication"]
                    self.assertEqual(
                        publication["attempted"], publishing
                    )
                    self.assertEqual(
                        publication["operation_confirmed"], publishing
                    )
                    self.assertEqual(
                        publication["directory_sync_confirmed"], publishing
                    )
                    self.assertEqual(
                        publication["durability_confirmed"], publishing
                    )
                    self.assertEqual(publication["published"], publishing)
                    self.assertEqual(
                        os.readlink(self.current), case["before_target"]
                    )
                    journal = result["journal"]
                    self.assertTrue(journal["present"])
                    self.assertFalse(journal["removal_attempted"])
                    self.assertFalse(journal["removed"])
                    self.assertFalse(journal["removal_confirmed"])
                    self.assertFalse(
                        journal["removal_durability_confirmed"]
                    )
                    self.assertEqual(
                        journal["observed_change"], "unchanged"
                    )
                    self.assertTrue(journal["content_matches_captured"])
                    self.assertEqual(journal["captured_sha256"], journal_sha)
                    self.assertEqual(journal["observed_sha256"], journal_sha)
                    self.assertEqual(
                        self.journal_path.read_bytes(), journal_bytes
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), state_bytes
                    )
                    self.assertEqual(
                        self._file_signature(self.state_path),
                        state_signature,
                    )
                    self.assertEqual(
                        calls["publish_current"],
                        [(self.current, case["before_target"])]
                        if publishing
                        else [],
                    )
                    self.assertEqual(
                        calls["state_sync"], [self.state_path]
                    )
                    self.assertEqual(
                        calls["dir_sync"],
                        [self.data_root] * fail_at,
                    )
                    self.assertEqual(calls["unlink"], [])
                    self.assertEqual(
                        result["state_synchronization"],
                        {
                            "read_only": True,
                            "state_file_confirmed": True,
                            "containing_directory_confirmed": False,
                        },
                    )

                    retried, retry_calls = self._execute_tracked()
                    self.assertTrue(retried["ok"])
                    self.assertEqual(retried["status"], "finalized")
                    self.assertEqual(
                        retried["action"],
                        self.mod.RECOVERY_ACTION_FINALIZE,
                    )
                    self.assertTrue(retried["finalized"])
                    self.assertEqual(retry_calls["publish_current"], [])
                    self.assertEqual(
                        retry_calls["state_sync"], [self.state_path]
                    )
                    self.assertEqual(
                        retry_calls["unlink"], [self.journal_path]
                    )
                    self.assertEqual(
                        retry_calls["dir_sync"],
                        [self.data_root, self.data_root],
                    )
                    self.assertFalse(os.path.lexists(self.journal_path))
                    self.assertEqual(
                        os.readlink(self.current), case["before_target"]
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), state_bytes
                    )
                    self.assertEqual(
                        self._file_signature(self.state_path),
                        state_signature,
                    )

    def test_execute_recovery_changed_observations_before_journal_removal_preserve(self):
        for operation in ("upgrade", "rollback"):
            for artifact in ("current", "state", "journal"):
                with self.subTest(operation=operation, artifact=artifact):
                    case = self._prepare_recovery_case(
                        operation, "restore_current"
                    )
                    state_bytes = case["before_state"]
                    state_signature = self._file_signature(self.state_path)
                    journal_bytes = self.journal_path.read_bytes()
                    if artifact == "current":
                        replacement = f"releases/{'c' * 40}"
                    elif artifact == "state":
                        replacement = self._state_bytes_for(
                            "d" * 40, self.sha1
                        )
                    else:
                        replacement = b'{"replaced": "journal"}\n'
                    changed = {"done": False}

                    def change_artifact_after_sync(directory):
                        if changed["done"]:
                            return
                        changed["done"] = True
                        if artifact == "current":
                            os.unlink(self.current)
                            os.symlink(replacement, self.current)
                        elif artifact == "state":
                            self.state_path.write_bytes(replacement)
                        else:
                            self.journal_path.write_bytes(replacement)

                    result, calls = self._execute_tracked(
                        after_dir_sync=change_artifact_after_sync
                    )

                    self.assertTrue(changed["done"])
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(
                        result["action"],
                        self.mod.RECOVERY_ACTION_RESTORE_CURRENT,
                    )
                    self.assertTrue(result["blocked"])
                    self.assertEqual(
                        result["failure_stage"], "pre_removal_verification"
                    )
                    self.assertIn(
                        "Final verification failed before journal removal",
                        result["error"],
                    )
                    self.assertIsNotNone(result["original_error"])
                    self.assertFalse(result["finalized"])
                    self.assertTrue(result["mutated"])
                    self.assertFalse(result["mutation_uncertain"])
                    self.assertEqual(
                        result["restored_current"], artifact != "current"
                    )
                    self.assertEqual(
                        result["before"]["application_state"],
                        "partially_applied",
                    )
                    publication = result["current_publication"]
                    self.assertTrue(publication["attempted"])
                    self.assertTrue(publication["operation_confirmed"])
                    self.assertTrue(publication["directory_sync_confirmed"])
                    self.assertEqual(
                        publication["published"], artifact != "current"
                    )
                    if artifact == "current":
                        self.assertEqual(
                            result["observed"]["current"]["target"],
                            replacement,
                        )
                    else:
                        self.assertEqual(
                            result["observed"]["current"]["target"],
                            case["before_target"],
                        )
                    journal = result["journal"]
                    self.assertTrue(journal["present"])
                    self.assertFalse(journal["removal_attempted"])
                    self.assertFalse(journal["removed"])
                    self.assertFalse(journal["removal_confirmed"])
                    self.assertFalse(
                        journal["removal_durability_confirmed"]
                    )
                    self.assertFalse(journal["ownership_verified"])
                    self.assertEqual(
                        journal["captured_sha256"],
                        hashlib.sha256(journal_bytes).hexdigest(),
                    )
                    if artifact == "journal":
                        self.assertEqual(
                            journal["observed_change"], "changed"
                        )
                        self.assertTrue(
                            journal["observed_changed_from_before"]
                        )
                        self.assertFalse(
                            journal["content_matches_captured"]
                        )
                        self.assertEqual(
                            journal["observed_sha256"],
                            hashlib.sha256(replacement).hexdigest(),
                        )
                        self.assertEqual(
                            result["observed"]["journal"]["classification"],
                            "invalid",
                        )
                        self.assertEqual(
                            self.journal_path.read_bytes(), replacement
                        )
                        self.assertIn(
                            "no longer valid", result["original_error"]
                        )
                    else:
                        self.assertEqual(
                            journal["observed_change"], "unchanged"
                        )
                        self.assertFalse(
                            journal["observed_changed_from_before"]
                        )
                        self.assertTrue(
                            journal["content_matches_captured"]
                        )
                        self.assertEqual(
                            journal["observed_sha256"],
                            hashlib.sha256(journal_bytes).hexdigest(),
                        )
                        self.assertEqual(
                            self.journal_path.read_bytes(), journal_bytes
                        )
                    if artifact == "current":
                        self.assertEqual(
                            os.readlink(self.current), replacement
                        )
                        self.assertEqual(
                            self.state_path.read_bytes(), state_bytes
                        )
                        self.assertEqual(
                            self._file_signature(self.state_path),
                            state_signature,
                        )
                        self.assertIn(
                            "Current pointer", result["original_error"]
                        )
                    elif artifact == "state":
                        self.assertEqual(
                            self.state_path.read_bytes(), replacement
                        )
                        self.assertEqual(
                            os.readlink(self.current),
                            case["before_target"],
                        )
                        self.assertIn(
                            "State file", result["original_error"]
                        )
                    else:
                        self.assertEqual(
                            os.readlink(self.current),
                            case["before_target"],
                        )
                        self.assertEqual(
                            self.state_path.read_bytes(), state_bytes
                        )
                        self.assertEqual(
                            self._file_signature(self.state_path),
                            state_signature,
                        )
                    self.assertTrue(
                        result["state_synchronization"][
                            "state_file_confirmed"
                        ]
                    )
                    self.assertTrue(
                        result["state_synchronization"][
                            "containing_directory_confirmed"
                        ]
                    )
                    self.assertEqual(
                        calls["publish_current"],
                        [(self.current, case["before_target"])],
                    )
                    self.assertEqual(
                        calls["state_sync"], [self.state_path]
                    )
                    self.assertEqual(calls["unlink"], [])
                    self.assertEqual(
                        calls["dir_sync"],
                        [self.data_root, self.data_root],
                    )

    def test_execute_recovery_journal_unlink_failure_before_removal_preserves_and_retries(self):
        for operation in ("upgrade", "rollback"):
            for case_name in ("restore_current", "finalize"):
                with self.subTest(operation=operation, case=case_name):
                    case = self._prepare_recovery_case(operation, case_name)
                    state_bytes = case["before_state"]
                    state_signature = self._file_signature(self.state_path)
                    journal_bytes = self.journal_path.read_bytes()
                    journal_sha = hashlib.sha256(journal_bytes).hexdigest()
                    publishing = case_name == "restore_current"

                    def fail_before_unlink(path):
                        if path == self.journal_path:
                            raise PermissionError(
                                "simulated journal unlink failure before "
                                "removal"
                            )

                    result, calls = self._execute_tracked(
                        before_unlink=fail_before_unlink
                    )

                    self.assertFalse(result["ok"])
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(result["action"], case["action"])
                    self.assertFalse(result["blocked"])
                    self.assertFalse(result["finalized"])
                    self.assertEqual(
                        result["restored_current"], publishing
                    )
                    self.assertEqual(result["mutated"], publishing)
                    self.assertFalse(result["mutation_uncertain"])
                    self.assertEqual(
                        result["failure_stage"], "journal_removal"
                    )
                    self.assertEqual(
                        result["original_error"],
                        "simulated journal unlink failure before removal",
                    )
                    self.assertIn(
                        "Failed to remove transaction journal",
                        result["error"],
                    )
                    self.assertIn(
                        "simulated journal unlink failure before removal",
                        result["error"],
                    )
                    journal = result["journal"]
                    self.assertTrue(journal["present"])
                    self.assertTrue(journal["ownership_verified"])
                    self.assertTrue(journal["removal_attempted"])
                    self.assertFalse(journal["removal_operation_confirmed"])
                    self.assertFalse(journal["removal_confirmed"])
                    self.assertFalse(journal["removed"])
                    self.assertFalse(
                        journal["removal_durability_confirmed"]
                    )
                    self.assertEqual(journal["observed_change"], "unchanged")
                    self.assertFalse(
                        journal["observed_changed_from_before"]
                    )
                    self.assertTrue(journal["content_matches_captured"])
                    self.assertEqual(journal["captured_sha256"], journal_sha)
                    self.assertEqual(journal["observed_sha256"], journal_sha)
                    self.assertEqual(
                        self.journal_path.read_bytes(), journal_bytes
                    )
                    self.assertEqual(
                        os.readlink(self.current), case["before_target"]
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), state_bytes
                    )
                    self.assertEqual(
                        self._file_signature(self.state_path),
                        state_signature,
                    )
                    self.assertEqual(
                        calls["publish_current"],
                        [(self.current, case["before_target"])]
                        if publishing
                        else [],
                    )
                    self.assertEqual(
                        calls["state_sync"], [self.state_path]
                    )
                    self.assertEqual(
                        calls["unlink"], [self.journal_path]
                    )
                    self.assertEqual(
                        calls["dir_sync"],
                        [self.data_root] * (2 if publishing else 1),
                    )
                    self.assertTrue(
                        result["state_synchronization"][
                            "state_file_confirmed"
                        ]
                    )
                    self.assertTrue(
                        result["state_synchronization"][
                            "containing_directory_confirmed"
                        ]
                    )

                    retried, retry_calls = self._execute_tracked()
                    self.assertTrue(retried["ok"])
                    self.assertEqual(retried["status"], "finalized")
                    self.assertEqual(
                        retried["action"],
                        self.mod.RECOVERY_ACTION_FINALIZE,
                    )
                    self.assertTrue(retried["finalized"])
                    self.assertEqual(retry_calls["publish_current"], [])
                    self.assertEqual(
                        retry_calls["state_sync"], [self.state_path]
                    )
                    self.assertEqual(
                        retry_calls["unlink"], [self.journal_path]
                    )
                    self.assertEqual(
                        retry_calls["dir_sync"],
                        [self.data_root, self.data_root],
                    )
                    self.assertFalse(os.path.lexists(self.journal_path))
                    self.assertEqual(
                        os.readlink(self.current), case["before_target"]
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), state_bytes
                    )
                    self.assertEqual(
                        self._file_signature(self.state_path),
                        state_signature,
                    )

    def test_execute_recovery_journal_unlink_failure_after_removal_preserves_and_stops(self):
        for operation in ("upgrade", "rollback"):
            for case_name in ("restore_current", "finalize"):
                with self.subTest(operation=operation, case=case_name):
                    case = self._prepare_recovery_case(operation, case_name)
                    state_bytes = case["before_state"]
                    state_signature = self._file_signature(self.state_path)
                    publishing = case_name == "restore_current"

                    def fail_after_unlink(path):
                        if path == self.journal_path:
                            raise PermissionError(
                                "simulated journal unlink failure after "
                                "removal"
                            )

                    result, calls = self._execute_tracked(
                        after_unlink=fail_after_unlink
                    )

                    self.assertFalse(result["ok"])
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(result["action"], case["action"])
                    self.assertFalse(result["blocked"])
                    self.assertFalse(result["finalized"])
                    self.assertEqual(
                        result["restored_current"], publishing
                    )
                    self.assertTrue(result["mutated"])
                    self.assertFalse(result["mutation_uncertain"])
                    self.assertEqual(
                        result["failure_stage"], "journal_removal"
                    )
                    self.assertEqual(
                        result["original_error"],
                        "simulated journal unlink failure after removal",
                    )
                    self.assertIn(
                        "Failed to remove transaction journal",
                        result["error"],
                    )
                    self.assertIn(
                        "simulated journal unlink failure after removal",
                        result["error"],
                    )
                    journal = result["journal"]
                    self.assertFalse(journal["present"])
                    self.assertTrue(journal["ownership_verified"])
                    self.assertTrue(journal["removal_attempted"])
                    self.assertFalse(journal["removal_operation_confirmed"])
                    self.assertTrue(journal["removal_confirmed"])
                    self.assertTrue(journal["removed"])
                    self.assertFalse(
                        journal["removal_durability_confirmed"]
                    )
                    self.assertEqual(
                        journal["observed_classification"], "absent"
                    )
                    self.assertEqual(journal["observed_change"], "removed")
                    self.assertTrue(
                        journal["observed_changed_from_before"]
                    )
                    self.assertIsNone(journal["content_matches_captured"])
                    self.assertEqual(
                        os.readlink(self.current), case["before_target"]
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), state_bytes
                    )
                    self.assertEqual(
                        self._file_signature(self.state_path),
                        state_signature,
                    )
                    self.assertEqual(
                        calls["publish_current"],
                        [(self.current, case["before_target"])]
                        if publishing
                        else [],
                    )
                    self.assertEqual(
                        calls["state_sync"], [self.state_path]
                    )
                    self.assertEqual(
                        calls["unlink"], [self.journal_path]
                    )
                    self.assertEqual(
                        calls["dir_sync"],
                        [self.data_root] * (2 if publishing else 1),
                    )
                    self.assertTrue(
                        result["state_synchronization"][
                            "state_file_confirmed"
                        ]
                    )
                    self.assertTrue(
                        result["state_synchronization"][
                            "containing_directory_confirmed"
                        ]
                    )
                    self.assertFalse(os.path.lexists(self.journal_path))

                    self._assert_no_action_retry(
                        state_bytes,
                        state_signature,
                        case["before_target"],
                    )
                    self.assertFalse(os.path.lexists(self.journal_path))

    def test_execute_recovery_journal_removal_directory_sync_failure_preserves_and_stops(self):
        for operation in ("upgrade", "rollback"):
            for case_name in ("restore_current", "finalize"):
                with self.subTest(operation=operation, case=case_name):
                    case = self._prepare_recovery_case(operation, case_name)
                    state_bytes = case["before_state"]
                    state_signature = self._file_signature(self.state_path)
                    publishing = case_name == "restore_current"

                    def fail_final_directory_sync(directory):
                        if not os.path.lexists(self.journal_path):
                            raise OSError(
                                "simulated journal removal directory sync "
                                "failure"
                            )

                    result, calls = self._execute_tracked(
                        before_dir_sync=fail_final_directory_sync
                    )

                    self.assertFalse(result["ok"])
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(result["action"], case["action"])
                    self.assertFalse(result["blocked"])
                    self.assertFalse(result["finalized"])
                    self.assertEqual(
                        result["restored_current"], publishing
                    )
                    self.assertTrue(result["mutated"])
                    self.assertFalse(result["mutation_uncertain"])
                    self.assertEqual(
                        result["failure_stage"],
                        "journal_removal_directory_sync",
                    )
                    self.assertEqual(
                        result["original_error"],
                        "simulated journal removal directory sync failure",
                    )
                    self.assertIn(
                        "was removed, but its removal durability",
                        result["error"],
                    )
                    self.assertIn(
                        "could not be confirmed", result["error"]
                    )
                    self.assertIn(
                        "simulated journal removal directory sync failure",
                        result["error"],
                    )
                    journal = result["journal"]
                    self.assertFalse(journal["present"])
                    self.assertTrue(journal["ownership_verified"])
                    self.assertTrue(journal["removal_attempted"])
                    self.assertTrue(journal["removal_operation_confirmed"])
                    self.assertTrue(journal["removal_confirmed"])
                    self.assertTrue(journal["removed"])
                    self.assertFalse(
                        journal["removal_durability_confirmed"]
                    )
                    self.assertEqual(
                        journal["observed_classification"], "absent"
                    )
                    self.assertEqual(journal["observed_change"], "removed")
                    self.assertTrue(
                        journal["observed_changed_from_before"]
                    )
                    self.assertIsNone(journal["content_matches_captured"])
                    self.assertFalse(journal["present"])
                    self.assertEqual(
                        os.readlink(self.current), case["before_target"]
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), state_bytes
                    )
                    self.assertEqual(
                        self._file_signature(self.state_path),
                        state_signature,
                    )
                    self.assertEqual(
                        calls["publish_current"],
                        [(self.current, case["before_target"])]
                        if publishing
                        else [],
                    )
                    self.assertEqual(
                        calls["state_sync"], [self.state_path]
                    )
                    self.assertEqual(
                        calls["unlink"], [self.journal_path]
                    )
                    self.assertEqual(
                        calls["dir_sync"],
                        [self.data_root] * (3 if publishing else 2),
                    )
                    self.assertTrue(
                        result["state_synchronization"][
                            "state_file_confirmed"
                        ]
                    )
                    self.assertTrue(
                        result["state_synchronization"][
                            "containing_directory_confirmed"
                        ]
                    )

                    self._assert_no_action_retry(
                        state_bytes,
                        state_signature,
                        case["before_target"],
                    )
                    self.assertFalse(os.path.lexists(self.journal_path))

    def test_execute_recovery_interruptions_propagate_and_fresh_retry_converges(self):
        boundaries = (
            "before_current_restoration",
            "after_current_restoration",
            "before_journal_removal",
            "after_journal_removal",
        )
        for operation in ("upgrade", "rollback"):
            for boundary in boundaries:
                for exc_type in (KeyboardInterrupt, SystemExit):
                    with self.subTest(
                        operation=operation,
                        boundary=boundary,
                        exc_type=exc_type.__name__,
                    ):
                        case = self._prepare_recovery_case(
                            operation, "restore_current"
                        )
                        state_bytes = case["before_state"]
                        state_signature = self._file_signature(
                            self.state_path
                        )
                        journal_bytes = self.journal_path.read_bytes()
                        link_targets = {
                            key: os.readlink(path)
                            for key, path in self._managed_paths().items()
                        }
                        message = (
                            f"simulated {exc_type.__name__} at {boundary}"
                        )
                        if boundary == "before_current_restoration":

                            def interrupt_before_publish(path, target):
                                raise exc_type(message)

                            hooks = {
                                "before_publish_current": (
                                    interrupt_before_publish
                                )
                            }
                            expected_current = case["after_target"]
                        elif boundary == "after_current_restoration":

                            def interrupt_after_restore(directory):
                                raise exc_type(message)

                            hooks = {
                                "before_dir_sync": interrupt_after_restore
                            }
                            expected_current = case["before_target"]
                        elif boundary == "before_journal_removal":

                            def interrupt_before_unlink(path):
                                if path == self.journal_path:
                                    raise exc_type(message)

                            hooks = {"before_unlink": interrupt_before_unlink}
                            expected_current = case["before_target"]
                        else:

                            def interrupt_after_unlink_sync(directory):
                                if not os.path.lexists(self.journal_path):
                                    raise exc_type(message)

                            hooks = {
                                "before_dir_sync": interrupt_after_unlink_sync
                            }
                            expected_current = case["before_target"]

                        with self.assertRaises(exc_type):
                            self._execute_tracked(**hooks)

                        self.assertEqual(
                            self.state_path.read_bytes(), state_bytes
                        )
                        self.assertEqual(
                            self._file_signature(self.state_path),
                            state_signature,
                        )
                        self.assertEqual(
                            os.readlink(self.current), expected_current
                        )
                        for key, path in self._managed_paths().items():
                            self.assertEqual(
                                os.readlink(path), link_targets[key]
                            )
                        if boundary == "after_journal_removal":
                            self.assertFalse(
                                os.path.lexists(self.journal_path)
                            )
                        else:
                            self.assertEqual(
                                self.journal_path.read_bytes(), journal_bytes
                            )
                            self.assertEqual(
                                self.mod._inspect_transaction_journal(
                                    self.data_root
                                )["kind"],
                                "valid",
                            )
                        if boundary == "after_current_restoration":
                            classified = self._classify()
                            self.assertEqual(
                                classified["application_state"],
                                "not_applied",
                            )
                            self.assertEqual(
                                classified["action"],
                                self.mod.RECOVERY_ACTION_FINALIZE,
                            )
                        if boundary == "after_journal_removal":
                            retried = self._assert_no_action_retry(
                                state_bytes,
                                state_signature,
                                case["before_target"],
                            )
                            self.assertEqual(
                                retried["journal"]["observed_change"],
                                "absent",
                            )
                        else:
                            retried, retry_calls = self._execute_tracked()
                            self.assertTrue(retried["ok"])
                            self.assertEqual(retried["status"], "finalized")
                            self.assertTrue(retried["finalized"])
                            self.assertFalse(retried["mutation_uncertain"])
                            expected_action = (
                                self.mod.RECOVERY_ACTION_RESTORE_CURRENT
                                if boundary
                                == "before_current_restoration"
                                else self.mod.RECOVERY_ACTION_FINALIZE
                            )
                            self.assertEqual(
                                retried["action"], expected_action
                            )
                            expected_publications = (
                                [(self.current, case["before_target"])]
                                if boundary
                                == "before_current_restoration"
                                else []
                            )
                            self.assertEqual(
                                retry_calls["publish_current"],
                                expected_publications,
                            )
                            self.assertEqual(
                                retry_calls["state_sync"], [self.state_path]
                            )
                            self.assertEqual(
                                retry_calls["unlink"], [self.journal_path]
                            )
                            expected_dir_syncs = (
                                3
                                if boundary
                                == "before_current_restoration"
                                else 2
                            )
                            self.assertEqual(
                                len(retry_calls["dir_sync"]),
                                expected_dir_syncs,
                            )
                            self.assertFalse(
                                os.path.lexists(self.journal_path)
                            )
                            self.assertEqual(
                                os.readlink(self.current),
                                case["before_target"],
                            )
                            self.assertEqual(
                                self.state_path.read_bytes(), state_bytes
                            )
                            self.assertEqual(
                                self._file_signature(self.state_path),
                                state_signature,
                            )

    def test_execute_recovery_repeated_after_finalization_has_no_action(self):
        for operation in ("upgrade", "rollback"):
            for case_name in ("restore_current", "finalize", "applied"):
                with self.subTest(operation=operation, case=case_name):
                    case = self._prepare_recovery_case(operation, case_name)
                    expected_state_bytes = (
                        case["after_state"]
                        if case_name == "applied"
                        else case["before_state"]
                    )
                    expected_current = (
                        case["after_target"]
                        if case_name == "applied"
                        else case["before_target"]
                    )
                    state_signature = self._file_signature(self.state_path)

                    result, calls = self._execute_tracked()

                    self.assertTrue(result["ok"])
                    self.assertEqual(result["status"], "finalized")
                    self.assertEqual(result["action"], case["action"])
                    self.assertTrue(result["finalized"])
                    self.assertEqual(
                        result["restored_current"],
                        case_name == "restore_current",
                    )
                    self.assertTrue(result["mutated"])
                    self.assertFalse(result["mutation_uncertain"])
                    self.assertFalse(os.path.lexists(self.journal_path))
                    self.assertEqual(
                        os.readlink(self.current), expected_current
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), expected_state_bytes
                    )
                    self.assertEqual(
                        self._file_signature(self.state_path),
                        state_signature,
                    )
                    self.assertEqual(
                        calls["publish_current"],
                        [(self.current, case["before_target"])]
                        if case_name == "restore_current"
                        else [],
                    )
                    self.assertEqual(
                        calls["state_sync"], [self.state_path]
                    )
                    self.assertEqual(
                        calls["unlink"], [self.journal_path]
                    )
                    self.assertEqual(
                        calls["dir_sync"],
                        [self.data_root]
                        * (3 if case_name == "restore_current" else 2),
                    )

                    self._assert_no_action_retry(
                        expected_state_bytes,
                        state_signature,
                        expected_current,
                    )

    SUBPROCESS_TIMEOUT = 30

    def _config_artifact_path(self):
        return self.home / ".config" / "superpowers-hybrid" / "config.json"

    def _write_existing_config(self):
        path = self._config_artifact_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        content = (
            b'{\n  "enabled": true,\n  "on_quota": "ask",\n'
            b'  "review_frequency": "per-task"\n}\n'
        )
        path.write_bytes(content)
        return path, content

    def _sentinel_environment(self):
        sentinel_bin = self.root / "subprocess-sentinel-bin"
        sentinel_bin.mkdir(exist_ok=True)
        log = self.root / "subprocess-sentinel.log"
        for name in ("git", "agy", "claude", "codex", "opencode"):
            script = sentinel_bin / name
            if not script.exists():
                script.write_text(
                    "#!/bin/sh\n"
                    f"printf '%s\\n' \"{name} $*\" >> {shlex.quote(str(log))}\n"
                    "exit 99\n",
                    encoding="utf-8",
                )
                script.chmod(0o755)
        tmp_dir = self.root / "subprocess-tmp"
        tmp_dir.mkdir(exist_ok=True)
        xdg_root = self.root / "isolated-xdg"
        return (
            {
                "HOME": str(self.home),
                "PATH": str(sentinel_bin),
                "TMPDIR": str(tmp_dir),
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONNOUSERSITE": "1",
                "XDG_CONFIG_HOME": str(xdg_root / "config"),
                "XDG_DATA_HOME": str(xdg_root / "data"),
                "XDG_CACHE_HOME": str(xdg_root / "cache"),
                "XDG_STATE_HOME": str(xdg_root / "state"),
                "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
                "CODEX_HOME": str(self.home / ".codex"),
                "GEMINI_HOME": str(self.home / ".gemini"),
                "OPENCODE_CONFIG_DIR": str(xdg_root / "opencode-config"),
            },
            log,
            xdg_root,
        )

    def _run_installer_subprocess(
        self,
        argv,
        *,
        installer_path=None,
        expected_code=None,
    ):
        env, log, xdg_root = self._sentinel_environment()
        cwd = self.root / "subprocess-cwd"
        cwd.mkdir(exist_ok=True)
        installer = (
            INSTALL_PY if installer_path is None else Path(installer_path)
        )
        proc = subprocess.run(
            [sys.executable, str(installer), *argv],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=self.SUBPROCESS_TIMEOUT,
        )
        sentinel_detail = (
            log.read_text(encoding="utf-8") if log.exists() else ""
        )
        self.assertFalse(
            os.path.lexists(log),
            f"unexpected external command invocation: {sentinel_detail}",
        )
        self.assertFalse(
            os.path.lexists(xdg_root),
            "installer subprocess created isolated XDG paths",
        )
        if expected_code is not None:
            self.assertEqual(
                proc.returncode,
                expected_code,
                f"stdout={proc.stdout!r} stderr={proc.stderr!r}",
            )
        return proc

    def _assert_recovery_payload_no_leaks(
        self, payload, *, state_blobs=(), journal_bytes=None
    ):
        self._assert_no_recovery_cli_payloads(payload, journal_bytes)
        rendered = json.dumps(payload, sort_keys=True)
        for blob in state_blobs:
            if not isinstance(blob, bytes):
                continue
            self.assertNotIn(blob.decode("utf-8"), rendered)
            self.assertNotIn(
                base64.b64encode(blob).decode("ascii"), rendered
            )
        if journal_bytes is not None:
            try:
                wire = json.loads(journal_bytes.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError):
                wire = None
            if isinstance(wire, dict):
                for side in ("before", "after"):
                    snapshot = wire.get(side)
                    if isinstance(snapshot, dict):
                        encoded = snapshot.get("state_bytes_b64")
                        if isinstance(encoded, str):
                            self.assertNotIn(encoded, rendered)

    def _expected_home_snapshot_after_recovery(
        self, before_snapshot, *, restored_current_target=None
    ):
        expected = dict(before_snapshot)
        journal_rel = self.journal_path.relative_to(self.home).as_posix()
        self.assertIn(journal_rel, expected)
        expected.pop(journal_rel)
        if restored_current_target is not None:
            current_rel = self.current.relative_to(self.home).as_posix()
            expected[current_rel] = ("symlink", restored_current_target)
        return expected

    def _assert_managed_links_release_and_config_preserved(
        self,
        link_targets,
        release_snapshot,
        config_path,
        config_bytes,
    ):
        self.assertEqual(
            {
                key: os.readlink(path)
                for key, path in self._managed_paths().items()
            },
            link_targets,
        )
        self.assertEqual(
            snapshot_tree(self.data_root / "releases"), release_snapshot
        )
        self.assertEqual(config_path.read_bytes(), config_bytes)

    def test_cli_recover_subprocess_matrix_for_upgrade_and_rollback(self):
        matrix = (
            ("A/A", "before", "before", "finalize", "not_applied", False),
            (
                "B/A",
                "after",
                "before",
                "restore_current",
                "partially_applied",
                False,
            ),
            ("B/B", "after", "after", "finalize", "applied", False),
            ("A/B", "before", "after", "blocked", "conflicting", True),
        )
        for operation in ("upgrade", "rollback"):
            for (
                label,
                current_side,
                state_side,
                expected_action,
                application_state,
                blocked,
            ) in matrix:
                with self.subTest(operation=operation, case=label):
                    (
                        before_commit,
                        before_state,
                        after_commit,
                        after_state,
                    ) = self._publish_journal(operation)
                    before_target = f"releases/{before_commit}"
                    after_target = f"releases/{after_commit}"
                    current_target = (
                        before_target
                        if current_side == "before"
                        else after_target
                    )
                    state_bytes = (
                        before_state if state_side == "before" else after_state
                    )
                    self._set_current(current_target)
                    self._set_state(state_bytes)
                    config_path, config_bytes = self._write_existing_config()
                    state_blobs = (before_state, after_state)
                    journal_bytes = self.journal_path.read_bytes()
                    before_snapshot = snapshot_tree(self.home)
                    release_snapshot = snapshot_tree(
                        self.data_root / "releases"
                    )
                    link_targets = {
                        key: os.readlink(path)
                        for key, path in self._managed_paths().items()
                    }
                    self.assertEqual(
                        link_targets,
                        {
                            spec["key"]: spec["expected_target"]
                            for spec in self._managed_specs()
                        },
                    )

                    dry_proc = self._run_installer_subprocess(
                        ["recover", "--home", str(self.home), "--dry-run"]
                    )
                    self.assertEqual(
                        dry_proc.returncode,
                        1 if blocked else 0,
                        dry_proc.stderr,
                    )
                    self.assertEqual(dry_proc.stderr, "")
                    dry_payload = json.loads(dry_proc.stdout)
                    self.assertEqual(dry_payload["ok"], not blocked)
                    self.assertEqual(
                        dry_payload["ok"], dry_proc.returncode == 0
                    )
                    self.assertEqual(dry_payload["command"], "recover")
                    self.assertTrue(dry_payload["dry_run"])
                    self.assertFalse(dry_payload["executed"])
                    self.assertEqual(dry_payload["action"], expected_action)
                    self.assertEqual(
                        dry_payload["proposed_action"], expected_action
                    )
                    self.assertEqual(dry_payload["blocked"], blocked)
                    self.assertEqual(
                        dry_payload["application_state"],
                        application_state,
                    )
                    self.assertFalse(dry_payload["finalized"])
                    self.assertFalse(dry_payload["restored_current"])
                    self.assertFalse(dry_payload["mutated"])
                    self.assertFalse(dry_payload["mutation_uncertain"])
                    self.assertFalse(dry_payload["operation_confirmed"])
                    self.assertFalse(dry_payload["durability_confirmed"])
                    self.assertEqual(
                        dry_payload["classification"]["action"],
                        expected_action,
                    )
                    self.assertIn(
                        "Read-only classification only",
                        " ".join(dry_payload["diagnostics"]),
                    )
                    if blocked:
                        self.assertTrue(dry_payload["blocking_reasons"])
                    else:
                        self.assertEqual(dry_payload["blocking_reasons"], [])
                    self._assert_recovery_payload_no_leaks(
                        dry_payload,
                        state_blobs=state_blobs,
                        journal_bytes=journal_bytes,
                    )
                    self.assertEqual(
                        snapshot_tree(self.home), before_snapshot
                    )
                    self.assertEqual(
                        os.readlink(self.current), current_target
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), state_bytes
                    )
                    self.assertEqual(
                        self.journal_path.read_bytes(), journal_bytes
                    )
                    self._assert_managed_links_release_and_config_preserved(
                        link_targets,
                        release_snapshot,
                        config_path,
                        config_bytes,
                    )

                    recover_proc = self._run_installer_subprocess(
                        ["recover", "--home", str(self.home)]
                    )
                    if blocked:
                        self.assertEqual(
                            recover_proc.returncode, 1, recover_proc.stderr
                        )
                        self.assertEqual(recover_proc.stderr, "")
                        payload = json.loads(recover_proc.stdout)
                        self.assertFalse(payload["ok"])
                        self.assertEqual(payload["command"], "recover")
                        self.assertFalse(payload["dry_run"])
                        self.assertEqual(payload["status"], "blocked")
                        self.assertEqual(payload["action"], "blocked")
                        self.assertEqual(
                            payload["proposed_action"], "blocked"
                        )
                        self.assertTrue(payload["blocked"])
                        self.assertFalse(payload["finalized"])
                        self.assertFalse(payload["restored_current"])
                        self.assertFalse(payload["mutated"])
                        self.assertFalse(payload["mutation_uncertain"])
                        self.assertTrue(payload["error"])
                        self.assertEqual(
                            payload["classification"]["application_state"],
                            "conflicting",
                        )
                        self._assert_recovery_payload_no_leaks(
                            payload,
                            state_blobs=state_blobs,
                            journal_bytes=journal_bytes,
                        )
                        self.assertEqual(
                            snapshot_tree(self.home), before_snapshot
                        )
                        self.assertEqual(
                            os.readlink(self.current), current_target
                        )
                        self.assertEqual(
                            self.state_path.read_bytes(), state_bytes
                        )
                        self.assertEqual(
                            self.journal_path.read_bytes(), journal_bytes
                        )
                        self._assert_managed_links_release_and_config_preserved(
                            link_targets,
                            release_snapshot,
                            config_path,
                            config_bytes,
                        )
                        continue

                    self.assertEqual(
                        recover_proc.returncode, 0, recover_proc.stderr
                    )
                    self.assertEqual(recover_proc.stderr, "")
                    payload = json.loads(recover_proc.stdout)
                    self.assertTrue(payload["ok"])
                    self.assertEqual(
                        payload["ok"], recover_proc.returncode == 0
                    )
                    self.assertEqual(payload["command"], "recover")
                    self.assertFalse(payload["dry_run"])
                    self.assertEqual(payload["status"], "finalized")
                    self.assertEqual(payload["action"], expected_action)
                    self.assertEqual(
                        payload["proposed_action"], expected_action
                    )
                    self.assertFalse(payload["blocked"])
                    self.assertTrue(payload["finalized"])
                    self.assertEqual(
                        payload["restored_current"],
                        expected_action == "restore_current",
                    )
                    self.assertTrue(payload["mutated"])
                    self.assertFalse(payload["mutation_uncertain"])
                    self.assertIsNone(payload["error"])
                    self.assertEqual(
                        payload["journal"]["observed_classification"],
                        "absent",
                    )
                    self.assertTrue(payload["journal"]["removed"])
                    self.assertTrue(payload["journal"]["removal_confirmed"])
                    self.assertTrue(
                        payload["journal"]["removal_durability_confirmed"]
                    )
                    self.assertEqual(
                        payload["observed"]["journal"]["classification"],
                        "absent",
                    )
                    self._assert_recovery_payload_no_leaks(
                        payload,
                        state_blobs=state_blobs,
                        journal_bytes=journal_bytes,
                    )
                    expected_current = (
                        before_target
                        if expected_action == "restore_current"
                        else current_target
                    )
                    self.assertFalse(os.path.lexists(self.journal_path))
                    self.assertEqual(
                        os.readlink(self.current), expected_current
                    )
                    self.assertEqual(
                        self.state_path.read_bytes(), state_bytes
                    )
                    self._assert_managed_links_release_and_config_preserved(
                        link_targets,
                        release_snapshot,
                        config_path,
                        config_bytes,
                    )
                    after_snapshot = snapshot_tree(self.home)
                    self.assertEqual(
                        after_snapshot,
                        self._expected_home_snapshot_after_recovery(
                            before_snapshot,
                            restored_current_target=(
                                before_target
                                if expected_action == "restore_current"
                                else None
                            ),
                        ),
                    )

                    retry_proc = self._run_installer_subprocess(
                        ["recover", "--home", str(self.home)]
                    )
                    self.assertEqual(
                        retry_proc.returncode, 0, retry_proc.stderr
                    )
                    self.assertEqual(retry_proc.stderr, "")
                    retry_payload = json.loads(retry_proc.stdout)
                    self.assertTrue(retry_payload["ok"])
                    self.assertEqual(retry_payload["status"], "no_action")
                    self.assertEqual(retry_payload["action"], "none")
                    self.assertEqual(
                        retry_payload["proposed_action"], "none"
                    )
                    self.assertFalse(retry_payload["blocked"])
                    self.assertFalse(retry_payload["finalized"])
                    self.assertFalse(retry_payload["restored_current"])
                    self.assertFalse(retry_payload["mutated"])
                    self.assertFalse(retry_payload["mutation_uncertain"])
                    self.assertIsNone(retry_payload["error"])
                    self.assertEqual(
                        retry_payload["journal"]["observed_classification"],
                        "absent",
                    )
                    self.assertFalse(retry_payload["journal"]["present"])
                    self.assertFalse(
                        retry_payload["journal"]["removal_attempted"]
                    )
                    self.assertIn(
                        "does not establish installation health",
                        " ".join(retry_payload["diagnostics"]),
                    )
                    self._assert_recovery_payload_no_leaks(
                        retry_payload, state_blobs=state_blobs
                    )
                    self.assertEqual(
                        snapshot_tree(self.home), after_snapshot
                    )

    def test_cli_recover_subprocess_invalid_and_absent_journal(self):
        self._set_current(self.target_a)
        self._set_state(self.state_a)
        config_path, config_bytes = self._write_existing_config()
        state_blobs = (self.state_a, self.state_b)
        invalid_bytes = b"{invalid journal bytes\n"
        self.journal_path.write_bytes(invalid_bytes)
        before_snapshot = snapshot_tree(self.home)
        release_snapshot = snapshot_tree(self.data_root / "releases")
        link_targets = {
            key: os.readlink(path)
            for key, path in self._managed_paths().items()
        }

        dry_proc = self._run_installer_subprocess(
            ["recover", "--home", str(self.home), "--dry-run"]
        )
        self.assertEqual(dry_proc.returncode, 1, dry_proc.stderr)
        self.assertEqual(dry_proc.stderr, "")
        dry_payload = json.loads(dry_proc.stdout)
        self.assertFalse(dry_payload["ok"])
        self.assertEqual(dry_payload["ok"], dry_proc.returncode == 0)
        self.assertEqual(dry_payload["command"], "recover")
        self.assertTrue(dry_payload["dry_run"])
        self.assertFalse(dry_payload["executed"])
        self.assertEqual(dry_payload["action"], "blocked")
        self.assertEqual(dry_payload["proposed_action"], "blocked")
        self.assertTrue(dry_payload["blocked"])
        self.assertFalse(dry_payload["finalized"])
        self.assertFalse(dry_payload["restored_current"])
        self.assertFalse(dry_payload["mutated"])
        self.assertFalse(dry_payload["operation_confirmed"])
        self.assertFalse(dry_payload["durability_confirmed"])
        self.assertTrue(dry_payload["blocking_reasons"])
        self.assertEqual(
            dry_payload["journal"]["classification"], "invalid"
        )
        self.assertEqual(
            dry_payload["classification"]["journal"]["classification"],
            "invalid",
        )
        self._assert_recovery_payload_no_leaks(
            dry_payload,
            state_blobs=state_blobs,
            journal_bytes=invalid_bytes,
        )
        self.assertEqual(snapshot_tree(self.home), before_snapshot)
        self.assertEqual(self.journal_path.read_bytes(), invalid_bytes)
        self.assertEqual(os.readlink(self.current), self.target_a)
        self.assertEqual(self.state_path.read_bytes(), self.state_a)
        self._assert_managed_links_release_and_config_preserved(
            link_targets, release_snapshot, config_path, config_bytes
        )

        recover_proc = self._run_installer_subprocess(
            ["recover", "--home", str(self.home)]
        )
        self.assertEqual(recover_proc.returncode, 1, recover_proc.stderr)
        self.assertEqual(recover_proc.stderr, "")
        payload = json.loads(recover_proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["command"], "recover")
        self.assertFalse(payload["dry_run"])
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["action"], "blocked")
        self.assertEqual(payload["proposed_action"], "blocked")
        self.assertTrue(payload["blocked"])
        self.assertFalse(payload["finalized"])
        self.assertFalse(payload["restored_current"])
        self.assertFalse(payload["mutated"])
        self.assertFalse(payload["mutation_uncertain"])
        self.assertTrue(payload["error"])
        self.assertEqual(
            payload["classification"]["journal"]["classification"],
            "invalid",
        )
        self.assertEqual(
            payload["journal"]["observed_classification"], "invalid"
        )
        self.assertTrue(payload["journal"]["present"])
        self.assertFalse(payload["journal"]["removal_attempted"])
        self.assertFalse(payload["journal"]["removed"])
        self._assert_recovery_payload_no_leaks(
            payload, state_blobs=state_blobs, journal_bytes=invalid_bytes
        )
        self.assertEqual(snapshot_tree(self.home), before_snapshot)
        self.assertEqual(self.journal_path.read_bytes(), invalid_bytes)
        self.assertEqual(os.readlink(self.current), self.target_a)
        self.assertEqual(self.state_path.read_bytes(), self.state_a)
        self._assert_managed_links_release_and_config_preserved(
            link_targets, release_snapshot, config_path, config_bytes
        )

        self._remove_path(self.journal_path)
        self.assertFalse(os.path.lexists(self.journal_path))
        before_snapshot = snapshot_tree(self.home)

        dry_proc = self._run_installer_subprocess(
            ["recover", "--home", str(self.home), "--dry-run"]
        )
        self.assertEqual(dry_proc.returncode, 0, dry_proc.stderr)
        self.assertEqual(dry_proc.stderr, "")
        dry_payload = json.loads(dry_proc.stdout)
        self.assertTrue(dry_payload["ok"])
        self.assertEqual(dry_payload["ok"], dry_proc.returncode == 0)
        self.assertTrue(dry_payload["dry_run"])
        self.assertFalse(dry_payload["executed"])
        self.assertEqual(dry_payload["action"], "none")
        self.assertEqual(dry_payload["proposed_action"], "none")
        self.assertFalse(dry_payload["blocked"])
        self.assertFalse(dry_payload["finalized"])
        self.assertFalse(dry_payload["restored_current"])
        self.assertFalse(dry_payload["mutated"])
        self.assertEqual(
            dry_payload["journal"]["classification"], "absent"
        )
        self.assertIn(
            "No transaction journal is recorded",
            " ".join(dry_payload["diagnostics"]),
        )
        self.assertIn(
            "does not establish installation health",
            " ".join(dry_payload["diagnostics"]),
        )
        self._assert_recovery_payload_no_leaks(
            dry_payload, state_blobs=state_blobs
        )
        self.assertEqual(snapshot_tree(self.home), before_snapshot)
        self.assertFalse(os.path.lexists(self.journal_path))

        recover_proc = self._run_installer_subprocess(
            ["recover", "--home", str(self.home)]
        )
        self.assertEqual(recover_proc.returncode, 0, recover_proc.stderr)
        self.assertEqual(recover_proc.stderr, "")
        payload = json.loads(recover_proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "no_action")
        self.assertEqual(payload["action"], "none")
        self.assertEqual(payload["proposed_action"], "none")
        self.assertFalse(payload["blocked"])
        self.assertFalse(payload["finalized"])
        self.assertFalse(payload["restored_current"])
        self.assertFalse(payload["mutated"])
        self.assertFalse(payload["mutation_uncertain"])
        self.assertIsNone(payload["error"])
        self.assertEqual(
            payload["journal"]["observed_classification"], "absent"
        )
        self.assertFalse(payload["journal"]["present"])
        self.assertFalse(payload["journal"]["removal_attempted"])
        self.assertFalse(payload["journal"]["removed"])
        self.assertIn(
            "does not establish installation health",
            " ".join(payload["diagnostics"]),
        )
        self._assert_recovery_payload_no_leaks(
            payload, state_blobs=state_blobs
        )
        self.assertEqual(snapshot_tree(self.home), before_snapshot)
        self.assertFalse(os.path.lexists(self.journal_path))
        self.assertEqual(os.readlink(self.current), self.target_a)
        self.assertEqual(self.state_path.read_bytes(), self.state_a)
        self._assert_managed_links_release_and_config_preserved(
            link_targets, release_snapshot, config_path, config_bytes
        )

    def test_cli_status_subprocess_agrees_with_dry_run_without_recovery(self):
        cases = (
            ("absent", None, None),
            ("invalid", "upgrade", "invalid"),
            ("upgrade_partial", "upgrade", "partially_applied"),
            ("upgrade_conflict", "upgrade", "conflicting"),
            ("rollback_applied", "rollback", "applied"),
        )
        for label, operation, case_name in cases:
            with self.subTest(case=label):
                if operation is None:
                    self._remove_path(self.journal_path)
                    self._set_current(self.target_a)
                    self._set_state(self.state_a)
                    case_state_blobs = (self.state_a, self.state_b)
                    expected_transaction_status = "absent"
                else:
                    (
                        before_commit,
                        before_state,
                        after_commit,
                        after_state,
                    ) = self._publish_journal(operation)
                    before_target = f"releases/{before_commit}"
                    after_target = f"releases/{after_commit}"
                    case_state_blobs = (
                        self.state_a,
                        self.state_b,
                        before_state,
                        after_state,
                    )
                    expected_transaction_status = "valid"
                    if case_name == "invalid":
                        self._set_current(before_target)
                        self._set_state(before_state)
                        self.journal_path.write_bytes(
                            b"{invalid status journal bytes\n"
                        )
                        expected_transaction_status = "invalid"
                    elif case_name == "partially_applied":
                        self._set_current(after_target)
                        self._set_state(before_state)
                    elif case_name == "conflicting":
                        self._set_current(before_target)
                        self._set_state(after_state)
                    elif case_name == "applied":
                        self._set_current(after_target)
                        self._set_state(after_state)
                    else:
                        raise AssertionError(f"unsupported case: {case_name}")
                config_path, config_bytes = self._write_existing_config()
                before_snapshot = snapshot_tree(self.home)
                journal_bytes = (
                    self.journal_path.read_bytes()
                    if self.journal_path.is_file()
                    and not self.journal_path.is_symlink()
                    else None
                )

                status_proc = self._run_installer_subprocess(
                    [
                        "status",
                        "--home",
                        str(self.home),
                        "--skip-agy",
                    ]
                )
                self.assertEqual(
                    status_proc.returncode, 0, status_proc.stderr
                )
                self.assertEqual(status_proc.stderr, "")
                status_payload = json.loads(status_proc.stdout)
                self.assertEqual(
                    snapshot_tree(self.home), before_snapshot
                )
                self.assertEqual(
                    config_path.read_bytes(), config_bytes
                )
                self.assertEqual(
                    status_payload["current"]["path"], str(self.current)
                )
                self.assertEqual(
                    status_payload["state"]["path"], str(self.state_path)
                )
                self.assertEqual(
                    status_payload["release"]["status"], "valid"
                )
                self.assertTrue(status_payload["release"]["valid"])
                self.assertEqual(
                    status_payload["config"]["path"], str(config_path)
                )
                self.assertTrue(status_payload["config"]["exists"])
                self.assertEqual(
                    status_payload["transaction"]["path"],
                    str(self.journal_path),
                )
                self.assertEqual(
                    status_payload["transaction"]["status"],
                    expected_transaction_status,
                )
                for key in (
                    "delegate_cli",
                    "delegate_chain",
                    "codex_skill",
                    "claude_skill",
                    "opencode_skill",
                    "opencode_reader_agent",
                ):
                    self.assertEqual(
                        status_payload[key]["status"], "installed"
                    )
                    self.assertTrue(status_payload[key]["owned"])
                self._assert_recovery_payload_no_leaks(
                    status_payload,
                    state_blobs=case_state_blobs,
                    journal_bytes=journal_bytes,
                )

                dry_proc = self._run_installer_subprocess(
                    [
                        "recover",
                        "--home",
                        str(self.home),
                        "--dry-run",
                    ]
                )
                self.assertEqual(dry_proc.stderr, "")
                self.assertEqual(
                    snapshot_tree(self.home), before_snapshot
                )
                dry_payload = json.loads(dry_proc.stdout)
                self.assertEqual(
                    status_payload["recovery"],
                    dry_payload["classification"],
                )
                self.assertEqual(
                    dry_payload["action"],
                    status_payload["recovery"]["action"],
                )
                self.assertEqual(
                    dry_payload["blocked"],
                    status_payload["recovery"]["blocked"],
                )
                self.assertEqual(
                    dry_payload["ok"], dry_proc.returncode == 0
                )
                self.assertEqual(
                    dry_proc.returncode,
                    1 if status_payload["recovery"]["blocked"] else 0,
                )
                self._assert_recovery_payload_no_leaks(
                    dry_payload,
                    state_blobs=case_state_blobs,
                    journal_bytes=journal_bytes,
                )

    def test_cli_recover_subprocess_rejects_incompatible_arguments(self):
        self._publish_journal("upgrade")
        self._set_current(self.target_b)
        self._set_state(self.state_a)
        config_path, config_bytes = self._write_existing_config()
        journal_bytes = self.journal_path.read_bytes()
        before_snapshot = snapshot_tree(self.home)
        release_snapshot = snapshot_tree(self.data_root / "releases")
        link_targets = {
            key: os.readlink(path)
            for key, path in self._managed_paths().items()
        }
        for options in (
            ("--force",),
            ("--force", "--dry-run"),
            ("--commit", self.sha1),
            ("--init-config",),
            ("--skip-agy",),
        ):
            with self.subTest(options=options):
                proc = self._run_installer_subprocess(
                    ["recover", "--home", str(self.home), *options]
                )
                self.assertEqual(proc.returncode, 2)
                self.assertTrue(proc.stderr.strip())
                self.assertEqual(snapshot_tree(self.home), before_snapshot)
                self.assertEqual(
                    self.journal_path.read_bytes(), journal_bytes
                )
                self.assertEqual(os.readlink(self.current), self.target_b)
                self.assertEqual(
                    self.state_path.read_bytes(), self.state_a
                )
                self._assert_managed_links_release_and_config_preserved(
                    link_targets,
                    release_snapshot,
                    config_path,
                    config_bytes,
                )

    def test_cli_recover_subprocess_from_materialized_release_without_checkout(
        self,
    ):
        (
            before_commit,
            before_state,
            after_commit,
            _after_state,
        ) = self._publish_journal("rollback")
        before_target = f"releases/{before_commit}"
        after_target = f"releases/{after_commit}"
        self._set_current(after_target)
        self._set_state(before_state)
        config_path, config_bytes = self._write_existing_config()
        release_dir = self.data_root / "releases" / self.sha2
        manifest_path = (
            self.data_root / "releases" / f"{self.sha2}.json"
        )
        release_installer = release_dir / "scripts" / "install.py"
        self.mod.validate_release(
            release_dir, manifest_path, expected_commit=self.sha2
        )
        self.assertTrue(release_installer.is_file())
        self.assertEqual(
            stat.S_IMODE(release_installer.stat().st_mode), 0o755
        )
        state_blobs = (before_state, self.state_b)
        journal_bytes = self.journal_path.read_bytes()
        before_snapshot = snapshot_tree(self.home)
        release_snapshot = snapshot_tree(self.data_root / "releases")
        link_targets = {
            key: os.readlink(path)
            for key, path in self._managed_paths().items()
        }

        removed_checkout = self.root / "fixture-source-checkout-removed"
        self.repo.rename(removed_checkout)
        self.assertFalse(self.repo.exists())

        dry_proc = self._run_installer_subprocess(
            ["recover", "--home", str(self.home), "--dry-run"],
            installer_path=release_installer,
        )
        self.assertEqual(dry_proc.returncode, 0, dry_proc.stderr)
        self.assertEqual(dry_proc.stderr, "")
        dry_payload = json.loads(dry_proc.stdout)
        self.assertTrue(dry_payload["ok"])
        self.assertTrue(dry_payload["dry_run"])
        self.assertFalse(dry_payload["executed"])
        self.assertEqual(dry_payload["action"], "restore_current")
        self.assertEqual(
            dry_payload["proposed_action"], "restore_current"
        )
        self.assertFalse(dry_payload["blocked"])
        self.assertFalse(dry_payload["finalized"])
        self._assert_recovery_payload_no_leaks(
            dry_payload,
            state_blobs=state_blobs,
            journal_bytes=journal_bytes,
        )
        self.assertEqual(snapshot_tree(self.home), before_snapshot)
        self.assertFalse(self.repo.exists())
        self._assert_managed_links_release_and_config_preserved(
            link_targets, release_snapshot, config_path, config_bytes
        )

        recover_proc = self._run_installer_subprocess(
            ["recover", "--home", str(self.home)],
            installer_path=release_installer,
        )
        self.assertEqual(recover_proc.returncode, 0, recover_proc.stderr)
        self.assertEqual(recover_proc.stderr, "")
        payload = json.loads(recover_proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "finalized")
        self.assertEqual(payload["action"], "restore_current")
        self.assertEqual(payload["proposed_action"], "restore_current")
        self.assertFalse(payload["blocked"])
        self.assertTrue(payload["finalized"])
        self.assertTrue(payload["restored_current"])
        self.assertTrue(payload["mutated"])
        self.assertFalse(payload["mutation_uncertain"])
        self.assertIsNone(payload["error"])
        self.assertFalse(os.path.lexists(self.journal_path))
        self.assertEqual(os.readlink(self.current), before_target)
        self.assertEqual(self.state_path.read_bytes(), before_state)
        self._assert_recovery_payload_no_leaks(
            payload,
            state_blobs=state_blobs,
            journal_bytes=journal_bytes,
        )
        self._assert_managed_links_release_and_config_preserved(
            link_targets, release_snapshot, config_path, config_bytes
        )
        after_snapshot = snapshot_tree(self.home)
        self.assertEqual(
            after_snapshot,
            self._expected_home_snapshot_after_recovery(
                before_snapshot,
                restored_current_target=before_target,
            ),
        )
        self.assertFalse(self.repo.exists())
        self.assertTrue(removed_checkout.is_dir())

        retry_proc = self._run_installer_subprocess(
            ["recover", "--home", str(self.home)],
            installer_path=release_installer,
        )
        self.assertEqual(retry_proc.returncode, 0, retry_proc.stderr)
        self.assertEqual(retry_proc.stderr, "")
        retry_payload = json.loads(retry_proc.stdout)
        self.assertTrue(retry_payload["ok"])
        self.assertEqual(retry_payload["status"], "no_action")
        self.assertEqual(retry_payload["action"], "none")
        self.assertIn(
            "does not establish installation health",
            " ".join(retry_payload["diagnostics"]),
        )
        self._assert_recovery_payload_no_leaks(
            retry_payload, state_blobs=state_blobs
        )
        self.assertEqual(snapshot_tree(self.home), after_snapshot)
        self.assertFalse(self.repo.exists())

    def test_cli_recover_dry_run_success_decision_matches_exit_code(self):
        cases = (
            ("actionable", False, "finalize", 0, True),
            ("blocked_flag_wins", True, "restore_current", 1, False),
            ("blocked_action_wins", False, "blocked", 1, False),
            ("both_blocking", True, "blocked", 1, False),
        )
        for label, blocked_flag, action, expected_code, expected_ok in cases:
            with self.subTest(case=label):
                classification = {
                    "journal": {
                        "path": "journal",
                        "classification": "absent",
                    },
                    "action": action,
                    "blocked": blocked_flag,
                    "blocking_reasons": [],
                    "diagnostics": [],
                }
                with patch.object(
                    self.mod,
                    "classify_recovery",
                    return_value=classification,
                ):
                    code, stdout, stderr = self._run_cli(
                        [
                            "recover",
                            "--home",
                            str(self.home),
                            "--dry-run",
                        ]
                    )
                self.assertEqual(code, expected_code)
                self.assertEqual(stderr, "")
                payload = json.loads(stdout)
                self.assertEqual(payload["ok"], expected_ok)
                self.assertEqual(payload["ok"], code == 0)
                self.assertTrue(payload["dry_run"])
                self.assertFalse(payload["executed"])
                self.assertEqual(payload["action"], action)
                self.assertEqual(payload["proposed_action"], action)
                self.assertEqual(
                    payload["classification"], classification
                )


class ReleaseMaterializationTests(unittest.TestCase):
    REQUIRED_FILES = {
        "bin/delegate-cli": "#!/usr/bin/env python3\nprint('cli')\n",
        "bin/delegate-chain": "#!/usr/bin/env python3\nprint('chain')\n",
        "scripts/install.py": "#!/usr/bin/env python3\nprint('installer')\n",
        "skills/superpowers-hybrid/SKILL.md": "---\nname: superpowers-hybrid\n---\n",
        "opencode/agents/hybrid-reader.md": "---\nmode: subagent\n---\n",
        "plugin.json": '{"name": "superpowers-hybrid"}\n',
    }

    def setUp(self):
        self.mod = load_installer()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "worker@example.invalid")
        self._git("config", "user.name", "Worker")
        self._write_required_files()
        (self.repo / "extra.txt").write_text("v1\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "initial")
        self.first_sha = self._git("rev-parse", "HEAD").strip()

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def _write_required_files(self):
        for rel, content in self.REQUIRED_FILES.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            if rel.startswith("bin/") or rel == "scripts/install.py":
                path.chmod(0o755)
            else:
                path.chmod(0o644)

    def _commit_all(self, message):
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD").strip()

    def _data_root(self, name="data"):
        return self.root / name / "superpowers-hybrid"

    def _materialize(self, data_root=None, **kwargs):
        mod = self.mod
        return mod.materialize_release(
            repo_root=self.repo,
            data_root=self._data_root() if data_root is None else data_root,
            **kwargs,
        )

    @staticmethod
    def _tar_bytes(entries):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            for entry in entries:
                info = tarfile.TarInfo(entry["name"])
                info.mode = entry.get("mode", 0o644)
                kind = entry.get("type", "file")
                if kind == "file":
                    data = entry.get("data", b"")
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
                elif kind == "dir":
                    info.type = tarfile.DIRTYPE
                    archive.addfile(info)
                elif kind == "symlink":
                    info.type = tarfile.SYMTYPE
                    info.linkname = entry["linkname"]
                    archive.addfile(info)
                elif kind == "hardlink":
                    info.type = tarfile.LNKTYPE
                    info.linkname = entry["linkname"]
                    archive.addfile(info)
                elif kind == "fifo":
                    info.type = tarfile.FIFOTYPE
                    archive.addfile(info)
                else:
                    raise AssertionError(f"unknown tar kind: {kind}")
        return buf.getvalue()

    def test_default_data_root_and_xdg_home_isolation(self):
        mod = self.mod
        xdg = self.root / "xdg-data"
        caller = self.root / "caller-data"
        base_env = dict(os.environ)
        base_env["HOME"] = str(self.home)
        base_env.pop("XDG_DATA_HOME", None)

        with patch.dict(os.environ, base_env, clear=True):
            self.assertEqual(
                mod.resolve_data_root(),
                self.home / ".local" / "share" / "superpowers-hybrid",
            )

        with patch.dict(os.environ, {**base_env, "XDG_DATA_HOME": str(xdg)}, clear=True):
            self.assertEqual(mod.resolve_data_root(), xdg / "superpowers-hybrid")

        with patch.dict(os.environ, {**base_env, "XDG_DATA_HOME": "relative/data"}, clear=True):
            self.assertEqual(
                mod.resolve_data_root(),
                self.home / ".local" / "share" / "superpowers-hybrid",
            )

        with patch.dict(os.environ, {**base_env, "XDG_DATA_HOME": str(caller)}, clear=True):
            self.assertEqual(
                mod.resolve_data_root(home=self.home),
                self.home / ".local" / "share" / "superpowers-hybrid",
            )
            self.assertFalse(caller.exists())

    def test_head_and_explicit_commit_selection(self):
        (self.repo / "extra.txt").write_text("v2\n", encoding="utf-8")
        second_sha = self._commit_all("second")
        data_root = self._data_root()

        head = self._materialize(data_root=data_root)
        self.assertEqual(head["commit"], second_sha)
        self.assertFalse(head["reused"])
        self.assertEqual(head["release_dir"], data_root / "releases" / second_sha)
        self.assertEqual(head["manifest_path"], data_root / "releases" / f"{second_sha}.json")
        self.assertEqual((head["release_dir"] / "extra.txt").read_text(encoding="utf-8"), "v2\n")

        first = self._materialize(data_root=data_root, commit=self.first_sha)
        self.assertEqual(first["commit"], self.first_sha)
        self.assertFalse(first["reused"])
        self.assertEqual(first["release_dir"], data_root / "releases" / self.first_sha)
        self.assertEqual((first["release_dir"] / "extra.txt").read_text(encoding="utf-8"), "v1\n")

    def test_invalid_commit_rejection(self):
        mod = self.mod
        data_root = self._data_root()
        invalid = [
            "HEAD",
            self.first_sha[:12],
            "0" * 40,
        ]
        # A valid Git object that is not a commit.
        blob = subprocess.run(
            ["git", "-C", str(self.repo), "hash-object", "-w", "--stdin"],
            input="not a commit\n",
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        invalid.append(blob)

        for commit in invalid:
            with self.subTest(commit=commit):
                with self.assertRaises(mod.ReleaseError):
                    mod.materialize_release(
                        repo_root=self.repo,
                        data_root=data_root,
                        commit=commit,
                    )
        self.assertFalse((data_root / "releases").exists())

    def test_malformed_manifest_is_rejected(self):
        mod = self.mod
        result = self._materialize()
        valid = json.loads(result["manifest_path"].read_text(encoding="utf-8"))
        manifests = self.root / "malformed-manifests"
        manifests.mkdir()

        def copy():
            return json.loads(json.dumps(valid))

        cases = {}
        raw = json.dumps(valid)
        cases["duplicate top-level key"] = raw.replace(
            '"files":', '"schema": 1, "files":', 1
        )
        extra_entry = json.dumps(valid["files"]["extra.txt"])
        cases["duplicate file key"] = raw.replace(
            '"files": {', '"files": {"extra.txt": ' + extra_entry + ', ', 1
        )
        for label, bad_path in {
            "parent path": "../escape.txt",
            "absolute path": str(self.root / "escape.txt"),
            "backslash path": "a\\b.txt",
            "empty segment": "a//b.txt",
            "dot segment": "a/./b.txt",
            "git metadata path": ".git/config",
            "empty path": "",
            "directory suffix": "nested/",
        }.items():
            payload = copy()
            payload["files"][bad_path] = {"mode": "0644", "sha256": "0" * 64}
            cases[label] = payload
        for bad_mode in ("0600", "0700", "0750", "0644 ", "644", "0777", 644, None):
            payload = copy()
            payload["files"]["extra.txt"]["mode"] = bad_mode
            cases[f"invalid mode {bad_mode!r}"] = payload
        for bad_hash in ("A" * 64, "0" * 63, "g" * 64, "", 123, None):
            payload = copy()
            payload["files"]["extra.txt"]["sha256"] = bad_hash
            cases[f"invalid hash {bad_hash!r}"] = payload
        for bad_schema in ("1", True, False, 1.0, None, [1], {"schema": 1}):
            payload = copy()
            payload["schema"] = bad_schema
            cases[f"invalid schema {bad_schema!r}"] = payload
        for label, mutate in {
            "files list": lambda payload: payload.__setitem__("files", []),
            "commit integer": lambda payload: payload.__setitem__("commit", 123),
            "entry list": lambda payload: payload["files"].__setitem__(
                "extra.txt", ["0644", "0" * 64]
            ),
            "entry extra key": lambda payload: payload["files"]["extra.txt"].__setitem__(
                "extra", "value"
            ),
        }.items():
            payload = copy()
            mutate(payload)
            cases[label] = payload

        for index, (label, payload) in enumerate(cases.items()):
            with self.subTest(case=label):
                path = manifests / f"case-{index}.json"
                if isinstance(payload, str):
                    path.write_text(payload, encoding="utf-8")
                else:
                    path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(mod.ReleaseError):
                    mod.validate_release(result["release_dir"], path)

    def test_dirty_and_untracked_content_is_excluded_and_warned(self):
        (self.repo / "extra.txt").write_text("dirty working tree\n", encoding="utf-8")
        (self.repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")

        with self.assertWarns(RuntimeWarning):
            result = self._materialize()

        release_dir = result["release_dir"]
        self.assertEqual((release_dir / "extra.txt").read_text(encoding="utf-8"), "v1\n")
        self.assertFalse((release_dir / "untracked.txt").exists())
        self.assertFalse((release_dir / ".git").exists())

    def test_snapshot_completeness_and_executable_permissions(self):
        result = self._materialize()
        release_dir = result["release_dir"]
        manifest_path = result["manifest_path"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        for rel in self.REQUIRED_FILES:
            self.assertTrue((release_dir / rel).is_file(), rel)
            self.assertIn(rel, manifest["files"])
        self.assertEqual(manifest["schema"], 1)
        self.assertEqual(manifest["commit"], self.first_sha)

        for rel in ("bin/delegate-cli", "bin/delegate-chain", "scripts/install.py"):
            self.assertEqual(stat.S_IMODE((release_dir / rel).stat().st_mode), 0o755, rel)
            self.assertEqual(manifest["files"][rel]["mode"], "0755")
        self.assertEqual(stat.S_IMODE((release_dir / "extra.txt").stat().st_mode), 0o644)
        self.assertEqual(manifest["files"]["extra.txt"]["mode"], "0644")
        self.assertEqual(
            manifest["files"]["extra.txt"]["sha256"],
            hashlib.sha256(b"v1\n").hexdigest(),
        )
        self.assertFalse((release_dir / ".git").exists())

    def test_runtime_entrypoints_do_not_mutate_release_snapshot(self):
        mod = self.mod
        # Replace the fixture prints with the real repository entrypoints committed
        # into a temporary Git fixture, so --help executes the actual CLIs/installer.
        for rel in self.REQUIRED_FILES:
            source = REPO_ROOT / rel
            destination = self.repo / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(source.read_bytes())
            if rel in ("bin/delegate-cli", "bin/delegate-chain", "scripts/install.py"):
                destination.chmod(0o755)
            else:
                destination.chmod(0o644)
        real_sha = self._commit_all("real repository entrypoints")
        result = self.mod.materialize_release(
            repo_root=self.repo, data_root=self._data_root("real-entrypoints")
        )
        self.assertEqual(result["commit"], real_sha)
        release_dir = result["release_dir"]
        manifest_path = result["manifest_path"]
        before = snapshot_tree(release_dir)

        cwd = self.root / "entrypoint-cwd"
        cwd.mkdir()
        env = dict(os.environ)
        env["HOME"] = str(self.home)
        env.pop("XDG_CONFIG_HOME", None)
        env.pop("XDG_DATA_HOME", None)
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        env.pop("PYTHONPYCACHEPREFIX", None)
        for rel in ("bin/delegate-cli", "bin/delegate-chain", "scripts/install.py"):
            with self.subTest(entrypoint=rel):
                proc = subprocess.run(
                    [str(release_dir / rel), "--help"],
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                # delegate-cli converts argparse's help SystemExit into exit 2.
                self.assertIn(proc.returncode, (0, 2), proc.stderr)
                self.assertIn("usage:", proc.stdout + proc.stderr)
        self.assertEqual(snapshot_tree(release_dir), before)
        unexpected = [
            path.relative_to(release_dir).as_posix()
            for path in release_dir.rglob("*")
            if path.name == "__pycache__" or path.suffix == ".pyc"
        ]
        self.assertEqual(unexpected, [])
        self.assertFalse((release_dir / "bin" / "__pycache__").exists())
        mod.validate_release(
            release_dir, manifest_path, expected_commit=real_sha
        )

    def test_archive_rejects_export_ignore_omitted_committed_content(self):
        mod = self.mod
        (self.repo / ".gitattributes").write_text("extra.txt export-ignore\n", encoding="utf-8")
        sha = self._commit_all("ignore extra from archive")
        data_root = self._data_root("omit")
        with self.assertRaisesRegex(mod.ReleaseError, r"missing from archive: extra\.txt"):
            mod.materialize_release(repo_root=self.repo, data_root=data_root)
        self.assertFalse((data_root / "releases" / sha).exists())
        self.assertFalse((data_root / "releases" / f"{sha}.json").exists())

    def test_archive_rejects_export_subst_transformed_committed_content(self):
        mod = self.mod
        (self.repo / "extra.txt").write_text("$Format:%H$\n", encoding="utf-8")
        (self.repo / ".gitattributes").write_text("extra.txt export-subst\n", encoding="utf-8")
        sha = self._commit_all("substitute archive content")
        data_root = self._data_root("subst")
        with self.assertRaisesRegex(mod.ReleaseError, r"content mismatch for extra\.txt"):
            mod.materialize_release(repo_root=self.repo, data_root=data_root)
        self.assertFalse((data_root / "releases" / sha).exists())
        self.assertFalse((data_root / "releases" / f"{sha}.json").exists())

    def test_missing_required_runtime_file_is_rejected(self):
        mod = self.mod
        (self.repo / "plugin.json").unlink()
        sha = self._commit_all("remove required file")
        data_root = self._data_root()
        with self.assertRaises(mod.ReleaseError):
            mod.materialize_release(repo_root=self.repo, data_root=data_root)
        self.assertFalse((data_root / "releases" / sha).exists())
        self.assertFalse((data_root / "releases" / f"{sha}.json").exists())

    def test_required_runtime_file_must_be_executable(self):
        mod = self.mod
        (self.repo / "bin" / "delegate-cli").chmod(0o644)
        sha = self._commit_all("make cli non-executable")
        data_root = self._data_root()
        with self.assertRaises(mod.ReleaseError):
            mod.materialize_release(repo_root=self.repo, data_root=data_root)
        self.assertFalse((data_root / "releases" / sha).exists())

    def test_unsafe_archive_entries_are_rejected(self):
        mod = self.mod
        absolute_escape = self.root / "extract" / "absolute-escape.txt"
        cases = {
            "parent traversal": [{"name": "../escape.txt", "data": b"bad"}],
            "absolute path": [{"name": str(absolute_escape), "data": b"bad"}],
            "symlink": [{"name": "link", "type": "symlink", "linkname": "/etc/passwd"}],
            "hardlink": [{"name": "hard", "type": "hardlink", "linkname": "file"}],
            "fifo": [{"name": "pipe", "type": "fifo"}],
            "git metadata": [{"name": ".git/config", "data": b"bad"}],
        }
        for label, entries in cases.items():
            with self.subTest(case=label):
                dest = self.root / "extract" / label.replace(" ", "-")
                dest.mkdir(parents=True)
                with self.assertRaises(mod.ReleaseError):
                    mod._extract_archive(self._tar_bytes(entries), dest)
                self.assertFalse((self.root / "extract" / "escape.txt").exists())
                self.assertFalse(absolute_escape.exists())

    def test_archive_directory_entries_with_trailing_slash_are_normalized(self):
        mod = self.mod
        dest = self.root / "extract" / "directory-normalization"
        dest.mkdir(parents=True)
        files = mod._extract_archive(
            self._tar_bytes(
                [
                    {"name": "nested/", "type": "dir"},
                    {"name": "nested/file.txt", "data": b"ok\n"},
                ]
            ),
            dest,
        )
        self.assertEqual(
            files,
            {
                "nested/file.txt": {
                    "mode": "0644",
                    "sha256": hashlib.sha256(b"ok\n").hexdigest(),
                }
            },
        )
        self.assertEqual((dest / "nested" / "file.txt").read_bytes(), b"ok\n")

    def test_submodule_is_rejected(self):
        mod = self.mod
        self._git(
            "update-index", "--add", "--cacheinfo",
            f"160000,{self.first_sha},vendor/sub",
        )
        self._git("commit", "-q", "-m", "add gitlink")
        sha = self._git("rev-parse", "HEAD").strip()
        data_root = self._data_root()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            with self.assertRaisesRegex(mod.ReleaseError, "(?i)submodule"):
                mod.materialize_release(
                    repo_root=self.repo,
                    data_root=data_root,
                    commit=sha,
                )
        self.assertFalse((data_root / "releases" / sha).exists())
        self.assertFalse((data_root / "releases" / f"{sha}.json").exists())

    def test_existing_valid_release_is_reused(self):
        first = self._materialize()
        manifest_bytes = first["manifest_path"].read_bytes()
        manifest_mtime = first["manifest_path"].stat().st_mtime_ns
        file_mtime = (first["release_dir"] / "extra.txt").stat().st_mtime_ns

        second = self._materialize()
        self.assertTrue(second["reused"])
        self.assertEqual(second["release_dir"], first["release_dir"])
        self.assertEqual(second["manifest_path"], first["manifest_path"])
        self.assertEqual(second["manifest_path"].read_bytes(), manifest_bytes)
        self.assertEqual(second["manifest_path"].stat().st_mtime_ns, manifest_mtime)
        self.assertEqual((second["release_dir"] / "extra.txt").stat().st_mtime_ns, file_mtime)

    def test_missing_modified_unexpected_and_invalid_files_are_detected(self):
        mod = self.mod
        cases = {
            "missing": lambda rel: (rel / "extra.txt").unlink(),
            "modified content": lambda rel: (rel / "extra.txt").write_text("changed\n", encoding="utf-8"),
            "modified mode": lambda rel: (rel / "extra.txt").chmod(0o755),
            "unexpected file": lambda rel: (rel / "unexpected.txt").write_text("x\n", encoding="utf-8"),
            "unexpected directory": lambda rel: (rel / "unexpected-dir").mkdir(),
            "symlink": lambda rel: (
                (rel / "extra.txt").unlink(),
                (rel / "extra.txt").symlink_to(rel / "plugin.json"),
            ),
            "special file": lambda rel: (
                (rel / "extra.txt").unlink(),
                os.mkfifo(rel / "extra.txt"),
            ),
        }
        for label, corrupt in cases.items():
            with self.subTest(case=label):
                data_root = self._data_root(f"data-{label.replace(' ', '-')}")
                result = self._materialize(data_root=data_root)
                corrupt(result["release_dir"])
                with self.assertRaises(mod.ReleaseError):
                    mod.validate_release(
                        result["release_dir"],
                        result["manifest_path"],
                        expected_commit=self.first_sha,
                    )

    def test_validation_fails_closed_on_filesystem_inspection_errors(self):
        mod = self.mod
        result = self._materialize()
        release_dir = result["release_dir"]
        manifest_path = result["manifest_path"]

        def failing_walk(path, topdown=True, onerror=None, followlinks=False):
            if onerror is not None:
                onerror(OSError("simulated traversal failure"))
            return iter(())

        with patch("os.walk", side_effect=failing_walk):
            with self.assertRaises(mod.ReleaseError) as ctx:
                mod.validate_release(
                    release_dir, manifest_path, expected_commit=self.first_sha
                )
        self.assertIn("simulated traversal failure", str(ctx.exception))
        self.assertIn(str(release_dir), str(ctx.exception))

        target = release_dir / "extra.txt"
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == target:
                raise OSError("simulated lstat failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            with self.assertRaises(mod.ReleaseError) as ctx:
                mod.validate_release(
                    release_dir, manifest_path, expected_commit=self.first_sha
                )
        self.assertIn("simulated lstat failure", str(ctx.exception))
        self.assertIn("extra.txt", str(ctx.exception))

    def test_corrupt_or_conflicting_release_is_refused_without_overwrite(self):
        mod = self.mod
        result = self._materialize()
        release_dir = result["release_dir"]
        manifest_path = result["manifest_path"]
        corrupt_file = release_dir / "extra.txt"
        corrupt_file.write_text("corrupted\n", encoding="utf-8")
        corrupt_manifest = manifest_path.read_bytes()

        with self.assertRaises(mod.ReleaseError):
            self._materialize()
        self.assertEqual(corrupt_file.read_text(encoding="utf-8"), "corrupted\n")
        self.assertEqual(manifest_path.read_bytes(), corrupt_manifest)

        # A dangling manifest or incomplete directory is a conflict, not something to overwrite.
        for label, existing in (("manifest-only", self.first_sha), ("dir-only", self.first_sha)):
            with self.subTest(conflict=label):
                data_root = self._data_root(f"conflict-{label}")
                releases = data_root / "releases"
                releases.mkdir(parents=True)
                if label == "manifest-only":
                    manifest_path = releases / f"{existing}.json"
                    manifest_path.write_text("{corrupt", encoding="utf-8")
                    sentinel = manifest_path
                else:
                    release_dir = releases / existing
                    release_dir.mkdir()
                    sentinel = release_dir / "keep.txt"
                    sentinel.write_text("keep\n", encoding="utf-8")
                with self.assertRaises(mod.ReleaseError):
                    self._materialize(data_root=data_root)
                self.assertTrue(sentinel.exists())
                if label == "manifest-only":
                    self.assertEqual(sentinel.read_text(encoding="utf-8"), "{corrupt")
                else:
                    self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n")

    def test_failed_publication_rolls_back_and_safe_retry_succeeds(self):
        mod = self.mod
        data_root = self._data_root()
        expected_release = data_root / "releases" / self.first_sha
        expected_manifest = data_root / "releases" / f"{self.first_sha}.json"
        real_replace = os.replace
        calls = {"n": 0}

        def fail_manifest_publish(src, dst):
            calls["n"] += 1
            if Path(dst) == expected_manifest:
                raise OSError("simulated publication failure")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=fail_manifest_publish):
            with self.assertRaises(OSError):
                mod.materialize_release(repo_root=self.repo, data_root=data_root)

        self.assertGreaterEqual(calls["n"], 1)
        self.assertFalse(expected_release.exists())
        self.assertFalse(expected_manifest.exists())
        leftovers = list((data_root / "releases").iterdir())
        self.assertEqual(leftovers, [])

        retry = mod.materialize_release(repo_root=self.repo, data_root=data_root)
        self.assertFalse(retry["reused"])
        self.assertEqual(retry["release_dir"], expected_release)
        self.assertEqual(retry["manifest_path"], expected_manifest)
        mod.validate_release(expected_release, expected_manifest, expected_commit=self.first_sha)

    def test_failed_publication_reports_cleanup_failure_and_residual_paths(self):
        mod = self.mod
        data_root = self._data_root()
        releases = data_root / "releases"
        releases.mkdir(parents=True)
        unrelated = releases / "unrelated.txt"
        unrelated.write_text("keep\n", encoding="utf-8")
        expected_release = releases / self.first_sha
        expected_manifest = releases / f"{self.first_sha}.json"
        real_replace = os.replace

        def fail_manifest_publish(src, dst):
            if Path(dst) == expected_manifest:
                raise OSError("simulated publication failure")
            return real_replace(src, dst)

        with patch("os.replace", side_effect=fail_manifest_publish), patch(
            "shutil.rmtree", side_effect=OSError("simulated cleanup failure")
        ):
            with self.assertRaises(mod.ReleaseError) as ctx:
                mod.materialize_release(repo_root=self.repo, data_root=data_root)

        message = str(ctx.exception)
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertEqual(str(ctx.exception.__cause__), "simulated publication failure")
        self.assertIn("simulated publication failure", message)
        self.assertIn(str(expected_release), message)
        self.assertIn("simulated cleanup failure", message)
        self.assertTrue(expected_release.is_dir())
        self.assertFalse(expected_manifest.exists())
        self.assertFalse(
            any(path.name.startswith(".manifest-") for path in releases.iterdir())
        )
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep\n")


class AntigravitySubprocessTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_installer()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_run_agy_success_preserves_command_and_bounds_timeout(self):
        command = ["/fake/agy", "plugin", "list", "--json"]
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(
                argv, 0, "  stdout text \n", " stderr text\n"
            )

        with patch.object(self.mod.subprocess, "run", side_effect=fake_run) as run:
            result = self.mod._run_agy(
                "/fake/agy",
                ["plugin", "list", "--json"],
                dry_run=False,
                home=None,
            )

        self.assertEqual(self.mod.AGY_COMMAND_TIMEOUT_SECONDS, 30)
        self.assertEqual(
            result,
            {
                "status": "ok",
                "exit_code": 0,
                "command": command,
                "stdout": "stdout text",
                "stderr": "stderr text",
            },
        )
        self.assertEqual(len(calls), 1)
        argv, kwargs = calls[0]
        self.assertEqual(argv, command)
        self.assertEqual(
            kwargs,
            {
                "env": None,
                "capture_output": True,
                "text": True,
                "check": False,
                "timeout": 30,
            },
        )
        run.assert_called_once()

    def test_run_agy_preserves_argument_order_home_and_environment_sanitization(self):
        home = self.root / "nested" / ".." / "home"
        captured = {}

        def fake_run(argv, **kwargs):
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(argv, 0, "", "")

        env = {
            "HOME": "/original/home",
            "XDG_CONFIG_HOME": "/xdg/config",
            "XDG_DATA_HOME": "/xdg/data",
            "XDG_CACHE_HOME": "/xdg/cache",
            "GEMINI_HOME": "/gemini/home",
            "KEEP_ME": "kept",
            "PATH": "/usr/bin",
        }
        with patch.dict(os.environ, env, clear=True), patch.object(
            self.mod.subprocess, "run", side_effect=fake_run
        ):
            result = self.mod._run_agy(
                "/fake/agy",
                ["plugin", "install", str(self.root), "--force"],
                dry_run=False,
                home=home,
            )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            captured["argv"],
            ["/fake/agy", "plugin", "install", str(self.root), "--force"],
        )
        self.assertEqual(
            captured["kwargs"]["env"],
            {"HOME": str(home.resolve()), "KEEP_ME": "kept", "PATH": "/usr/bin"},
        )

    def test_run_agy_nonzero_exit_is_error(self):
        command = ["/fake/agy", "plugin", "list"]
        with patch.object(
            self.mod.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                command, 3, "out\n", "err\n"
            ),
        ) as run:
            result = self.mod._run_agy(
                "/fake/agy", ["plugin", "list"], dry_run=False, home=None
            )

        run.assert_called_once()
        self.assertEqual(
            result,
            {
                "status": "error",
                "exit_code": 3,
                "command": command,
                "stdout": "out",
                "stderr": "err",
            },
        )

    def test_run_agy_missing_executable_returns_skipped_without_subprocess(self):
        with patch.object(self.mod.shutil, "which", return_value=None) as which, patch.object(
            self.mod.subprocess, "run", side_effect=AssertionError("must not run")
        ) as run:
            result = self.mod._run_agy(
                None, ["plugin", "list"], dry_run=False, home=self.home
            )

        which.assert_called_once_with("agy")
        run.assert_not_called()
        self.assertEqual(
            result,
            {"status": "skipped_missing_agy", "command": ["agy", "plugin", "list"]},
        )

    def test_run_agy_explicit_empty_does_not_discover_or_execute(self):
        with patch.object(
            self.mod.shutil,
            "which",
            side_effect=AssertionError("explicit empty must not discover"),
        ) as which, patch.object(
            self.mod.subprocess,
            "run",
            side_effect=AssertionError("explicit empty must not execute"),
        ) as run:
            result = self.mod._run_agy(
                "",
                ["plugin", "list", "--json"],
                dry_run=False,
                home=self.home,
            )

        which.assert_not_called()
        run.assert_not_called()
        self.assertEqual(result["status"], "error")
        self.assertEqual(
            result["command"], ["", "plugin", "list", "--json"]
        )
        self.assertIn("empty", result["stderr"].lower())

    def test_run_agy_os_error_is_structured_error(self):
        command = ["/fake/agy", "plugin", "list"]
        with patch.object(
            self.mod.subprocess,
            "run",
            side_effect=OSError("cannot execute"),
        ) as run:
            result = self.mod._run_agy(
                "/fake/agy", ["plugin", "list"], dry_run=False, home=None
            )

        run.assert_called_once()
        self.assertEqual(
            result,
            {"status": "error", "command": command, "stderr": "cannot execute"},
        )

    def test_run_agy_dry_run_does_not_execute_subprocess(self):
        with patch.object(
            self.mod.subprocess,
            "run",
            side_effect=AssertionError("dry-run must not execute"),
        ) as run:
            result = self.mod._run_agy(
                "/fake/agy",
                ["plugin", "install", "source"],
                dry_run=True,
                home=self.home,
            )

        run.assert_not_called()
        self.assertEqual(
            result,
            {
                "status": "dry_run",
                "command": ["/fake/agy", "plugin", "install", "source"],
            },
        )

    def test_run_agy_timeout_without_partial_output_is_structured_failure(self):
        command = ["/fake/agy", "plugin", "list"]

        def fake_run(argv, **kwargs):
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        with patch.object(
            self.mod.subprocess, "run", side_effect=fake_run
        ) as run:
            result = self.mod._run_agy(
                "/fake/agy", ["plugin", "list"], dry_run=False, home=None
            )

        run.assert_called_once()
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["timeout_seconds"], 30)
        self.assertEqual(result["command"], command)
        self.assertIn("timed out after 30 seconds", result["error"])
        self.assertEqual(result["stdout"], "")
        self.assertEqual(result["stderr"], "")
        self.assertNotEqual(result.get("exit_code"), 0)

    def test_run_agy_timeout_preserves_partial_bytes_output(self):
        command = ["/fake/agy", "plugin", "list"]

        def fake_run(argv, **kwargs):
            raise subprocess.TimeoutExpired(
                command,
                kwargs["timeout"],
                output=b"partial \xff out\n",
                stderr=b"partial bytes err\n",
            )

        with patch.object(
            self.mod.subprocess, "run", side_effect=fake_run
        ) as run:
            result = self.mod._run_agy(
                "/fake/agy", ["plugin", "list"], dry_run=False, home=None
            )

        run.assert_called_once()
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["stdout"], "partial \ufffd out")
        self.assertEqual(result["stderr"], "partial bytes err")

    def test_run_agy_timeout_preserves_partial_text_output(self):
        command = ["/fake/agy", "plugin", "list"]

        def fake_run(argv, **kwargs):
            raise subprocess.TimeoutExpired(
                command,
                kwargs["timeout"],
                output="partial text out\n",
                stderr="partial text err\n",
            )

        with patch.object(
            self.mod.subprocess, "run", side_effect=fake_run
        ) as run:
            result = self.mod._run_agy(
                "/fake/agy", ["plugin", "list"], dry_run=False, home=None
            )

        run.assert_called_once()
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["stdout"], "partial text out")
        self.assertEqual(result["stderr"], "partial text err")

    def test_check_status_surfaces_agy_timeout_as_non_success(self):
        command = ["/fake/agy", "plugin", "list"]

        def fake_run(argv, **kwargs):
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        with patch.object(self.mod.subprocess, "run", side_effect=fake_run):
            result = self.mod.check_status(
                home=self.home,
                repo_root=self.root,
                agy_bin="/fake/agy",
                skip_agy_plugin=False,
            )

        agy = result["antigravity_plugins"]
        self.assertEqual(agy["status"], "error")
        self.assertTrue(agy["timed_out"])
        self.assertNotEqual(agy.get("exit_code"), 0)


class AntigravityInspectionTests(unittest.TestCase):
    REQUIRED_FILES = ReleaseMaterializationTests.REQUIRED_FILES

    def setUp(self):
        self.mod = load_installer()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "worker@example.invalid")
        self._git("config", "user.name", "Worker")
        for rel, content in self.REQUIRED_FILES.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            path.chmod(0o755 if rel.startswith("bin/") else 0o644)
        self.sha1 = self._commit_all("initial")
        installed = self.mod.install_all(
            home=self.home, repo_root=self.repo, skip_agy_plugin=True
        )
        self.assertTrue(installed["ok"])
        self.data_root = self.home / ".local" / "share" / "superpowers-hybrid"
        self.release_dir = self.data_root / "releases" / self.sha1
        self.manifest_path = self.data_root / "releases" / f"{self.sha1}.json"
        self.manifest = self.mod.validate_release(
            self.release_dir, self.manifest_path, expected_commit=self.sha1
        )
        self.home_resolved = self.home.resolve()
        self.plugin_dir = (
            self.home_resolved
            / ".gemini"
            / "config"
            / "plugins"
            / "superpowers-hybrid"
        )
        self._copy_release_to(self.plugin_dir)

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def _commit_all(self, message):
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD").strip()

    def _copy_release_to(self, destination):
        if destination.is_symlink() or destination.is_file():
            destination.unlink()
        elif destination.is_dir():
            shutil.rmtree(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.release_dir, destination)

    def _entry(self, **overrides):
        entry = {
            "name": "superpowers-hybrid",
            "enabled": True,
            "version": "0.1.0",
            "source": "antigravity",
            "path": str(self.plugin_dir),
            "skills": ["superpowers-hybrid"],
        }
        entry.update(overrides)
        return entry

    def _status_stdout(
        self,
        stdout,
        *,
        explicit_home=True,
        env=None,
        calls=None,
        agy_bin="/fake/agy",
    ):
        calls = [] if calls is None else calls

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        kwargs = {
            "repo_root": self.repo,
            "env": env,
            "agy_bin": agy_bin,
            "skip_agy_plugin": False,
            "home": self.home if explicit_home else None,
        }
        with patch.object(self.mod.subprocess, "run", side_effect=fake_run):
            result = self.mod.check_status(**kwargs)
        return result, calls

    def _status(self, entries=None, **kwargs):
        if entries is None:
            entries = [self._entry()]
        stdout = json.dumps(entries)
        return self._status_stdout(stdout, **kwargs)

    def _assert_unverified(self, result, *, identity="unverified", content="unknown"):
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "unverified")
        self.assertEqual(semantic["identity"], identity)
        self.assertEqual(semantic["content"], content)

    def test_matching_enabled_plugin_is_synchronized(self):
        result, calls = self._status()
        self.assertEqual(
            result["antigravity"],
            {
                "status": "synchronized",
                "identity": "verified",
                "content": "matching",
                "enabled": True,
            },
        )
        self.assertEqual(result["antigravity_plugins"]["status"], "ok")
        self.assertEqual(len(calls), 1)

    def test_modified_regular_file_is_out_of_sync(self):
        (self.plugin_dir / "plugin.json").write_text("changed\n", encoding="utf-8")
        result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "out_of_sync")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "different")
        self.assertTrue(semantic["enabled"])
        self.assertIn("modified content: plugin.json", semantic["diagnostics"])

    def test_missing_regular_file_is_out_of_sync(self):
        (self.plugin_dir / "plugin.json").unlink()
        result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "out_of_sync")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "different")
        self.assertIn("missing file: plugin.json", semantic["diagnostics"])

    def test_additional_regular_file_is_out_of_sync(self):
        (self.plugin_dir / "extra.txt").write_text("extra\n", encoding="utf-8")
        result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "out_of_sync")
        self.assertEqual(semantic["content"], "different")
        self.assertIn("unexpected file: extra.txt", semantic["diagnostics"])

    def test_unexpected_directory_layout_is_out_of_sync(self):
        (self.plugin_dir / "unexpected-dir").mkdir()
        result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "out_of_sync")
        self.assertEqual(semantic["content"], "different")
        self.assertIn(
            "unexpected directory: unexpected-dir", semantic["diagnostics"]
        )

    def test_different_file_permissions_with_identical_content_match(self):
        (self.plugin_dir / "plugin.json").chmod(0o600)
        result, _ = self._status()
        self.assertEqual(result["antigravity"]["status"], "synchronized")
        self.assertEqual(result["antigravity"]["content"], "matching")

    def test_disabled_plugin_with_matching_content_is_disabled(self):
        result, _ = self._status([self._entry(enabled=False)])
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "disabled")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "matching")
        self.assertFalse(semantic["enabled"])

    def test_disabled_plugin_preserves_different_content_result(self):
        (self.plugin_dir / "plugin.json").write_text("changed\n", encoding="utf-8")
        result, _ = self._status([self._entry(enabled=False)])
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "disabled")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "different")
        self.assertFalse(semantic["enabled"])

    def test_disabled_plugin_preserves_unverified_content_result(self):
        plugin_file = self.plugin_dir / "plugin.json"
        plugin_file.unlink()
        plugin_file.symlink_to(self.release_dir / "plugin.json")
        result, _ = self._status([self._entry(enabled=False)])
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "disabled")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "unverified")
        self.assertFalse(semantic["enabled"])

    def test_empty_listing_and_confirmed_physical_absence_is_not_installed(self):
        shutil.rmtree(self.home_resolved / ".gemini")
        result, _ = self._status([])
        self.assertEqual(
            result["antigravity"],
            {
                "status": "not_installed",
                "identity": "unknown",
                "content": "unknown",
                "enabled": None,
            },
        )

    def test_empty_listing_with_residual_installed_directory_is_unverified(self):
        result, _ = self._status([])
        self._assert_unverified(result)
        self.assertIn("residual", result["antigravity"]["diagnostics"][0])

    def test_duplicate_matching_plugin_entries_are_unverified(self):
        result, _ = self._status([self._entry(), self._entry()])
        self._assert_unverified(result)
        self.assertEqual(result["antigravity"]["enabled"], None)

    def test_duplicate_json_object_keys_are_unverified(self):
        raw = (
            '[{"name": "superpowers-hybrid", "name": "other", '
            '"enabled": true, "version": "0.1.0", "source": "antigravity", '
            f'"path": {json.dumps(str(self.plugin_dir))}}}]'
        )
        result, _ = self._status_stdout(raw)
        self._assert_unverified(result)
        self.assertIn("Duplicate key", result["antigravity"]["diagnostics"][0])

    def test_malformed_json_and_unexpected_top_level_structures_are_unverified(self):
        cases = {
            "malformed": "{",
            "object": json.dumps({"plugins": []}),
            "non-object entry": json.dumps(["entry"]),
            "invalid constant": (
                '[{"name": "superpowers-hybrid", "enabled": NaN}]'
            ),
        }
        for label, raw in cases.items():
            with self.subTest(case=label):
                result, _ = self._status_stdout(raw)
                self._assert_unverified(result)
                self.assertEqual(result["antigravity"]["enabled"], None)

    def test_unexpected_enabled_field_type_is_unverified(self):
        for value in ("true", 1, None):
            with self.subTest(enabled=value):
                result, _ = self._status([self._entry(enabled=value)])
                self._assert_unverified(result)
                self.assertEqual(result["antigravity"]["enabled"], None)

    def test_unknown_plugin_source_is_unverified(self):
        result, _ = self._status([self._entry(source="other")])
        self._assert_unverified(result)
        self.assertTrue(result["antigravity"]["enabled"])

    def test_unexpected_installed_path_is_unverified_without_inspecting_it(self):
        alternate = self.root / "alternate" / "superpowers-hybrid"
        self._copy_release_to(alternate)
        result, _ = self._status([self._entry(path=str(alternate))])
        self._assert_unverified(result)
        self.assertEqual(result["antigravity"]["enabled"], True)
        self.assertIn(
            "trusted plugin location",
            result["antigravity"]["diagnostics"][0],
        )

    def test_symlink_in_installed_path_component_prevents_following(self):
        shutil.rmtree(self.home_resolved / ".gemini")
        external_plugins = self.root / "external-plugins"
        external_plugin = external_plugins / "superpowers-hybrid"
        self._copy_release_to(external_plugin)
        config_dir = self.home_resolved / ".gemini" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "plugins").symlink_to(external_plugins)
        result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "unverified")
        self.assertEqual(semantic["identity"], "unverified")
        self.assertEqual(semantic["content"], "unknown")
        self.assertTrue(semantic["enabled"])
        self.assertIn(
            "symlink in installed path", semantic["diagnostics"][0]
        )

    def test_matching_entry_with_missing_installed_root_is_unverified(self):
        shutil.rmtree(self.plugin_dir)
        result, _ = self._status()
        self._assert_unverified(result)
        self.assertTrue(result["antigravity"]["enabled"])
        self.assertIn("missing", result["antigravity"]["diagnostics"][0])

    def test_matching_entry_with_missing_intermediate_path_is_unverified(self):
        shutil.rmtree(self.home_resolved / ".gemini" / "config")
        result, _ = self._status()
        self._assert_unverified(result)
        self.assertTrue(result["antigravity"]["enabled"])
        self.assertIn("missing", result["antigravity"]["diagnostics"][0])

    def test_installed_root_as_regular_file_is_unverified(self):
        shutil.rmtree(self.plugin_dir)
        self.plugin_dir.write_text("not a directory\n", encoding="utf-8")
        result, _ = self._status()
        self._assert_unverified(result)
        self.assertTrue(result["antigravity"]["enabled"])
        self.assertIn(
            "not a directory", result["antigravity"]["diagnostics"][0]
        )

    def test_symlink_at_installed_root_is_unverified(self):
        external = self.root / "external-installed-root"
        self._copy_release_to(external)
        shutil.rmtree(self.plugin_dir)
        self.plugin_dir.symlink_to(external)
        result, _ = self._status()
        self._assert_unverified(result)
        self.assertTrue(result["antigravity"]["enabled"])
        self.assertIn(
            "symlink in installed path", result["antigravity"]["diagnostics"][0]
        )

    def test_path_inspection_failure_is_unverified_without_content_scan(self):
        target = self.plugin_dir
        real_lstat = Path.lstat

        def failing_lstat(path):
            if path == target:
                raise OSError("simulated installed path inspection failure")
            return real_lstat(path)

        with patch.object(Path, "lstat", failing_lstat):
            result, _ = self._status()
        self._assert_unverified(result)
        self.assertTrue(result["antigravity"]["enabled"])
        self.assertIn(
            "simulated installed path inspection failure",
            result["antigravity"]["diagnostics"][0],
        )

    def test_disabled_plugin_with_unsafe_physical_path_is_unverified(self):
        shutil.rmtree(self.plugin_dir)
        self.plugin_dir.write_text("not a directory\n", encoding="utf-8")
        result, _ = self._status([self._entry(enabled=False)])
        self._assert_unverified(result)
        self.assertIs(result["antigravity"]["enabled"], False)

    def test_invalid_local_release_with_unsafe_path_keeps_identity_unverified(self):
        (self.release_dir / "plugin.json").write_text("corrupt\n", encoding="utf-8")
        shutil.rmtree(self.plugin_dir)
        self.plugin_dir.write_text("not a directory\n", encoding="utf-8")
        result, _ = self._status()
        self._assert_unverified(result)
        self.assertTrue(result["antigravity"]["enabled"])
        self.assertIn(
            "not a directory", result["antigravity"]["diagnostics"][0]
        )
        self.assertFalse(result["release"]["valid"])

    def test_pending_journal_with_unsafe_path_keeps_identity_unverified(self):
        self._publish_pending_journal()
        shutil.rmtree(self.plugin_dir)
        self.plugin_dir.write_text("not a directory\n", encoding="utf-8")
        result, _ = self._status()
        self._assert_unverified(result)
        self.assertTrue(result["antigravity"]["enabled"])
        self.assertIn(
            "not a directory", result["antigravity"]["diagnostics"][0]
        )
        self.assertEqual(result["transaction"]["status"], "valid")

    def test_failed_identity_verification_skips_content_scan(self):
        shutil.rmtree(self.plugin_dir)
        real_scan = self.mod._scan_tree
        scans = []

        def tracking_scan(root, *, traversal_label):
            scans.append((Path(root), traversal_label))
            return real_scan(root, traversal_label=traversal_label)

        with patch.object(self.mod, "_scan_tree", side_effect=tracking_scan):
            result, _ = self._status()
        self._assert_unverified(result)
        self.assertFalse(
            any(
                label == "installed plugin directory"
                for _, label in scans
            )
        )

    def test_failed_identity_verification_does_not_load_comparison_manifest(self):
        shutil.rmtree(self.plugin_dir)
        self.plugin_dir.write_text("not a directory\n", encoding="utf-8")
        real_load = self.mod._load_manifest
        loaded = []

        def tracking_load(path):
            loaded.append(Path(path))
            return real_load(path)

        with patch.object(self.mod, "_load_manifest", side_effect=tracking_load):
            result, _ = self._status()
        self._assert_unverified(result)
        self.assertEqual(loaded, [self.manifest_path])

    def test_symlink_inside_installed_plugin_tree_is_unverified(self):
        plugin_file = self.plugin_dir / "plugin.json"
        plugin_file.unlink()
        plugin_file.symlink_to(self.release_dir / "plugin.json")
        result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "unverified")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "unverified")
        self.assertIn("invalid symlink: plugin.json", semantic["diagnostics"])

    def test_unexpected_special_filesystem_entry_is_unverified(self):
        os.mkfifo(self.plugin_dir / "special")
        result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "unverified")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "unverified")
        self.assertIn(
            "invalid non-regular file: special", semantic["diagnostics"]
        )

    def test_file_inspection_failure_is_unverified_not_different(self):
        target = self.plugin_dir / "plugin.json"
        real_sha = self.mod._sha256_file

        def failing_sha(path):
            if Path(path) == target:
                raise OSError("simulated unreadable content")
            return real_sha(path)

        with patch.object(self.mod, "_sha256_file", side_effect=failing_sha):
            result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "unverified")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "unverified")
        self.assertIn(
            "simulated unreadable content", semantic["diagnostics"][0]
        )

    def test_directory_traversal_failure_is_unverified(self):
        real_walk = os.walk

        def failing_walk(path, topdown=True, onerror=None, followlinks=False):
            if Path(path) == self.plugin_dir:
                if onerror is not None:
                    onerror(OSError("simulated traversal failure"))
                return iter(())
            return real_walk(
                path, topdown=topdown, onerror=onerror, followlinks=followlinks
            )

        with patch("os.walk", side_effect=failing_walk):
            result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "unverified")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "unverified")
        self.assertIn(
            "simulated traversal failure", semantic["diagnostics"][0]
        )

    def test_ordinary_difference_with_inspection_error_prefers_unverified(self):
        (self.plugin_dir / "plugin.json").write_text("changed\n", encoding="utf-8")
        target = self.plugin_dir / "skills" / "superpowers-hybrid" / "SKILL.md"
        real_sha = self.mod._sha256_file

        def failing_sha(path):
            if Path(path) == target:
                raise OSError("simulated unreadable content")
            return real_sha(path)

        with patch.object(self.mod, "_sha256_file", side_effect=failing_sha):
            result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "unverified")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "unverified")
        joined = "\n".join(semantic["diagnostics"])
        self.assertIn("simulated unreadable content", joined)
        self.assertIn("modified content: plugin.json", joined)

    def test_invalid_active_local_release_makes_content_unverified(self):
        (self.release_dir / "plugin.json").write_text("corrupt\n", encoding="utf-8")
        result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "unverified")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "unverified")
        self.assertFalse(result["release"]["valid"])

    def test_unavailable_active_local_release_makes_content_unverified(self):
        (self.data_root / "current").unlink()
        result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "unverified")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "unverified")
        self.assertFalse(result["release"]["valid"])

    def _publish_pending_journal(self):
        other = "1" * 40
        before_bytes = (self.data_root / "state.json").read_bytes()
        after_bytes = self.mod._serialize_state(
            {
                "schema_version": 1,
                "active_commit": other,
                "previous_commit": self.sha1,
            },
            self.data_root / "state.json",
        )
        journal_path = self.data_root / "transaction.json"
        journal = self.mod._build_transaction_journal(
            "upgrade",
            f"releases/{self.sha1}",
            before_bytes,
            f"releases/{other}",
            after_bytes,
            path=journal_path,
        )
        self.mod._publish_transaction_journal(self.data_root, journal)
        return journal_path

    def test_pending_transaction_prevents_synchronized_claim(self):
        journal_path = self._publish_pending_journal()
        journal_bytes = journal_path.read_bytes()
        before = snapshot_tree(self.home)
        result, _ = self._status()
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "unverified")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "unverified")
        self.assertTrue(semantic["enabled"])
        self.assertIn("transaction journal", semantic["diagnostics"][0])
        self.assertEqual(result["transaction"]["status"], "valid")
        self.assertEqual(journal_path.read_bytes(), journal_bytes)
        self.assertEqual(snapshot_tree(self.home), before)

        journal_path.write_text("{invalid", encoding="utf-8")
        result, _ = self._status()
        self.assertEqual(result["antigravity"]["status"], "unverified")
        self.assertEqual(result["antigravity"]["content"], "unverified")
        self.assertEqual(result["transaction"]["status"], "invalid")

    def test_missing_antigravity_executable_is_unavailable(self):
        with patch.object(self.mod.shutil, "which", return_value=None) as which, patch.object(
            self.mod.subprocess,
            "run",
            side_effect=AssertionError("must not execute missing executable"),
        ) as run:
            result = self.mod.check_status(
                home=self.home,
                repo_root=self.repo,
                agy_bin=None,
                skip_agy_plugin=False,
            )
        which.assert_any_call("agy")
        run.assert_not_called()
        self.assertEqual(result["antigravity_plugins"]["status"], "skipped_missing_agy")
        self.assertEqual(
            result["antigravity_plugins"]["command"],
            ["agy", "plugin", "list", "--json"],
        )
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "unavailable")
        self.assertEqual(semantic["identity"], "unknown")
        self.assertEqual(semantic["content"], "unknown")
        self.assertEqual(semantic["enabled"], None)

    def test_administrative_nonzero_exit_is_error(self):
        command = ["/fake/agy", "plugin", "list", "--json"]
        with patch.object(
            self.mod.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(command, 3, "", "err"),
        ) as run:
            result = self.mod.check_status(
                home=self.home,
                repo_root=self.repo,
                agy_bin="/fake/agy",
                skip_agy_plugin=False,
            )
        run.assert_called_once()
        self.assertEqual(run.call_args[0][0], command)
        self.assertEqual(result["antigravity_plugins"]["status"], "error")
        self.assertEqual(result["antigravity_plugins"]["exit_code"], 3)
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "error")
        self.assertEqual(semantic["identity"], "unknown")
        self.assertEqual(semantic["content"], "unknown")
        self.assertEqual(semantic["enabled"], None)

    def test_administrative_timeout_is_error(self):
        command = ["/fake/agy", "plugin", "list", "--json"]

        def fake_run(argv, **kwargs):
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        with patch.object(self.mod.subprocess, "run", side_effect=fake_run):
            result = self.mod.check_status(
                home=self.home,
                repo_root=self.repo,
                agy_bin="/fake/agy",
                skip_agy_plugin=False,
            )
        self.assertEqual(result["antigravity_plugins"]["status"], "error")
        self.assertTrue(result["antigravity_plugins"]["timed_out"])
        self.assertEqual(result["antigravity"]["status"], "error")
        self.assertEqual(result["antigravity"]["identity"], "unknown")
        self.assertEqual(result["antigravity"]["content"], "unknown")
        self.assertEqual(result["antigravity"]["enabled"], None)

    def test_explicit_skip_flag_does_not_invoke_antigravity(self):
        with patch.object(
            self.mod.subprocess,
            "run",
            side_effect=AssertionError("skip flag must not invoke subprocess"),
        ) as run:
            result = self.mod.check_status(
                home=self.home,
                repo_root=self.repo,
                agy_bin="/fake/agy",
                skip_agy_plugin=True,
            )
        run.assert_not_called()
        self.assertEqual(result["antigravity_plugins"], {"status": "skipped_by_flag"})
        self.assertEqual(
            result["antigravity"],
            {
                "status": "skipped_by_flag",
                "identity": "unknown",
                "content": "unknown",
                "enabled": None,
            },
        )

    def test_exactly_one_json_listing_subprocess_is_invoked(self):
        calls = []
        result, _ = self._status(calls=calls)
        self.assertEqual(result["antigravity"]["status"], "synchronized")
        self.assertEqual(len(calls), 1)
        argv, kwargs = calls[0]
        self.assertEqual(argv, ["/fake/agy", "plugin", "list", "--json"])
        self.assertEqual(kwargs["timeout"], 30)
        self.assertEqual(kwargs["env"]["HOME"], str(self.home_resolved))

    def test_valid_status_loads_release_manifest_once(self):
        real_load = self.mod._load_manifest
        loaded = []

        def tracking_load(path):
            loaded.append(Path(path))
            return real_load(path)

        with patch.object(self.mod, "_load_manifest", side_effect=tracking_load):
            result, _ = self._status()
        self.assertEqual(result["antigravity"]["status"], "synchronized")
        self.assertEqual(loaded, [self.manifest_path])

    def test_check_status_does_not_mutate_external_inspection_state(self):
        before_home = snapshot_tree(self.home)
        before_repo = snapshot_tree(self.repo)
        result, _ = self._status()
        self.assertEqual(result["antigravity"]["status"], "synchronized")
        self.assertEqual(snapshot_tree(self.home), before_home)
        self.assertEqual(snapshot_tree(self.repo), before_repo)

    def test_same_version_with_different_content_is_out_of_sync(self):
        (self.plugin_dir / "plugin.json").write_text("changed\n", encoding="utf-8")
        result, _ = self._status([self._entry(version="0.1.0")])
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "out_of_sync")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "different")

    def test_version_difference_does_not_establish_foreign_identity(self):
        result, _ = self._status([self._entry(version="0.0.1")])
        semantic = result["antigravity"]
        self.assertEqual(semantic["status"], "synchronized")
        self.assertEqual(semantic["identity"], "verified")
        self.assertEqual(semantic["content"], "matching")
        (self.plugin_dir / "plugin.json").write_text("changed\n", encoding="utf-8")
        result, _ = self._status([self._entry(version="0.0.1")])
        self.assertEqual(result["antigravity"]["status"], "out_of_sync")
        self.assertEqual(result["antigravity"]["identity"], "verified")

    def test_external_administrative_and_persistent_data_are_excluded(self):
        plugins_root = self.home_resolved / ".gemini" / "config" / "plugins"
        (plugins_root / "import_manifest.json").write_text(
            '{"imports": null}\n', encoding="utf-8"
        )
        other_plugin = plugins_root / "other-plugin"
        other_plugin.mkdir()
        (other_plugin / "data.txt").write_text("other\n", encoding="utf-8")
        persistent = self.home_resolved / ".gemini" / "antigravity-cli"
        persistent.mkdir(parents=True)
        (persistent / "persistent.json").write_text("{}\n", encoding="utf-8")
        unrelated = {
            "name": "other-plugin",
            "enabled": True,
            "version": "2.0.0",
            "source": "antigravity",
            "path": str(other_plugin),
            "skills": [],
        }
        result, _ = self._status([unrelated, self._entry()])
        self.assertEqual(result["antigravity"]["status"], "synchronized")
        self.assertEqual(result["antigravity"]["content"], "matching")

    def test_explicit_home_and_environment_correspondence(self):
        with patch.dict(
            os.environ,
            {
                "HOME": "/original/home",
                "GEMINI_HOME": str(self.root / "other-gemini"),
                "XDG_CONFIG_HOME": str(self.root / "other-config"),
                "XDG_DATA_HOME": str(self.root / "other-data"),
                "PATH": os.environ.get("PATH", ""),
            },
            clear=True,
        ):
            result, calls = self._status()
        self.assertEqual(result["antigravity"]["status"], "synchronized")
        self.assertEqual(len(calls), 1)
        subprocess_env = calls[0][1]["env"]
        self.assertEqual(subprocess_env["HOME"], str(self.home_resolved))
        self.assertNotIn("GEMINI_HOME", subprocess_env)
        self.assertFalse(any(key.startswith("XDG_") for key in subprocess_env))

        with patch.dict(
            os.environ,
            {"HOME": str(self.home_resolved), "PATH": os.environ.get("PATH", "")},
            clear=True,
        ):
            result, calls = self._status(explicit_home=False)
        self.assertEqual(result["antigravity"]["status"], "synchronized")
        self.assertEqual(calls[0][1]["env"], None)

        with patch.dict(
            os.environ,
            {
                "HOME": str(self.home_resolved),
                "GEMINI_HOME": str(self.root / "override-gemini"),
                "PATH": os.environ.get("PATH", ""),
            },
            clear=True,
        ):
            result, _ = self._status(explicit_home=False)
        self._assert_unverified(result)
        self.assertIn("GEMINI_HOME", result["antigravity"]["diagnostics"][0])

    def test_strict_local_permission_validation_is_preserved(self):
        (self.plugin_dir / "plugin.json").chmod(0o600)
        result, _ = self._status()
        self.assertEqual(result["antigravity"]["status"], "synchronized")

        (self.release_dir / "plugin.json").chmod(0o600)
        with self.assertRaises(self.mod.ReleaseInvalidError) as ctx:
            self.mod.validate_release(
                self.release_dir, self.manifest_path, expected_commit=self.sha1
            )
        self.assertIn("modified mode: plugin.json", str(ctx.exception))
        result, _ = self._status()
        self.assertEqual(result["antigravity"]["status"], "unverified")
        self.assertEqual(result["antigravity"]["content"], "unverified")


class StatefulAgyAdministration:
    """In-memory fake of the administrative Antigravity plugin commands."""

    def __init__(self, plugin_dir):
        self.plugin_dir = Path(plugin_dir)
        self.calls = []
        self.list_failures = []
        self.install_failures = []
        self.uninstall_failures = []
        self.entries_override = None
        self.enabled = True
        self.after_install = None
        self.after_uninstall = None

    def entry(self, **overrides):
        entry = {
            "name": "superpowers-hybrid",
            "enabled": self.enabled,
            "version": "0.1.0",
            "source": "antigravity",
            "path": str(self.plugin_dir),
            "skills": ["superpowers-hybrid"],
        }
        entry.update(overrides)
        return entry

    def fail_next_list(
        self, *, exit_code=1, stdout="", stderr="list failure", timeout=False
    ):
        self.list_failures.append(
            {
                "exit_code": exit_code,
                "stdout": stdout,
                "stderr": stderr,
                "timeout": timeout,
            }
        )

    def fail_next_install(
        self,
        *,
        exit_code=1,
        stdout="",
        stderr="install failure",
        timeout=False,
        mutate=False,
        after_install=None,
    ):
        self.install_failures.append(
            {
                "exit_code": exit_code,
                "stdout": stdout,
                "stderr": stderr,
                "timeout": timeout,
                "mutate": mutate,
                "after_install": after_install,
            }
        )

    def fail_next_uninstall(
        self,
        *,
        exit_code=1,
        stdout="",
        stderr="uninstall failure",
        timeout=False,
        mutate=False,
        after_uninstall=None,
    ):
        self.uninstall_failures.append(
            {
                "exit_code": exit_code,
                "stdout": stdout,
                "stderr": stderr,
                "timeout": timeout,
                "mutate": mutate,
                "after_uninstall": after_uninstall,
            }
        )

    def _remove_plugin(self):
        if os.path.lexists(self.plugin_dir):
            if self.plugin_dir.is_symlink() or self.plugin_dir.is_file():
                self.plugin_dir.unlink()
            else:
                shutil.rmtree(self.plugin_dir)

    def _copy_install_source(self, source):
        source = Path(source)
        self._remove_plugin()
        self.plugin_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, self.plugin_dir)

    def _current_entries(self):
        if self.entries_override is not None:
            return list(self.entries_override)
        if not os.path.lexists(self.plugin_dir):
            return []
        return [self.entry(enabled=self.enabled)]

    def run(self, argv, **kwargs):
        args = list(argv)
        self.calls.append((args, dict(kwargs)))
        if len(args) >= 2 and args[1:] == ["plugin", "list", "--json"]:
            if self.list_failures:
                failure = self.list_failures.pop(0)
                if failure["timeout"]:
                    raise subprocess.TimeoutExpired(
                        args,
                        kwargs.get("timeout", 30),
                        output=failure["stdout"],
                        stderr=failure["stderr"],
                    )
                return subprocess.CompletedProcess(
                    args,
                    failure["exit_code"],
                    failure["stdout"],
                    failure["stderr"],
                )
            return subprocess.CompletedProcess(
                args, 0, json.dumps(self._current_entries()), ""
            )
        if len(args) >= 4 and args[1:3] == ["plugin", "install"]:
            source = Path(args[3])
            failure = (
                self.install_failures.pop(0)
                if self.install_failures
                else None
            )
            if failure is None:
                self._copy_install_source(source)
                if self.after_install is not None:
                    self.after_install(self)
                return subprocess.CompletedProcess(args, 0, "installed\n", "")
            if failure["mutate"]:
                self._copy_install_source(source)
                hook = failure.get("after_install") or self.after_install
                if hook is not None:
                    hook(self)
            if failure["timeout"]:
                raise subprocess.TimeoutExpired(
                    args,
                    kwargs.get("timeout", 30),
                    output=failure["stdout"],
                    stderr=failure["stderr"],
                )
            return subprocess.CompletedProcess(
                args,
                failure["exit_code"],
                failure["stdout"],
                failure["stderr"],
            )
        if len(args) >= 4 and args[1:3] == ["plugin", "uninstall"]:
            failure = (
                self.uninstall_failures.pop(0)
                if self.uninstall_failures
                else None
            )
            if failure is None:
                self._remove_plugin()
                if self.after_uninstall is not None:
                    self.after_uninstall(self)
                return subprocess.CompletedProcess(args, 0, "uninstalled\n", "")
            if failure["mutate"]:
                self._remove_plugin()
                hook = failure.get("after_uninstall") or self.after_uninstall
                if hook is not None:
                    hook(self)
            if failure["timeout"]:
                raise subprocess.TimeoutExpired(
                    args,
                    kwargs.get("timeout", 30),
                    output=failure["stdout"],
                    stderr=failure["stderr"],
                )
            return subprocess.CompletedProcess(
                args,
                failure["exit_code"],
                failure["stdout"],
                failure["stderr"],
            )
        return subprocess.CompletedProcess(
            args, 2, "", "unexpected administrative command\n"
        )


class SyncAgyTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_installer()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "worker@example.invalid")
        self._git("config", "user.name", "Worker")
        copy_real_release_files(self.repo)
        (self.repo / "README.txt").write_text("v1\n", encoding="utf-8")
        self.sha1 = self._commit_all("initial")
        installed = self.mod.install_all(
            home=self.home, repo_root=self.repo, skip_agy_plugin=True
        )
        self.assertTrue(installed["ok"])
        self.data_root = (
            self.home / ".local" / "share" / "superpowers-hybrid"
        )
        self.release_dir = self.data_root / "releases" / self.sha1
        self.manifest_path = self.data_root / "releases" / f"{self.sha1}.json"
        self.state_path = self.data_root / "state.json"
        self.journal_path = self.data_root / "transaction.json"
        self.current_path = self.data_root / "current"
        self.home_resolved = self.home.resolve()
        self.plugin_dir = (
            self.home_resolved
            / ".gemini"
            / "config"
            / "plugins"
            / "superpowers-hybrid"
        )
        self._copy_release_to(self.plugin_dir)
        self.release_backup = self.root / "release-backup"
        shutil.copytree(self.release_dir, self.release_backup)
        self.manifest_backup = self.manifest_path.read_bytes()
        self.state_backup = self.state_path.read_bytes()
        self.agy = StatefulAgyAdministration(self.plugin_dir)

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def _commit_all(self, message):
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD").strip()

    def _write_and_commit(self, rel, content, message):
        path = self.repo / rel
        path.write_text(content, encoding="utf-8")
        return self._commit_all(message)

    def _copy_release_to(self, destination):
        if os.path.lexists(destination):
            if destination.is_symlink() or destination.is_file():
                destination.unlink()
            else:
                shutil.rmtree(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.release_dir, destination)

    @staticmethod
    def _remove_path(path):
        if not os.path.lexists(path):
            return
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()

    def _restore_release(self):
        self._remove_path(self.release_dir)
        self._remove_path(self.manifest_path)
        self.release_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.release_backup, self.release_dir)
        self.manifest_path.write_bytes(self.manifest_backup)

    def _managed_specs(self):
        targets = self.mod._targets(
            self.home, None, self.home / ".config"
        )
        return self.mod._managed_links(
            targets, data_root=self.data_root, repo_root=self.repo
        )

    def _managed_paths(self):
        return {spec["key"]: Path(spec["path"]) for spec in self._managed_specs()}

    def _relink_managed(self):
        for spec in self._managed_specs():
            path = Path(spec["path"])
            self._remove_path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(spec["expected_target"], path)

    def _reset_environment(self):
        self._restore_release()
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.state_path.write_bytes(self.state_backup)
        self._remove_path(self.current_path)
        self.current_path.symlink_to(f"releases/{self.sha1}")
        self._remove_path(self.journal_path)
        self._relink_managed()
        self._copy_release_to(self.plugin_dir)
        self.agy = StatefulAgyAdministration(self.plugin_dir)

    def _local_snapshot(self):
        return (
            snapshot_tree(self.data_root),
            {
                key: self.mod._inspect_path(path)
                for key, path in self._managed_paths().items()
            },
        )

    def _publish_pending_journal(self):
        other = "1" * 40
        after_bytes = self.mod._serialize_state(
            {
                "schema_version": 1,
                "active_commit": other,
                "previous_commit": self.sha1,
            },
            self.state_path,
        )
        journal = self.mod._build_transaction_journal(
            "upgrade",
            f"releases/{self.sha1}",
            self.state_backup,
            f"releases/{other}",
            after_bytes,
            path=self.journal_path,
        )
        self.mod._publish_transaction_journal(self.data_root, journal)
        return self.journal_path

    def _sync(self, *, agy=None, **kwargs):
        fixture = self.agy if agy is None else agy
        kwargs.setdefault("home", self.home)
        kwargs.setdefault("repo_root", self.repo)
        kwargs.setdefault("agy_bin", "/fake/agy")
        with patch.object(
            self.mod.subprocess, "run", side_effect=fixture.run
        ):
            return self.mod.sync_agy(**kwargs)

    def _run_cli(self, argv, *, agy=None):
        fixture = self.agy if agy is None else agy
        with patch.object(
            self.mod.subprocess, "run", side_effect=fixture.run
        ), patch("sys.stdout", new=io.StringIO()) as out, patch(
            "sys.stderr", new=io.StringIO()
        ) as err:
            code = self.mod.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _assert_required_result_fields(self, result):
        for key in (
            "ok",
            "status",
            "action",
            "reason",
            "active_commit",
            "local_changed",
            "external_mutation_attempted",
            "before",
            "after",
        ):
            self.assertIn(key, result)
        self.assertIn(
            "administrative",
            result,
        )
        self.assertEqual(
            set(result["administrative"].keys()),
            {"initial_listing", "installation", "subsequent_listing"},
        )
        self.assertFalse(result["local_changed"])

    def _assert_local_blocked(self, result, reason):
        self._assert_required_result_fields(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["action"], "none")
        self.assertEqual(result["reason"], reason)
        self.assertIsNone(result["before"])
        self.assertIsNone(result["after"])
        self.assertFalse(result["external_mutation_attempted"])
        self.assertIsNone(result["administrative"]["initial_listing"])
        self.assertIsNone(result["administrative"]["installation"])
        self.assertIsNone(result["administrative"]["subsequent_listing"])
        self.assertEqual(self.agy.calls, [])

    def test_local_preflight_rejects_invalid_transaction_journals(self):
        cases = ("pending", "malformed", "unsafe", "unreadable")
        for case in cases:
            with self.subTest(case=case):
                self._reset_environment()
                if case == "pending":
                    self._publish_pending_journal()
                    expected_reason = "pending_transaction_journal"
                elif case == "malformed":
                    self.journal_path.write_text("{invalid", encoding="utf-8")
                    expected_reason = "invalid_transaction_journal"
                elif case == "unsafe":
                    external = self.root / "external-journal"
                    external.write_text("{}", encoding="utf-8")
                    self.journal_path.symlink_to(external)
                    expected_reason = "invalid_transaction_journal"
                else:
                    expected_reason = "transaction_journal_inspection_error"
                before = self._local_snapshot()
                real_lstat = Path.lstat
                if case == "unreadable":
                    def failing_lstat(path):
                        if path == self.journal_path:
                            raise OSError("simulated journal inspection failure")
                        return real_lstat(path)

                    with patch.object(Path, "lstat", failing_lstat):
                        result = self._sync()
                else:
                    result = self._sync()
                self._assert_local_blocked(result, expected_reason)
                self.assertEqual(self._local_snapshot(), before)
                self.assertIn(
                    result["reason"],
                    {
                        "pending_transaction_journal",
                        "invalid_transaction_journal",
                        "transaction_journal_inspection_error",
                    },
                )

    def test_local_preflight_rejects_missing_corrupt_release_and_manifest(self):
        cases = ("missing_release", "corrupt_release", "invalid_manifest")
        for case in cases:
            with self.subTest(case=case):
                self._reset_environment()
                if case == "missing_release":
                    shutil.rmtree(self.release_dir)
                    self.manifest_path.unlink()
                    expected_reason = "release_unavailable"
                elif case == "corrupt_release":
                    (self.release_dir / "plugin.json").write_text(
                        "corrupt\n", encoding="utf-8"
                    )
                    expected_reason = "release_invalid"
                else:
                    self.manifest_path.write_text(
                        "{invalid", encoding="utf-8"
                    )
                    expected_reason = "release_invalid"
                before = self._local_snapshot()
                result = self._sync()
                self._assert_local_blocked(result, expected_reason)
                self.assertEqual(self._local_snapshot(), before)

    def test_local_preflight_rejects_state_and_current_problems(self):
        other = "2" * 40
        other_state = self.mod._serialize_state(
            {
                "schema_version": 1,
                "active_commit": other,
                "previous_commit": self.sha1,
            },
            self.state_path,
        )
        cases = (
            "missing_state",
            "invalid_state",
            "divergent_state",
            "missing_current",
            "foreign_current",
            "non_symlink_current",
        )
        for case in cases:
            with self.subTest(case=case):
                self._reset_environment()
                if case == "missing_state":
                    self._remove_path(self.state_path)
                    expected_reason = "state_absent"
                elif case == "invalid_state":
                    self.state_path.write_text("{invalid", encoding="utf-8")
                    expected_reason = "state_invalid"
                elif case == "divergent_state":
                    self.state_path.write_bytes(other_state)
                    expected_reason = "state_divergent"
                else:
                    if case == "missing_current":
                        self._remove_path(self.current_path)
                    elif case == "foreign_current":
                        self._remove_path(self.current_path)
                        self.current_path.symlink_to("elsewhere/current")
                    elif case == "non_symlink_current":
                        self._remove_path(self.current_path)
                        self.current_path.write_text("not a link\n", encoding="utf-8")
                    expected_reason = "state_divergent"
                before = self._local_snapshot()
                result = self._sync()
                self._assert_local_blocked(result, expected_reason)
                self.assertEqual(self._local_snapshot(), before)

    def test_local_preflight_rejects_missing_foreign_and_invalid_links(self):
        cases = ("missing", "foreign", "non_symlink", "legacy")
        for case in cases:
            with self.subTest(case=case):
                self._reset_environment()
                spec = self._managed_specs()[0]
                link_path = Path(spec["path"])
                self._remove_path(link_path)
                if case == "foreign":
                    link_path.symlink_to(self.root / "foreign-target")
                elif case == "non_symlink":
                    link_path.write_text("not a link\n", encoding="utf-8")
                elif case == "legacy":
                    link_path.symlink_to(self.repo / spec["rel"])
                before = self._local_snapshot()
                result = self._sync()
                self._assert_local_blocked(result, "managed_links_invalid")
                self.assertEqual(self._local_snapshot(), before)

    def test_sync_uses_active_release_selected_by_rollback(self):
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        upgraded = self.mod.upgrade_all(
            home=self.home, repo_root=self.repo, skip_agy_plugin=True
        )
        self.assertTrue(upgraded["ok"])
        rolled = self.mod.rollback_all(
            home=self.home, repo_root=self.repo, skip_agy_plugin=True
        )
        self.assertTrue(rolled["ok"])
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["active_commit"], self.sha1)
        self.assertNotEqual(sha2, self.sha1)
        self._remove_path(self.home_resolved / ".gemini")
        result = self._sync()
        self._assert_required_result_fields(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "synchronized")
        self.assertEqual(result["action"], "install")
        self.assertEqual(result["active_commit"], self.sha1)
        self.assertEqual(
            result["administrative"]["installation"]["command"][3],
            str(self.release_dir),
        )
        self.assertNotIn(
            str(self.data_root / "releases" / sha2),
            result["administrative"]["installation"]["command"],
        )

    def test_sync_runs_from_release_without_git_or_development_checkout(self):
        release_installer = self.release_dir / "scripts" / "install.py"
        self.assertTrue(release_installer.is_file())
        call_log = self.root / "external-agy-calls.jsonl"
        fake_agy = self.root / "fake-agy-executable"
        fake_agy.write_text(
            f"""#!{sys.executable}
import json, os, shutil, sys
from pathlib import Path
plugin = Path(os.environ["HOME"]) / ".gemini" / "config" / "plugins" / "superpowers-hybrid"
with Path({str(call_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": sys.argv[1:], "home": os.environ.get("HOME")}}) + "\\n")
if sys.argv[1:] == ["plugin", "list", "--json"]:
    if plugin.is_dir():
        print(json.dumps([{{"name": "superpowers-hybrid", "enabled": True, "version": "0.1.0", "source": "antigravity", "path": str(plugin), "skills": ["superpowers-hybrid"]}}]))
    else:
        print("[]")
elif len(sys.argv) == 4 and sys.argv[1:3] == ["plugin", "install"]:
    if plugin.exists():
        shutil.rmtree(plugin)
    plugin.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(sys.argv[3], plugin)
    print("installed")
else:
    sys.exit(3)
""",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)
        self._remove_path(self.home_resolved / ".gemini")
        removed_checkout = self.root / "removed-checkout"
        self.repo.rename(removed_checkout)
        empty_path = self.root / "empty-path"
        empty_path.mkdir()
        env = {
            "HOME": str(self.home_resolved),
            "PATH": str(empty_path),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.run(
            [
                sys.executable,
                str(release_installer),
                "sync-agy",
                "--home",
                str(self.home),
                "--agy-bin",
                str(fake_agy),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"stdout={proc.stdout!r} stderr={proc.stderr!r}",
        )
        self.assertEqual(proc.stderr, "")
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "synchronized")
        self.assertEqual(payload["action"], "install")
        self.assertFalse(payload["local_changed"])
        self.assertFalse(self.repo.exists())
        calls = [
            json.loads(line)
            for line in call_log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(
            [call["argv"][:3] for call in calls],
            [
                ["plugin", "list", "--json"],
                ["plugin", "install", str(self.release_dir)],
                ["plugin", "list", "--json"],
            ],
        )
        self.assertEqual(
            {call["home"] for call in calls}, {str(self.home_resolved)}
        )

    def test_synchronized_plugin_is_noop_with_single_listing(self):
        before_local = self._local_snapshot()
        before_plugin = snapshot_tree(self.plugin_dir)
        result = self._sync()
        self._assert_required_result_fields(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "no_op")
        self.assertEqual(result["action"], "none")
        self.assertIsNone(result["reason"])
        self.assertEqual(result["active_commit"], self.sha1)
        self.assertFalse(result["external_mutation_attempted"])
        self.assertEqual(
            result["before"],
            {
                "status": "synchronized",
                "identity": "verified",
                "content": "matching",
                "enabled": True,
            },
        )
        self.assertIsNone(result["after"])
        self.assertEqual(
            result["administrative"]["initial_listing"],
            {
                "status": "ok",
                "exit_code": 0,
                "command": ["/fake/agy", "plugin", "list", "--json"],
                "stdout": result["administrative"]["initial_listing"]["stdout"],
                "stderr": "",
            },
        )
        self.assertIsNone(result["administrative"]["installation"])
        self.assertIsNone(result["administrative"]["subsequent_listing"])
        self.assertEqual(len(self.agy.calls), 1)
        argv, kwargs = self.agy.calls[0]
        self.assertEqual(argv, ["/fake/agy", "plugin", "list", "--json"])
        self.assertEqual(kwargs["timeout"], 30)
        self.assertEqual(kwargs["env"]["HOME"], str(self.home_resolved))
        self.assertEqual(self._local_snapshot(), before_local)
        self.assertEqual(snapshot_tree(self.plugin_dir), before_plugin)

    def test_absent_plugin_installs_validated_release_then_verifies(self):
        self._remove_path(self.home_resolved / ".gemini")
        before_local = self._local_snapshot()
        result = self._sync()
        self._assert_required_result_fields(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "synchronized")
        self.assertEqual(result["action"], "install")
        self.assertIsNone(result["reason"])
        self.assertEqual(result["active_commit"], self.sha1)
        self.assertTrue(result["external_mutation_attempted"])
        self.assertEqual(
            result["before"],
            {
                "status": "not_installed",
                "identity": "unknown",
                "content": "unknown",
                "enabled": None,
            },
        )
        self.assertEqual(
            result["after"],
            {
                "status": "synchronized",
                "identity": "verified",
                "content": "matching",
                "enabled": True,
            },
        )
        self.assertEqual(
            [call[0][1:] for call in self.agy.calls],
            [
                ["plugin", "list", "--json"],
                ["plugin", "install", str(self.release_dir)],
                ["plugin", "list", "--json"],
            ],
        )
        self.assertEqual(
            [
                result["administrative"][key]["status"]
                for key in (
                    "initial_listing",
                    "installation",
                    "subsequent_listing",
                )
            ],
            ["ok", "ok", "ok"],
        )
        self.assertEqual(
            (self.plugin_dir / "plugin.json").read_bytes(),
            (self.release_dir / "plugin.json").read_bytes(),
        )
        self.assertEqual(self._local_snapshot(), before_local)

    def test_verified_divergent_plugin_is_replaced_then_verified(self):
        (self.plugin_dir / "plugin.json").write_text(
            "changed\n", encoding="utf-8"
        )
        before_local = self._local_snapshot()
        result = self._sync()
        self._assert_required_result_fields(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "synchronized")
        self.assertEqual(result["action"], "replace")
        self.assertTrue(result["external_mutation_attempted"])
        self.assertEqual(result["before"]["status"], "out_of_sync")
        self.assertEqual(result["before"]["identity"], "verified")
        self.assertEqual(result["before"]["content"], "different")
        self.assertIn(
            "modified content: plugin.json",
            result["before"]["diagnostics"],
        )
        self.assertEqual(result["after"]["status"], "synchronized")
        self.assertEqual(
            [call[0][1:3] for call in self.agy.calls],
            [
                ["plugin", "list"],
                ["plugin", "install"],
                ["plugin", "list"],
            ],
        )
        self.assertEqual(self._local_snapshot(), before_local)

    def test_disabled_plugin_is_blocked_without_mutation_or_enable(self):
        cases = ("matching", "different")
        for case in cases:
            with self.subTest(case=case):
                self._reset_environment()
                self.agy.enabled = False
                if case == "different":
                    (self.plugin_dir / "plugin.json").write_text(
                        "changed\n", encoding="utf-8"
                    )
                before_plugin = snapshot_tree(self.plugin_dir)
                before_local = self._local_snapshot()
                result = self._sync()
                self._assert_required_result_fields(result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["action"], "none")
                self.assertEqual(result["reason"], "plugin_disabled")
                self.assertFalse(result["external_mutation_attempted"])
                self.assertEqual(result["before"]["status"], "disabled")
                self.assertEqual(result["before"]["enabled"], False)
                self.assertIsNone(result["after"])
                self.assertEqual(len(self.agy.calls), 1)
                self.assertEqual(self.agy.calls[0][0][1:], ["plugin", "list", "--json"])
                self.assertTrue(self.agy.enabled is False)
                self.assertEqual(snapshot_tree(self.plugin_dir), before_plugin)
                self.assertEqual(self._local_snapshot(), before_local)

    def test_unverified_identity_and_content_block_without_mutation(self):
        for case in ("identity", "content"):
            with self.subTest(case=case):
                self._reset_environment()
                if case == "identity":
                    self.agy.entries_override = [
                        self.agy.entry(source="other")
                    ]
                    expected_identity = "unverified"
                    expected_content = "unknown"
                else:
                    target = self.plugin_dir / "plugin.json"
                    target.unlink()
                    target.symlink_to(self.release_dir / "plugin.json")
                    expected_identity = "verified"
                    expected_content = "unverified"
                before_plugin = snapshot_tree(self.plugin_dir)
                before_local = self._local_snapshot()
                result = self._sync()
                self._assert_required_result_fields(result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["action"], "none")
                self.assertEqual(result["reason"], "plugin_unverified")
                self.assertEqual(result["before"]["status"], "unverified")
                self.assertEqual(result["before"]["identity"], expected_identity)
                self.assertEqual(result["before"]["content"], expected_content)
                self.assertIsNone(result["after"])
                self.assertFalse(result["external_mutation_attempted"])
                self.assertEqual(len(self.agy.calls), 1)
                self.assertEqual(self.agy.calls[0][0][1:], ["plugin", "list", "--json"])
                self.assertEqual(snapshot_tree(self.plugin_dir), before_plugin)
                self.assertEqual(self._local_snapshot(), before_local)

    def test_missing_administrative_executable_reports_unavailable(self):
        before_local = self._local_snapshot()
        with patch.object(self.mod.shutil, "which", return_value=None) as which:
            result = self._sync(agy_bin=None)
        which.assert_called_once_with("agy")
        self._assert_required_result_fields(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["action"], "none")
        self.assertEqual(result["reason"], "antigravity_unavailable")
        self.assertEqual(result["before"]["status"], "unavailable")
        self.assertIsNone(result["after"])
        self.assertFalse(result["external_mutation_attempted"])
        self.assertEqual(
            result["administrative"]["initial_listing"],
            {
                "status": "skipped_missing_agy",
                "command": ["agy", "plugin", "list", "--json"],
            },
        )
        self.assertIsNone(result["administrative"]["installation"])
        self.assertIsNone(result["administrative"]["subsequent_listing"])
        self.assertEqual(self.agy.calls, [])
        self.assertEqual(self._local_snapshot(), before_local)

    def test_explicit_empty_agy_bin_rejected_without_discovery_or_administration(self):
        before_local = self._local_snapshot()
        with patch.object(
            self.mod.shutil,
            "which",
            side_effect=AssertionError("explicit empty must not discover"),
        ) as which:
            result = self._sync(agy_bin="")
        which.assert_not_called()
        self._assert_required_result_fields(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["action"], "none")
        self.assertEqual(result["reason"], "antigravity_listing_failed")
        self.assertEqual(result["before"]["status"], "error")
        self.assertIsNone(result["after"])
        self.assertFalse(result["external_mutation_attempted"])
        initial = result["administrative"]["initial_listing"]
        self.assertEqual(initial["status"], "error")
        self.assertEqual(
            initial["command"], ["", "plugin", "list", "--json"]
        )
        self.assertIn("empty", initial["stderr"].lower())
        self.assertIsNone(result["administrative"]["installation"])
        self.assertIsNone(result["administrative"]["subsequent_listing"])
        self.assertEqual(self.agy.calls, [])
        self.assertEqual(self._local_snapshot(), before_local)

    def test_non_executable_path_agy_still_fails_standalone(self):
        before_local = self._local_snapshot()
        bin_dir = self.root / "isolated-bin-standalone"
        bin_dir.mkdir()
        agy_path = bin_dir / "agy"
        agy_path.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        agy_path.chmod(0o600)
        with patch.dict(os.environ, {"PATH": str(bin_dir)}):
            result = self._sync(agy_bin=None)
        self._assert_required_result_fields(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["action"], "none")
        self.assertEqual(result["reason"], "antigravity_listing_failed")
        self.assertEqual(result["before"]["status"], "error")
        self.assertIsNone(result["after"])
        self.assertFalse(result["external_mutation_attempted"])
        initial = result["administrative"]["initial_listing"]
        self.assertEqual(initial["status"], "error")
        self.assertIn("not executable", initial["error"])
        self.assertEqual(self.agy.calls, [])
        self.assertEqual(self._local_snapshot(), before_local)

    def test_administrative_listing_failure_and_timeout_are_errors(self):
        for case in ("error", "timeout"):
            with self.subTest(case=case):
                self._reset_environment()
                if case == "error":
                    self.agy.fail_next_list(
                        exit_code=3, stdout="list-out", stderr="list-err"
                    )
                    expected_reason = "antigravity_listing_failed"
                else:
                    self.agy.fail_next_list(
                        timeout=True, stdout="partial", stderr="timeout-err"
                    )
                    expected_reason = "antigravity_listing_timeout"
                before_local = self._local_snapshot()
                result = self._sync()
                self._assert_required_result_fields(result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "error")
                self.assertEqual(result["action"], "none")
                self.assertEqual(result["reason"], expected_reason)
                self.assertEqual(result["before"]["status"], "error")
                self.assertEqual(result["before"]["identity"], "unknown")
                self.assertIsNone(result["after"])
                self.assertFalse(result["external_mutation_attempted"])
                self.assertEqual(len(self.agy.calls), 1)
                raw = result["administrative"]["initial_listing"]
                if case == "error":
                    self.assertEqual(raw["status"], "error")
                    self.assertEqual(raw["exit_code"], 3)
                    self.assertEqual(raw["stdout"], "list-out")
                    self.assertEqual(raw["stderr"], "list-err")
                else:
                    self.assertEqual(raw["status"], "error")
                    self.assertTrue(raw["timed_out"])
                    self.assertEqual(raw["timeout_seconds"], 30)
                    self.assertEqual(raw["stdout"], "partial")
                    self.assertEqual(raw["stderr"], "timeout-err")
                self.assertEqual(self._local_snapshot(), before_local)

    def test_successful_install_with_divergent_content_afterward_fails(self):
        self._remove_path(self.home_resolved / ".gemini")

        def diverge(fixture):
            (fixture.plugin_dir / "plugin.json").write_text(
                "divergent\n", encoding="utf-8"
            )

        self.agy.after_install = diverge
        before_local = self._local_snapshot()
        result = self._sync()
        self._assert_required_result_fields(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["action"], "install")
        self.assertEqual(result["reason"], "post_install_out_of_sync")
        self.assertTrue(result["external_mutation_attempted"])
        self.assertEqual(result["before"]["status"], "not_installed")
        self.assertEqual(result["after"]["status"], "out_of_sync")
        self.assertEqual(result["after"]["content"], "different")
        self.assertEqual(
            result["administrative"]["installation"]["status"], "ok"
        )
        self.assertEqual(len(self.agy.calls), 3)
        self.assertEqual(
            sum(1 for call in self.agy.calls if "install" in call[0]),
            1,
        )
        self.assertEqual(self._local_snapshot(), before_local)

    def test_successful_install_with_unverified_result_afterward_fails(self):
        self._remove_path(self.home_resolved / ".gemini")

        def make_unverified(fixture):
            target = fixture.plugin_dir / "plugin.json"
            target.unlink()
            target.symlink_to(self.release_dir / "plugin.json")

        self.agy.after_install = make_unverified
        result = self._sync()
        self._assert_required_result_fields(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["action"], "install")
        self.assertEqual(result["reason"], "post_install_unverified")
        self.assertEqual(result["after"]["status"], "unverified")
        self.assertEqual(len(self.agy.calls), 3)
        self.assertEqual(
            sum(1 for call in self.agy.calls if "install" in call[0]),
            1,
        )

    def test_successful_install_with_absent_or_disabled_result_fails(self):
        for case in ("absent", "disabled"):
            with self.subTest(case=case):
                self._reset_environment()
                self._remove_path(self.home_resolved / ".gemini")
                if case == "absent":
                    def hide(fixture):
                        self._remove_path(fixture.plugin_dir)
                        fixture.entries_override = []

                    expected_reason = "post_install_not_installed"
                    expected_after = "not_installed"
                else:
                    def hide(fixture):
                        fixture.enabled = False

                    expected_reason = "post_install_disabled"
                    expected_after = "disabled"
                self.agy.after_install = hide
                result = self._sync()
                self._assert_required_result_fields(result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "error")
                self.assertEqual(result["action"], "install")
                self.assertEqual(result["reason"], expected_reason)
                self.assertEqual(result["after"]["status"], expected_after)
                self.assertEqual(len(self.agy.calls), 3)

    def test_successful_install_with_failed_post_install_listing_fails(self):
        self._remove_path(self.home_resolved / ".gemini")

        def fail_next_listing(fixture):
            fixture.fail_next_list(
                exit_code=4, stdout="post-out", stderr="post-err"
            )

        self.agy.after_install = fail_next_listing
        result = self._sync()
        self._assert_required_result_fields(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["action"], "install")
        self.assertEqual(result["reason"], "post_install_listing_failed")
        self.assertEqual(result["after"]["status"], "error")
        self.assertEqual(
            result["administrative"]["installation"]["status"], "ok"
        )
        subsequent = result["administrative"]["subsequent_listing"]
        self.assertEqual(subsequent["status"], "error")
        self.assertEqual(subsequent["exit_code"], 4)
        self.assertEqual(subsequent["stdout"], "post-out")
        self.assertEqual(subsequent["stderr"], "post-err")
        self.assertEqual(len(self.agy.calls), 3)

    def test_failed_and_timed_out_install_perform_observational_inspection(self):
        for case in ("error", "timeout"):
            with self.subTest(case=case):
                self._reset_environment()
                self._remove_path(self.home_resolved / ".gemini")
                if case == "error":
                    self.agy.fail_next_install(
                        exit_code=3, stdout="install-out", stderr="install-err"
                    )
                    expected_reason = "installation_failed"
                else:
                    self.agy.fail_next_install(
                        timeout=True, stdout="partial", stderr="slow"
                    )
                    expected_reason = "installation_timeout"
                result = self._sync()
                self._assert_required_result_fields(result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "error")
                self.assertEqual(result["action"], "install")
                self.assertEqual(result["reason"], expected_reason)
                self.assertTrue(result["external_mutation_attempted"])
                self.assertEqual(result["before"]["status"], "not_installed")
                self.assertEqual(result["after"]["status"], "not_installed")
                self.assertEqual(len(self.agy.calls), 3)
                self.assertEqual(
                    [call[0][1:3] for call in self.agy.calls],
                    [
                        ["plugin", "list"],
                        ["plugin", "install"],
                        ["plugin", "list"],
                    ],
                )
                self.assertEqual(
                    result["administrative"]["subsequent_listing"]["status"],
                    "ok",
                )
                installation = result["administrative"]["installation"]
                if case == "error":
                    self.assertEqual(installation["status"], "error")
                    self.assertEqual(installation["exit_code"], 3)
                    self.assertEqual(installation["stdout"], "install-out")
                    self.assertEqual(installation["stderr"], "install-err")
                else:
                    self.assertEqual(installation["status"], "error")
                    self.assertTrue(installation["timed_out"])
                    self.assertEqual(installation["timeout_seconds"], 30)
                    self.assertEqual(installation["stdout"], "partial")
                    self.assertEqual(installation["stderr"], "slow")

    def test_failed_install_with_synchronized_observation_remains_failure(self):
        self._remove_path(self.home_resolved / ".gemini")
        self.agy.fail_next_install(
            exit_code=1,
            stdout="install-out",
            stderr="install-err",
            mutate=True,
        )
        result = self._sync()
        self._assert_required_result_fields(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["action"], "install")
        self.assertEqual(result["reason"], "installation_failed")
        self.assertTrue(result["external_mutation_attempted"])
        self.assertEqual(result["before"]["status"], "not_installed")
        self.assertEqual(result["after"]["status"], "synchronized")
        self.assertEqual(
            result["administrative"]["installation"],
            {
                "status": "error",
                "exit_code": 1,
                "command": [
                    "/fake/agy",
                    "plugin",
                    "install",
                    str(self.release_dir),
                ],
                "stdout": "install-out",
                "stderr": "install-err",
            },
        )
        self.assertEqual(
            result["administrative"]["subsequent_listing"]["status"], "ok"
        )
        self.assertEqual(len(self.agy.calls), 3)
        self.assertNotIn("exit_code", result["after"])
        self.assertNotEqual(
            result["administrative"]["subsequent_listing"], result["after"]
        )

    def test_sync_never_retries_or_reruns_uninstall_enable(self):
        cases = ("no_op", "blocked", "install_failed", "verify_failed")
        for case in cases:
            with self.subTest(case=case):
                self._reset_environment()
                if case == "no_op":
                    expected_verbs = ["list"]
                elif case == "blocked":
                    self.agy.enabled = False
                    expected_verbs = ["list"]
                elif case == "install_failed":
                    self._remove_path(self.home_resolved / ".gemini")
                    self.agy.fail_next_install(exit_code=1)
                    expected_verbs = ["list", "install", "list"]
                else:
                    self._remove_path(self.home_resolved / ".gemini")
                    self.agy.after_install = lambda fixture: (
                        fixture.plugin_dir / "plugin.json"
                    ).write_text("changed\n", encoding="utf-8")
                    expected_verbs = ["list", "install", "list"]
                result = self._sync()
                self._assert_required_result_fields(result)
                verbs = [call[0][2] for call in self.agy.calls]
                self.assertEqual(verbs, expected_verbs)
                self.assertNotIn("uninstall", verbs)
                self.assertNotIn("enable", verbs)
                self.assertLessEqual(len(self.agy.calls), 3)
                self.assertEqual(verbs.count("install") <= 1, True)
                if case in ("install_failed", "verify_failed"):
                    self.assertFalse(result["ok"])
                    self.assertTrue(result["external_mutation_attempted"])
                elif case == "blocked":
                    self.assertFalse(result["ok"])

    def test_raw_administrative_results_and_semantics_are_separate(self):
        self._remove_path(self.home_resolved / ".gemini")
        self.agy.fail_next_install(
            exit_code=3, stdout="install stdout\n", stderr="install stderr\n"
        )
        result = self._sync()
        self._assert_required_result_fields(result)
        self.assertEqual(
            result["administrative"]["initial_listing"],
            {
                "status": "ok",
                "exit_code": 0,
                "command": ["/fake/agy", "plugin", "list", "--json"],
                "stdout": "[]",
                "stderr": "",
            },
        )
        self.assertEqual(
            result["administrative"]["installation"],
            {
                "status": "error",
                "exit_code": 3,
                "command": [
                    "/fake/agy",
                    "plugin",
                    "install",
                    str(self.release_dir),
                ],
                "stdout": "install stdout",
                "stderr": "install stderr",
            },
        )
        self.assertEqual(
            result["administrative"]["subsequent_listing"],
            {
                "status": "ok",
                "exit_code": 0,
                "command": ["/fake/agy", "plugin", "list", "--json"],
                "stdout": "[]",
                "stderr": "",
            },
        )
        for semantic in (result["before"], result["after"]):
            self.assertEqual(
                set(semantic.keys()),
                {"status", "identity", "content", "enabled"},
            )
        self.assertNotIn("exit_code", result["before"])
        self.assertNotIn("stderr", result["after"])
        rendered = json.dumps(result)
        self.assertNotIn('"files":', rendered)
        self.assertNotIn('"manifest"', rendered)

    def test_valid_dry_run_does_not_call_antigravity_or_change_files(self):
        before_home = snapshot_tree(self.home)
        before_repo = snapshot_tree(self.repo)
        result = self._sync(dry_run=True)
        self._assert_required_result_fields(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["action"], "inspect_then_sync_if_required")
        self.assertIsNone(result["reason"])
        self.assertEqual(result["active_commit"], self.sha1)
        self.assertFalse(result["external_mutation_attempted"])
        self.assertIsNone(result["before"])
        self.assertIsNone(result["after"])
        self.assertEqual(result["release"]["commit"], self.sha1)
        self.assertEqual(result["release"]["status"], "valid")
        self.assertTrue(result["release"]["valid"])
        self.assertIsNone(result["administrative"]["initial_listing"])
        self.assertIsNone(result["administrative"]["installation"])
        self.assertIsNone(result["administrative"]["subsequent_listing"])
        self.assertEqual(self.agy.calls, [])
        self.assertEqual(snapshot_tree(self.home), before_home)
        self.assertEqual(snapshot_tree(self.repo), before_repo)
        self.assertNotIn('"files"', json.dumps(result))

    def test_invalid_local_dry_run_fails_without_administrative_calls(self):
        cases = ("journal", "release", "state")
        for case in cases:
            with self.subTest(case=case):
                self._reset_environment()
                if case == "journal":
                    self._publish_pending_journal()
                    expected = "pending_transaction_journal"
                elif case == "release":
                    (self.release_dir / "plugin.json").write_text(
                        "corrupt\n", encoding="utf-8"
                    )
                    expected = "release_invalid"
                else:
                    self._remove_path(self.state_path)
                    expected = "state_absent"
                before_local = self._local_snapshot()
                result = self._sync(dry_run=True)
                self._assert_local_blocked(result, expected)
                self.assertIsNone(result["release"] if case == "journal" else None)
                self.assertEqual(self._local_snapshot(), before_local)

    def test_dry_run_does_not_infer_external_plugin_state(self):
        results = []
        for case in ("synchronized", "absent", "divergent", "disabled"):
            with self.subTest(case=case):
                self._reset_environment()
                if case == "absent":
                    self._remove_path(self.home_resolved / ".gemini")
                elif case == "divergent":
                    (self.plugin_dir / "plugin.json").write_text(
                        "changed\n", encoding="utf-8"
                    )
                elif case == "disabled":
                    self.agy.enabled = False
                result = self._sync(dry_run=True)
                self._assert_required_result_fields(result)
                self.assertTrue(result["ok"])
                self.assertEqual(result["status"], "dry_run")
                self.assertEqual(result["action"], "inspect_then_sync_if_required")
                self.assertIsNone(result["before"])
                self.assertIsNone(result["after"])
                self.assertFalse(result["external_mutation_attempted"])
                self.assertEqual(self.agy.calls, [])
                results.append(
                    {
                        key: result[key]
                        for key in (
                            "ok",
                            "status",
                            "action",
                            "reason",
                            "active_commit",
                            "local_changed",
                            "external_mutation_attempted",
                            "before",
                            "after",
                        )
                    }
                )
        self.assertTrue(all(item == results[0] for item in results))

    def test_cli_accepts_documented_arguments_and_dispatches(self):
        parser = self.mod.build_parser()
        custom_bin = self.root / "parser-bin"
        parsed = parser.parse_args(
            [
                "sync-agy",
                "--home",
                str(self.home),
                "--bin-dir",
                str(custom_bin),
                "--agy-bin",
                "/custom/agy",
                "--dry-run",
            ]
        )
        self.assertEqual(parsed.command, "sync-agy")
        self.assertEqual(parsed.home, self.home)
        self.assertEqual(parsed.bin_dir, custom_bin)
        self.assertEqual(parsed.agy_bin, "/custom/agy")
        self.assertTrue(parsed.dry_run)

        defaults = parser.parse_args(["sync-agy"])
        self.assertIsNone(defaults.home)
        self.assertIsNone(defaults.bin_dir)
        self.assertIsNone(defaults.agy_bin)
        self.assertFalse(defaults.dry_run)

        fake_result = {
            "ok": True,
            "status": "dry_run",
            "action": "inspect_then_sync_if_required",
            "reason": None,
            "active_commit": self.sha1,
            "local_changed": False,
            "external_mutation_attempted": False,
            "before": None,
            "after": None,
        }
        with patch.object(
            self.mod, "sync_agy", return_value=fake_result
        ) as sync, patch("sys.stdout", new=io.StringIO()) as out, patch(
            "sys.stderr", new=io.StringIO()
        ) as err:
            code = self.mod.main(
                [
                    "sync-agy",
                    "--home",
                    str(self.home),
                    "--bin-dir",
                    str(custom_bin),
                    "--agy-bin",
                    "/custom/agy",
                    "--dry-run",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(json.loads(out.getvalue()), fake_result)
        sync.assert_called_once_with(
            home=self.home,
            bin_dir=custom_bin,
            agy_bin="/custom/agy",
            dry_run=True,
        )

    def test_cli_rejects_incompatible_options(self):
        rejected = (
            ("--commit", self.sha1),
            ("--force",),
            ("--init-config",),
            ("--skip-agy",),
            ("--skip-agy-plugin",),
        )
        for option in rejected:
            with self.subTest(option=option):
                with patch.object(
                    self.mod,
                    "sync_agy",
                    side_effect=AssertionError("invalid CLI must not dispatch"),
                ), patch("sys.stdout", new=io.StringIO()), patch(
                    "sys.stderr", new=io.StringIO()
                ) as err:
                    with self.assertRaises(SystemExit) as ctx:
                        self.mod.main(["sync-agy", *option])
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("unrecognized arguments", err.getvalue())

    def test_cli_emits_json_and_exit_codes_for_sync_outcomes(self):
        cases = (
            "no_op",
            "synchronized",
            "blocked",
            "error",
            "unavailable",
            "local_blocked",
        )
        for case in cases:
            with self.subTest(case=case):
                self._reset_environment()
                argv = [
                    "sync-agy",
                    "--home",
                    str(self.home),
                    "--agy-bin",
                    "/fake/agy",
                ]
                if case == "synchronized":
                    self._remove_path(self.home_resolved / ".gemini")
                elif case == "blocked":
                    self.agy.enabled = False
                elif case == "error":
                    self.agy.fail_next_list(exit_code=2)
                elif case == "unavailable":
                    argv = ["sync-agy", "--home", str(self.home)]
                elif case == "local_blocked":
                    self._publish_pending_journal()
                if case == "unavailable":
                    with patch.object(
                        self.mod.shutil, "which", return_value=None
                    ):
                        code, stdout, stderr = self._run_cli(argv)
                else:
                    code, stdout, stderr = self._run_cli(argv)
                expected = {
                    "no_op": (0, "no_op"),
                    "synchronized": (0, "synchronized"),
                    "blocked": (1, "blocked"),
                    "error": (1, "error"),
                    "unavailable": (1, "unavailable"),
                    "local_blocked": (1, "blocked"),
                }[case]
                self.assertEqual(stderr, "")
                self.assertEqual(code, expected[0])
                payload = json.loads(stdout)
                self._assert_required_result_fields(payload)
                self.assertEqual(payload["status"], expected[1])
                self.assertEqual(payload["ok"], expected[0] == 0)

    def test_sync_preserves_explicit_home_custom_bin_and_agy_bin(self):
        custom_home = self.root / "custom-home"
        custom_home.mkdir()
        custom_bin = self.root / "custom-bin"
        installed = self.mod.install_all(
            home=custom_home,
            bin_dir=custom_bin,
            repo_root=self.repo,
            skip_agy_plugin=True,
        )
        self.assertTrue(installed["ok"])
        custom_data = custom_home / ".local" / "share" / "superpowers-hybrid"
        custom_release = custom_data / "releases" / self.sha1
        custom_home_resolved = custom_home.resolve()
        custom_plugin = (
            custom_home_resolved
            / ".gemini"
            / "config"
            / "plugins"
            / "superpowers-hybrid"
        )
        fixture = StatefulAgyAdministration(custom_plugin)
        isolated_data = self.root / "isolated-data"
        isolated_config = self.root / "isolated-config"
        env = {
            "HOME": "/unrelated/home",
            "XDG_DATA_HOME": str(isolated_data),
            "XDG_CONFIG_HOME": str(isolated_config),
        }
        with patch.dict(os.environ, env, clear=True):
            result = self._sync(
                agy=fixture,
                home=custom_home,
                bin_dir=custom_bin,
                agy_bin="/custom/agy",
            )
        self._assert_required_result_fields(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "synchronized")
        self.assertEqual([call[0][0] for call in fixture.calls], [
            "/custom/agy",
            "/custom/agy",
            "/custom/agy",
        ])
        for _, kwargs in fixture.calls:
            submitted = kwargs["env"]
            self.assertEqual(submitted["HOME"], str(custom_home_resolved))
            self.assertFalse(any(key.startswith("XDG_") for key in submitted))
            self.assertNotIn("GEMINI_HOME", submitted)
        self.assertEqual(
            fixture.calls[1][0][1:3], ["plugin", "install"]
        )
        self.assertEqual(
            fixture.calls[1][0][3], str(custom_release)
        )
        self.assertFalse(isolated_data.exists())
        self.assertFalse(isolated_config.exists())

        custom_link = custom_bin / "delegate-cli"
        custom_link.unlink()
        blocked = self._sync(
            agy=fixture,
            home=custom_home,
            bin_dir=custom_bin,
            agy_bin="/custom/agy",
            dry_run=True,
        )
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "managed_links_invalid")

    def test_sync_honors_xdg_data_home_when_no_explicit_home(self):
        xdg_data = self.root / "xdg-data"
        env = {
            "HOME": str(self.home_resolved),
            "XDG_DATA_HOME": str(xdg_data),
            "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
        }
        result = self.mod.sync_agy(
            home=None,
            bin_dir=None,
            env=env,
            repo_root=self.repo,
            agy_bin="/fake/agy",
            dry_run=True,
        )
        self._assert_required_result_fields(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "state_absent")
        self.assertIn(
            str(xdg_data / "superpowers-hybrid" / "state.json"),
            result["error"],
        )
        self.assertEqual(self.agy.calls, [])

    def test_sync_preserves_local_lifecycle_artifacts_across_outcomes(self):
        for case in ("no_op", "install", "replace", "blocked", "error", "dry_run"):
            with self.subTest(case=case):
                self._reset_environment()
                if case == "install":
                    self._remove_path(self.home_resolved / ".gemini")
                elif case == "replace":
                    (self.plugin_dir / "plugin.json").write_text(
                        "changed\n", encoding="utf-8"
                    )
                elif case == "blocked":
                    self.agy.enabled = False
                elif case == "error":
                    self.agy.fail_next_list(exit_code=2)
                before = self._local_snapshot()
                self._sync(dry_run=(case == "dry_run"))
                self.assertEqual(self._local_snapshot(), before)

    def test_uninstall_explicit_skip_and_status_skip_behavior(self):
        uninstalled = self.mod.uninstall_all(
            home=self.home,
            repo_root=self.repo,
            skip_agy_plugin=True,
            agy_bin="/fake/agy",
        )
        self.assertTrue(uninstalled["ok"])
        self.assertEqual(
            uninstalled["antigravity_plugin"]["status"], "skipped_by_flag"
        )
        self.assertEqual(self.agy.calls, [])
        status = self.mod.check_status(
            home=self.home,
            repo_root=self.repo,
            skip_agy_plugin=True,
            agy_bin="/fake/agy",
        )
        self.assertEqual(
            status["antigravity_plugins"], {"status": "skipped_by_flag"}
        )
        self.assertEqual(
            status["antigravity"]["status"], "skipped_by_flag"
        )
        self.assertEqual(self.agy.calls, [])

    def test_sync_loads_validated_manifest_once(self):
        self._remove_path(self.home_resolved / ".gemini")
        real_load = self.mod._load_manifest
        loaded = []

        def tracking_load(path):
            loaded.append(Path(path))
            return real_load(path)

        with patch.object(self.mod, "_load_manifest", side_effect=tracking_load):
            result = self._sync()
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "synchronized")
        self.assertEqual(loaded, [self.manifest_path])

    def test_sync_resolves_executable_once_for_all_administrative_calls(self):
        self._remove_path(self.home_resolved / ".gemini")
        with patch.object(
            self.mod.shutil, "which", return_value="/resolved/agy"
        ) as which:
            result = self._sync(agy_bin=None)
        which.assert_called_once_with("agy")
        self.assertTrue(result["ok"])
        self.assertEqual(
            [call[0][0] for call in self.agy.calls],
            ["/resolved/agy", "/resolved/agy", "/resolved/agy"],
        )

    def test_strict_release_validation_and_shared_routine_skip_contract(self):
        skipped = self._sync(skip_agy_plugin=True)
        self._assert_required_result_fields(skipped)
        self.assertTrue(skipped["ok"])
        self.assertEqual(skipped["status"], "skipped")
        self.assertEqual(skipped["action"], "none")
        self.assertEqual(skipped["reason"], "skipped_by_flag")
        self.assertIsNone(skipped["before"])
        self.assertIsNone(skipped["after"])
        self.assertEqual(self.agy.calls, [])

        (self.release_dir / "plugin.json").chmod(0o600)
        with self.assertRaises(self.mod.ReleaseInvalidError):
            self.mod.validate_release(
                self.release_dir,
                self.manifest_path,
                expected_commit=self.sha1,
            )
        blocked = self._sync()
        self._assert_required_result_fields(blocked)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "release_invalid")
        self.assertEqual(self.agy.calls, [])


class LifecycleAgyIntegrationTests(unittest.TestCase):
    LINK_RELS = {
        "delegate_cli": "bin/delegate-cli",
        "delegate_chain": "bin/delegate-chain",
        "codex_skill": "skills/superpowers-hybrid",
        "claude_skill": "skills/superpowers-hybrid",
        "opencode_skill": "skills/superpowers-hybrid",
        "opencode_reader_agent": "opencode/agents/hybrid-reader.md",
    }

    def setUp(self):
        self._real_run = subprocess.run
        self.mod = load_installer()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "worker@example.invalid")
        self._git("config", "user.name", "Worker")
        copy_real_release_files(self.repo)
        (self.repo / "README.txt").write_text("v1\n", encoding="utf-8")
        self.sha1 = self._commit_all("initial")
        self.data_root = (
            self.home / ".local" / "share" / "superpowers-hybrid"
        )
        self.plugin_dir = (
            self.home.resolve()
            / ".gemini"
            / "config"
            / "plugins"
            / "superpowers-hybrid"
        )
        self.agy = StatefulAgyAdministration(self.plugin_dir)

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def _commit_all(self, message):
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD").strip()

    def _write_and_commit(self, rel, content, message):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return self._commit_all(message)

    @staticmethod
    def _remove_path(path):
        if not os.path.lexists(path):
            return
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()

    def _copy_release_to(self, data_root, commit, destination):
        self._remove_path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(data_root / "releases" / commit, destination)

    def _write_state_file(self, content, *, data_root):
        path = data_root / "state.json"
        text = (
            json.dumps(content, indent=2) + "\n"
            if isinstance(content, dict)
            else content
        )
        path.write_text(text, encoding="utf-8")
        return path

    def _prepare_local_home(self, name, *, plugin="synchronized"):
        home = self.root / name
        home.mkdir()
        result = self.mod.install_all(
            home=home,
            repo_root=self.repo,
            commit=self.sha1,
            skip_agy_plugin=True,
        )
        self.assertTrue(result["ok"])
        data_root = home / ".local" / "share" / "superpowers-hybrid"
        plugin_dir = (
            home.resolve()
            / ".gemini"
            / "config"
            / "plugins"
            / "superpowers-hybrid"
        )
        fixture = StatefulAgyAdministration(plugin_dir)
        if plugin == "synchronized":
            self._copy_release_to(data_root, self.sha1, plugin_dir)
        return home, data_root, plugin_dir, fixture

    def _empty_local_home(self, name):
        home = self.root / name
        home.mkdir()
        fixture = StatefulAgyAdministration(
            home.resolve()
            / ".gemini"
            / "config"
            / "plugins"
            / "superpowers-hybrid"
        )
        return home, fixture

    def _prepare_upgrade_target(self, name, *, materialize=False):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(name)
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        if materialize:
            self.mod.materialize_release(
                repo_root=self.repo, data_root=data_root, commit=sha2
            )
        return home, data_root, plugin_dir, fixture, sha2

    def _managed_specs(self, home):
        targets = self.mod._targets(home, None, home / ".config")
        return self.mod._managed_links(
            targets,
            data_root=home / ".local" / "share" / "superpowers-hybrid",
            repo_root=self.repo,
        )

    def _managed_paths(self, home):
        return {
            spec["key"]: Path(spec["path"])
            for spec in self._managed_specs(home)
        }

    def _local_snapshot(self, home, data_root):
        specs = self._managed_specs(home)
        return (
            snapshot_tree(data_root),
            {
                spec["key"]: self.mod._inspect_path(Path(spec["path"]))
                for spec in specs
            },
        )

    def _admin_runner(self, fixture=None, admin=None):
        fixture = self.agy if fixture is None else fixture

        def runner(argv, **run_kwargs):
            args = list(argv)
            if args and args[0] == "git":
                return self._real_run(argv, **run_kwargs)
            if admin is not None:
                return admin(args, **run_kwargs)
            return fixture.run(args, **run_kwargs)

        return runner

    def _lifecycle(
        self,
        command,
        *,
        agy=None,
        admin=None,
        which=None,
        **kwargs,
    ):
        kwargs.setdefault("home", self.home)
        kwargs.setdefault("repo_root", self.repo)
        kwargs.setdefault("agy_bin", "/fake/agy")
        runner = self._admin_runner(agy, admin)
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(self.mod.subprocess, "run", side_effect=runner)
            )
            if which is not None:
                stack.enter_context(
                    patch.object(
                        self.mod.shutil, "which", side_effect=which
                    )
                )
            return getattr(self.mod, f"{command}_all")(**kwargs)

    def _run_cli(self, argv, *, agy=None, admin=None, which=None):
        runner = self._admin_runner(agy, admin)
        with ExitStack() as stack:
            stack.enter_context(patch.object(self.mod, "REPO_ROOT", self.repo))
            stack.enter_context(
                patch.object(self.mod.subprocess, "run", side_effect=runner)
            )
            if which is not None:
                stack.enter_context(
                    patch.object(
                        self.mod.shutil, "which", side_effect=which
                    )
                )
            out = stack.enter_context(patch("sys.stdout", new=io.StringIO()))
            err = stack.enter_context(patch("sys.stderr", new=io.StringIO()))
            code = self.mod.main(argv)
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def _forbid_admin(args, **kwargs):
        raise AssertionError(
            f"unexpected administrative subprocess: {args!r}"
        )

    def _assert_lifecycle_fields(self, result):
        for key in (
            "ok",
            "local_ok",
            "local_changed",
            "active_commit",
            "antigravity_plugin",
            "antigravity_mutation_attempted",
            "antigravity_skipped",
            "antigravity_optional_absence",
        ):
            self.assertIn(key, result)
        agy = result["antigravity_plugin"]
        for key in (
            "ok",
            "status",
            "action",
            "reason",
            "active_commit",
            "local_changed",
            "external_mutation_attempted",
            "before",
            "after",
            "release",
            "administrative",
        ):
            self.assertIn(key, agy)
        self.assertEqual(
            set(agy["administrative"]),
            {"initial_listing", "installation", "subsequent_listing"},
        )
        self.assertFalse(agy["local_changed"])

    def _assert_uninstall_fields(self, result):
        for key in (
            "ok",
            "local_ok",
            "local_changed",
            "antigravity_plugin",
            "antigravity_mutation_attempted",
            "antigravity_skipped",
            "antigravity_optional_absence",
        ):
            self.assertIn(key, result)
        agy = result["antigravity_plugin"]
        for key in (
            "ok",
            "status",
            "action",
            "reason",
            "active_commit",
            "local_changed",
            "external_mutation_attempted",
            "before",
            "recheck",
            "after",
            "release",
            "administrative",
        ):
            self.assertIn(key, agy)
        self.assertEqual(
            set(agy["administrative"]),
            {
                "initial_listing",
                "recheck_listing",
                "uninstallation",
                "subsequent_listing",
            },
        )
        self.assertFalse(agy["local_changed"])
        self.assertEqual(
            result["antigravity_mutation_attempted"],
            agy["external_mutation_attempted"],
        )

    def _assert_local_uninstalled(self, home, data_root):
        self.assertFalse((data_root / "state.json").exists())
        self.assertFalse(os.path.lexists(data_root / "current"))
        for path in self._managed_paths(home).values():
            self.assertFalse(os.path.lexists(path))
        self.assertTrue((data_root / "releases" / self.sha1).is_dir())
        self.assertTrue(
            (data_root / "releases" / f"{self.sha1}.json").is_file()
        )

    @staticmethod
    def _verbs(fixture):
        return [call[0][2] for call in fixture.calls]

    def _publish_pending_journal(self, data_root, other="1" * 40):
        state_path = data_root / "state.json"
        before = state_path.read_bytes()
        after = self.mod._serialize_state(
            {
                "schema_version": 1,
                "active_commit": other,
                "previous_commit": self.sha1,
            },
            state_path,
        )
        journal = self.mod._build_transaction_journal(
            "upgrade",
            f"releases/{self.sha1}",
            before,
            f"releases/{other}",
            after,
            path=data_root / "transaction.json",
        )
        self.mod._publish_transaction_journal(data_root, journal)
        return data_root / "transaction.json"

    def test_fresh_install_synchronizes_absent_plugin_after_local_completion(self):
        home, fixture = self._empty_local_home("home-fresh")
        data_root = home / ".local" / "share" / "superpowers-hybrid"
        seen = []

        def admin(args, **kwargs):
            seen.append(list(args))
            if len(seen) == 1:
                state = json.loads(
                    (data_root / "state.json").read_text(encoding="utf-8")
                )
                self.assertEqual(state["active_commit"], self.sha1)
                self.assertEqual(
                    os.readlink(data_root / "current"),
                    f"releases/{self.sha1}",
                )
                self.assertFalse((data_root / "transaction.json").exists())
            return fixture.run(args, **kwargs)

        result = self._lifecycle(
            "install", home=home, agy=fixture, admin=admin
        )
        self._assert_lifecycle_fields(result)
        self.assertTrue(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertTrue(result["local_changed"])
        self.assertEqual(result["active_commit"], self.sha1)
        self.assertFalse(result["antigravity_skipped"])
        self.assertFalse(result["antigravity_optional_absence"])
        self.assertTrue(result["antigravity_mutation_attempted"])
        agy = result["antigravity_plugin"]
        self.assertEqual(agy["status"], "synchronized")
        self.assertEqual(agy["action"], "install")
        self.assertEqual(agy["before"]["status"], "not_installed")
        self.assertEqual(agy["after"]["status"], "synchronized")
        self.assertEqual(
            self._verbs(fixture), ["list", "install", "list"]
        )
        self.assertEqual(
            fixture.calls[1][0][3],
            str(data_root / "releases" / self.sha1),
        )
        self.assertEqual(
            (fixture.plugin_dir / "plugin.json").read_bytes(),
            (data_root / "releases" / self.sha1 / "plugin.json").read_bytes(),
        )
        self.assertEqual(len(seen), 3)

    def test_legacy_install_migrates_and_synchronizes(self):
        home, fixture = self._empty_local_home("home-legacy")
        data_root = home / ".local" / "share" / "superpowers-hybrid"
        paths = self._managed_paths(home)
        for key, rel in self.LINK_RELS.items():
            link = paths[key]
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to((self.repo / rel).resolve())
        result = self._lifecycle(
            "install", home=home, agy=fixture
        )
        self._assert_lifecycle_fields(result)
        self.assertTrue(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertTrue(result["local_changed"])
        self.assertEqual(result["active_commit"], self.sha1)
        self.assertEqual(
            json.loads(
                (data_root / "state.json").read_text(encoding="utf-8")
            ),
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": None,
            },
        )
        for key, rel in self.LINK_RELS.items():
            self.assertEqual(
                os.readlink(paths[key]),
                str(data_root / "current" / rel),
            )
        agy = result["antigravity_plugin"]
        self.assertEqual(agy["status"], "synchronized")
        self.assertEqual(agy["action"], "install")
        self.assertEqual(
            agy["administrative"]["installation"]["command"][3],
            str(data_root / "releases" / self.sha1),
        )

    def test_reinstall_active_release_synchronized_is_local_noop(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-reinstall"
        )
        before_local = self._local_snapshot(home, data_root)
        before_state = (data_root / "state.json").read_bytes()
        result = self._lifecycle("install", home=home, agy=fixture)
        self._assert_lifecycle_fields(result)
        self.assertTrue(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertFalse(result["local_changed"])
        self.assertEqual(result["active_commit"], self.sha1)
        self.assertTrue(result["release"]["reused"])
        self.assertEqual(result["state"]["status"], "unchanged")
        agy = result["antigravity_plugin"]
        self.assertTrue(agy["ok"])
        self.assertEqual(agy["status"], "no_op")
        self.assertEqual(agy["action"], "none")
        self.assertEqual(agy["before"]["status"], "synchronized")
        self.assertIsNone(agy["after"])
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(self._verbs(fixture), ["list"])
        self.assertEqual(self._local_snapshot(home, data_root), before_local)
        self.assertEqual((data_root / "state.json").read_bytes(), before_state)

    def test_upgrade_synchronizes_new_release_after_local_completion(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-upgrade"
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        seen = []

        def admin(args, **kwargs):
            if not seen:
                self.assertEqual(
                    json.loads(
                        (data_root / "state.json").read_text(encoding="utf-8")
                    )["active_commit"],
                    sha2,
                )
                self.assertEqual(
                    os.readlink(data_root / "current"), f"releases/{sha2}"
                )
                self.assertFalse((data_root / "transaction.json").exists())
            seen.append(list(args))
            return fixture.run(args, **kwargs)

        result = self._lifecycle(
            "upgrade", home=home, agy=fixture, admin=admin, commit=sha2
        )
        self._assert_lifecycle_fields(result)
        self.assertTrue(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertTrue(result["local_changed"])
        self.assertEqual(result["active_commit"], sha2)
        self.assertEqual(result["state"]["active_commit"], sha2)
        self.assertEqual(result["state"]["previous_commit"], self.sha1)
        self.assertEqual(result["current"]["target"], f"releases/{sha2}")
        self.assertFalse((data_root / "transaction.json").exists())
        agy = result["antigravity_plugin"]
        self.assertEqual(agy["status"], "synchronized")
        self.assertEqual(agy["action"], "replace")
        self.assertEqual(agy["before"]["status"], "out_of_sync")
        self.assertEqual(agy["before"]["identity"], "verified")
        self.assertEqual(agy["after"]["status"], "synchronized")
        self.assertEqual(self._verbs(fixture), ["list", "install", "list"])
        self.assertEqual(
            fixture.calls[1][0][3],
            str(data_root / "releases" / sha2),
        )
        self.assertEqual(
            (plugin_dir / "README.txt").read_text(encoding="utf-8"), "v2\n"
        )
        self.assertEqual(len(seen), 3)

    def test_rollback_synchronizes_restored_release_after_local_completion(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-rollback"
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        upgraded = self._lifecycle(
            "upgrade",
            home=home,
            agy=fixture,
            commit=sha2,
            skip_agy_plugin=True,
        )
        self.assertTrue(upgraded["ok"])
        self._copy_release_to(data_root, sha2, plugin_dir)
        seen = []

        def admin(args, **kwargs):
            if not seen:
                self.assertEqual(
                    json.loads(
                        (data_root / "state.json").read_text(encoding="utf-8")
                    )["active_commit"],
                    self.sha1,
                )
                self.assertEqual(
                    os.readlink(data_root / "current"),
                    f"releases/{self.sha1}",
                )
                self.assertFalse((data_root / "transaction.json").exists())
            seen.append(list(args))
            return fixture.run(args, **kwargs)

        result = self._lifecycle(
            "rollback", home=home, agy=fixture, admin=admin
        )
        self._assert_lifecycle_fields(result)
        self.assertTrue(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertTrue(result["local_changed"])
        self.assertEqual(result["active_commit"], self.sha1)
        self.assertEqual(result["state"]["active_commit"], self.sha1)
        self.assertEqual(result["state"]["previous_commit"], sha2)
        self.assertFalse((data_root / "transaction.json").exists())
        agy = result["antigravity_plugin"]
        self.assertEqual(agy["status"], "synchronized")
        self.assertEqual(agy["action"], "replace")
        self.assertEqual(agy["before"]["status"], "out_of_sync")
        self.assertEqual(agy["after"]["status"], "synchronized")
        self.assertEqual(
            fixture.calls[1][0][3],
            str(data_root / "releases" / self.sha1),
        )
        self.assertEqual(
            (plugin_dir / "README.txt").read_text(encoding="utf-8"), "v1\n"
        )
        self.assertEqual(len(seen), 3)

    def test_upgrade_to_active_release_repairs_plugin_without_local_rewrite(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-upgrade-active"
        )
        (plugin_dir / "plugin.json").write_text(
            "divergent\n", encoding="utf-8"
        )
        before_state = (data_root / "state.json").read_bytes()
        before_current = os.readlink(data_root / "current")
        result = self._lifecycle(
            "upgrade", home=home, agy=fixture, commit=self.sha1
        )
        self._assert_lifecycle_fields(result)
        self.assertTrue(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertFalse(result["local_changed"])
        self.assertTrue(result["no_op"])
        self.assertEqual(result["active_commit"], self.sha1)
        self.assertEqual((data_root / "state.json").read_bytes(), before_state)
        self.assertEqual(os.readlink(data_root / "current"), before_current)
        self.assertEqual(result["state"]["status"], "unchanged")
        agy = result["antigravity_plugin"]
        self.assertEqual(agy["status"], "synchronized")
        self.assertEqual(agy["action"], "replace")
        self.assertEqual(agy["before"]["status"], "out_of_sync")
        self.assertEqual(agy["after"]["status"], "synchronized")

    def test_explicit_rollback_to_active_release_repairs_plugin_without_local_rewrite(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-rollback-active"
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        upgraded = self._lifecycle(
            "upgrade",
            home=home,
            agy=fixture,
            commit=sha2,
            skip_agy_plugin=True,
        )
        self.assertTrue(upgraded["ok"])
        self._remove_path(home.resolve() / ".gemini")
        before_state = (data_root / "state.json").read_bytes()
        before_current = os.readlink(data_root / "current")
        result = self._lifecycle(
            "rollback", home=home, agy=fixture, commit=sha2
        )
        self._assert_lifecycle_fields(result)
        self.assertTrue(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertFalse(result["local_changed"])
        self.assertTrue(result["no_op"])
        self.assertEqual(result["active_commit"], sha2)
        self.assertEqual((data_root / "state.json").read_bytes(), before_state)
        self.assertEqual(os.readlink(data_root / "current"), before_current)
        agy = result["antigravity_plugin"]
        self.assertEqual(agy["status"], "synchronized")
        self.assertEqual(agy["action"], "install")
        self.assertEqual(agy["before"]["status"], "not_installed")
        self.assertEqual(agy["after"]["status"], "synchronized")
        self.assertEqual(
            fixture.calls[1][0][3],
            str(data_root / "releases" / sha2),
        )

    def test_administrative_state_matrix_after_local_completion(self):
        for case in (
            "synchronized",
            "out_of_sync",
            "disabled",
            "unverified_identity",
            "ambiguous_listing",
            "invalid_listing",
        ):
            with self.subTest(case=case):
                home, data_root, plugin_dir, fixture = (
                    self._prepare_local_home(
                        f"home-matrix-{case}", plugin=None
                    )
                )
                plugin_before = snapshot_tree(plugin_dir)
                local_before = self._local_snapshot(home, data_root)
                if case in (
                    "synchronized",
                    "out_of_sync",
                    "disabled",
                ):
                    self._copy_release_to(
                        data_root, self.sha1, plugin_dir
                    )
                    plugin_before = snapshot_tree(plugin_dir)
                if case == "out_of_sync":
                    (plugin_dir / "plugin.json").write_text(
                        "changed\n", encoding="utf-8"
                    )
                    plugin_before = snapshot_tree(plugin_dir)
                elif case == "disabled":
                    fixture.enabled = False
                elif case == "unverified_identity":
                    fixture.entries_override = [
                        fixture.entry(source="other")
                    ]
                elif case == "ambiguous_listing":
                    fixture.entries_override = [
                        fixture.entry(),
                        fixture.entry(),
                    ]
                elif case == "invalid_listing":
                    fixture.fail_next_list(
                        exit_code=0, stdout="{invalid", stderr=""
                    )
                result = self._lifecycle(
                    "install", home=home, agy=fixture
                )
                self._assert_lifecycle_fields(result)
                self.assertTrue(result["local_ok"])
                self.assertFalse(result["local_changed"])
                self.assertEqual(result["active_commit"], self.sha1)
                agy = result["antigravity_plugin"]
                if case == "synchronized":
                    self.assertTrue(result["ok"])
                    self.assertEqual(agy["status"], "no_op")
                    self.assertEqual(agy["action"], "none")
                    self.assertEqual(agy["before"]["status"], "synchronized")
                    self.assertIsNone(agy["after"])
                    self.assertFalse(result["antigravity_mutation_attempted"])
                    self.assertEqual(self._verbs(fixture), ["list"])
                elif case == "out_of_sync":
                    self.assertTrue(result["ok"])
                    self.assertEqual(agy["status"], "synchronized")
                    self.assertEqual(agy["action"], "replace")
                    self.assertEqual(agy["before"]["status"], "out_of_sync")
                    self.assertEqual(agy["before"]["identity"], "verified")
                    self.assertEqual(agy["after"]["status"], "synchronized")
                    self.assertTrue(result["antigravity_mutation_attempted"])
                    self.assertEqual(
                        self._verbs(fixture), ["list", "install", "list"]
                    )
                    self.assertEqual(
                        (plugin_dir / "plugin.json").read_bytes(),
                        (
                            data_root
                            / "releases"
                            / self.sha1
                            / "plugin.json"
                        ).read_bytes(),
                    )
                elif case == "disabled":
                    self.assertFalse(result["ok"])
                    self.assertEqual(agy["status"], "blocked")
                    self.assertEqual(agy["action"], "none")
                    self.assertEqual(agy["reason"], "plugin_disabled")
                    self.assertEqual(agy["before"]["status"], "disabled")
                    self.assertEqual(agy["before"]["enabled"], False)
                    self.assertFalse(result["antigravity_mutation_attempted"])
                    self.assertEqual(self._verbs(fixture), ["list"])
                    self.assertFalse(fixture.enabled)
                    self.assertEqual(
                        snapshot_tree(plugin_dir), plugin_before
                    )
                else:
                    self.assertFalse(result["ok"])
                    self.assertEqual(agy["status"], "blocked")
                    self.assertEqual(agy["action"], "none")
                    self.assertEqual(agy["reason"], "plugin_unverified")
                    self.assertFalse(result["antigravity_mutation_attempted"])
                    self.assertEqual(self._verbs(fixture), ["list"])
                    self.assertEqual(
                        snapshot_tree(plugin_dir), plugin_before
                    )
                self.assertEqual(
                    self._local_snapshot(home, data_root), local_before
                )

    def test_default_absent_executable_is_nonfatal_for_all_lifecycle_commands(self):
        for command in ("install", "upgrade", "rollback"):
            with self.subTest(command=command):
                home, data_root, _plugin, fixture = (
                    self._prepare_local_home(f"home-absent-{command}")
                )
                before_local = self._local_snapshot(home, data_root)
                which_calls = []

                def which(name):
                    which_calls.append(name)
                    return None

                result = self._lifecycle(
                    command,
                    home=home,
                    agy=fixture,
                    agy_bin=None,
                    which=which,
                    admin=self._forbid_admin,
                    commit=self.sha1,
                )
                self._assert_lifecycle_fields(result)
                self.assertTrue(result["ok"])
                self.assertTrue(result["local_ok"])
                self.assertFalse(result["local_changed"])
                self.assertEqual(result["active_commit"], self.sha1)
                self.assertTrue(result["antigravity_optional_absence"])
                self.assertFalse(result["antigravity_mutation_attempted"])
                self.assertFalse(result["antigravity_skipped"])
                agy = result["antigravity_plugin"]
                self.assertFalse(agy["ok"])
                self.assertEqual(agy["status"], "unavailable")
                self.assertEqual(agy["action"], "none")
                self.assertEqual(agy["reason"], "antigravity_unavailable")
                self.assertEqual(agy["before"]["status"], "unavailable")
                self.assertIsNone(agy["after"])
                admin = agy["administrative"]
                self.assertEqual(
                    admin["initial_listing"],
                    {
                        "status": "skipped_missing_agy",
                        "command": ["agy", "plugin", "list", "--json"],
                    },
                )
                self.assertIsNone(admin["installation"])
                self.assertIsNone(admin["subsequent_listing"])
                self.assertEqual(which_calls, ["agy"])
                self.assertEqual(fixture.calls, [])
                self.assertEqual(
                    self._local_snapshot(home, data_root), before_local
                )

    def test_non_executable_path_agy_is_not_positive_absence(self):
        for command in ("install", "upgrade"):
            with self.subTest(command=command):
                home, data_root, _plugin, fixture = (
                    self._prepare_local_home(f"home-nonexec-{command}")
                )
                bin_dir = self.root / f"isolated-bin-nonexec-{command}"
                bin_dir.mkdir()
                (bin_dir / "git").symlink_to(shutil.which("git"))
                agy_path = bin_dir / "agy"
                agy_path.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
                agy_path.chmod(0o600)
                before_local = self._local_snapshot(home, data_root)
                before_state = (data_root / "state.json").read_bytes()
                before_current = os.readlink(data_root / "current")
                with patch.dict(os.environ, {"PATH": str(bin_dir)}):
                    result = self._lifecycle(
                        command,
                        home=home,
                        agy=fixture,
                        agy_bin=None,
                        admin=self._forbid_admin,
                        commit=self.sha1,
                    )
                self._assert_lifecycle_fields(result)
                self.assertFalse(result["ok"])
                self.assertTrue(result["local_ok"])
                self.assertFalse(result["local_changed"])
                self.assertFalse(result["antigravity_optional_absence"])
                self.assertFalse(result["antigravity_mutation_attempted"])
                self.assertEqual(fixture.calls, [])
                agy = result["antigravity_plugin"]
                self.assertFalse(agy["ok"])
                self.assertEqual(agy["status"], "error")
                self.assertEqual(agy["action"], "none")
                self.assertEqual(agy["reason"], "antigravity_listing_failed")
                self.assertEqual(agy["before"]["status"], "error")
                self.assertIsNone(agy["after"])
                initial = agy["administrative"]["initial_listing"]
                self.assertEqual(initial["status"], "error")
                self.assertIn("not executable", initial["error"])
                self.assertEqual(
                    initial["command"], ["agy", "plugin", "list", "--json"]
                )
                self.assertIsNone(agy["administrative"]["installation"])
                self.assertIsNone(agy["administrative"]["subsequent_listing"])
                self.assertEqual((data_root / "state.json").read_bytes(), before_state)
                self.assertEqual(os.readlink(data_root / "current"), before_current)
                self.assertEqual(
                    self._local_snapshot(home, data_root), before_local
                )

    def test_isolated_empty_path_is_positive_absence_without_invocation(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-empty-path-absence"
        )
        bin_dir = self.root / "isolated-bin-empty"
        bin_dir.mkdir()
        (bin_dir / "git").symlink_to(shutil.which("git"))
        before_local = self._local_snapshot(home, data_root)
        with patch.dict(os.environ, {"PATH": str(bin_dir)}):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                agy_bin=None,
                admin=self._forbid_admin,
                commit=self.sha1,
            )
        self._assert_lifecycle_fields(result)
        self.assertTrue(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertFalse(result["local_changed"])
        self.assertTrue(result["antigravity_optional_absence"])
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(fixture.calls, [])
        agy = result["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "unavailable")
        self.assertEqual(agy["reason"], "antigravity_unavailable")
        self.assertEqual(
            agy["administrative"]["initial_listing"],
            {
                "status": "skipped_missing_agy",
                "command": ["agy", "plugin", "list", "--json"],
            },
        )
        self.assertIsNone(agy["administrative"]["installation"])
        self.assertEqual(
            self._local_snapshot(home, data_root), before_local
        )

    def test_explicit_invalid_executable_is_administrative_failure(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-explicit-invalid"
        )
        before_local = self._local_snapshot(home, data_root)
        calls = []

        def admin(args, **kwargs):
            calls.append(list(args))
            raise FileNotFoundError("simulated missing explicit executable")

        result = self._lifecycle(
            "install",
            home=home,
            agy=fixture,
            agy_bin="/explicit/missing/agy",
            admin=admin,
        )
        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertFalse(result["antigravity_optional_absence"])
        self.assertFalse(result["antigravity_mutation_attempted"])
        agy = result["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "error")
        self.assertEqual(agy["action"], "none")
        self.assertEqual(agy["reason"], "antigravity_listing_failed")
        self.assertEqual(agy["before"]["status"], "error")
        self.assertIsNone(agy["after"])
        raw = agy["administrative"]["initial_listing"]
        self.assertEqual(raw["status"], "error")
        self.assertEqual(
            raw["command"], ["/explicit/missing/agy", "plugin", "list", "--json"]
        )
        self.assertIn("simulated missing explicit executable", raw["stderr"])
        self.assertIsNone(agy["administrative"]["installation"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(fixture.calls, [])
        self.assertEqual(self._local_snapshot(home, data_root), before_local)

    def test_explicit_empty_agy_bin_lifecycle_rejected_without_discovery_or_administration(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-explicit-empty"
        )
        before_local = self._local_snapshot(home, data_root)
        which_calls = []

        def which(name):
            which_calls.append(name)
            return "/fake/agy"

        result = self._lifecycle(
            "upgrade",
            home=home,
            agy=fixture,
            agy_bin="",
            which=which,
            commit=self.sha1,
        )
        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertFalse(result["local_changed"])
        self.assertFalse(result["antigravity_optional_absence"])
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(which_calls, [])
        self.assertEqual(fixture.calls, [])
        agy = result["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "error")
        self.assertEqual(agy["action"], "none")
        self.assertEqual(agy["reason"], "antigravity_listing_failed")
        self.assertEqual(agy["before"]["status"], "error")
        self.assertIsNone(agy["after"])
        initial = agy["administrative"]["initial_listing"]
        self.assertEqual(initial["status"], "error")
        self.assertEqual(
            initial["command"], ["", "plugin", "list", "--json"]
        )
        self.assertIn("empty", initial["stderr"].lower())
        self.assertIsNone(agy["administrative"]["installation"])
        self.assertIsNone(agy["administrative"]["subsequent_listing"])
        self.assertEqual(
            self._local_snapshot(home, data_root), before_local
        )

    def test_cli_empty_agy_bin_rejected_without_discovery_or_administration(self):
        for command in ("sync-agy", "install"):
            with self.subTest(command=command):
                home, data_root, _plugin, fixture = self._prepare_local_home(
                    f"home-cli-explicit-empty-{command}"
                )
                before_local = self._local_snapshot(home, data_root)
                which_calls = []

                def which(name):
                    which_calls.append(name)
                    return "/fake/agy"

                argv = [
                    command,
                    "--home",
                    str(home),
                    "--agy-bin",
                    "",
                ]
                code, out, err = self._run_cli(
                    argv, agy=fixture, which=which
                )
                self.assertEqual(err, "")
                self.assertEqual(code, 1)
                payload = json.loads(out)
                self.assertFalse(payload["ok"])
                if command == "sync-agy":
                    self.assertFalse(
                        payload["external_mutation_attempted"]
                    )
                    agy = payload
                else:
                    self.assertFalse(
                        payload["antigravity_optional_absence"]
                    )
                    self.assertFalse(
                        payload["antigravity_mutation_attempted"]
                    )
                    agy = payload["antigravity_plugin"]
                self.assertFalse(agy["ok"])
                self.assertEqual(agy["status"], "error")
                self.assertEqual(agy["action"], "none")
                self.assertEqual(
                    agy["reason"], "antigravity_listing_failed"
                )
                self.assertEqual(agy["before"]["status"], "error")
                self.assertIsNone(agy["after"])
                initial = agy["administrative"]["initial_listing"]
                self.assertEqual(initial["status"], "error")
                self.assertEqual(
                    initial["command"], ["", "plugin", "list", "--json"]
                )
                self.assertIn("empty", initial["stderr"].lower())
                self.assertIsNone(agy["administrative"]["installation"])
                self.assertIsNone(
                    agy["administrative"]["subsequent_listing"]
                )
                self.assertEqual(which_calls, [])
                self.assertEqual(fixture.calls, [])
                if command == "sync-agy":
                    self.assertEqual(
                        self._local_snapshot(home, data_root),
                        before_local,
                    )
                else:
                    self.assertTrue(payload["local_ok"])
                    data = json.loads(
                        (data_root / "state.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    self.assertEqual(data["active_commit"], self.sha1)

    def test_found_but_unstartable_executable_is_not_optional_absence(self):
        for label, error in (
            ("not_found", FileNotFoundError("cannot start")),
            ("permission", PermissionError("permission denied")),
            ("os_error", OSError("exec format error")),
        ):
            with self.subTest(case=label):
                home, data_root, _plugin, fixture = (
                    self._prepare_local_home(f"home-start-{label}")
                )
                before_local = self._local_snapshot(home, data_root)
                admin_calls = []

                def admin(args, **kwargs):
                    admin_calls.append(list(args))
                    raise error

                result = self._lifecycle(
                    "install",
                    home=home,
                    agy=fixture,
                    agy_bin=None,
                    which=lambda name: "/resolved/agy",
                    admin=admin,
                )
                self._assert_lifecycle_fields(result)
                self.assertFalse(result["ok"])
                self.assertTrue(result["local_ok"])
                self.assertFalse(result["antigravity_optional_absence"])
                self.assertFalse(result["antigravity_mutation_attempted"])
                agy = result["antigravity_plugin"]
                self.assertEqual(agy["status"], "error")
                self.assertEqual(agy["reason"], "antigravity_listing_failed")
                self.assertEqual(agy["before"]["status"], "error")
                raw = agy["administrative"]["initial_listing"]
                self.assertEqual(raw["status"], "error")
                self.assertNotEqual(raw["status"], "skipped_missing_agy")
                self.assertEqual(len(admin_calls), 1)
                self.assertEqual(fixture.calls, [])
                self.assertEqual(
                    self._local_snapshot(home, data_root), before_local
                )

    def test_local_failure_blocks_all_administrative_calls(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-local-fail"
        )
        before_local = self._local_snapshot(home, data_root)
        self._write_and_commit("README.txt", "v2\n", "second")
        with self.assertRaisesRegex(self.mod.ReleaseError, "active"):
            self._lifecycle(
                "install",
                home=home,
                agy=fixture,
                admin=self._forbid_admin,
            )
        self.assertEqual(fixture.calls, [])
        self.assertEqual(self._local_snapshot(home, data_root), before_local)

        home2, data_root2, _plugin2, fixture2 = self._prepare_local_home(
            "home-local-fail-upgrade"
        )
        (data_root2 / "state.json").write_text("{invalid\n", encoding="utf-8")
        before2 = self._local_snapshot(home2, data_root2)
        result = self._lifecycle(
            "upgrade",
            home=home2,
            agy=fixture2,
            admin=self._forbid_admin,
            commit=self.sha1,
        )
        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertFalse(result["local_changed"])
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertFalse(result["antigravity_skipped"])
        self.assertFalse(result["antigravity_optional_absence"])
        self.assertEqual(result["antigravity_plugin"]["status"], "not_attempted")
        self.assertEqual(result["antigravity_plugin"]["reason"], "local_failure")
        self.assertIsNone(
            result["antigravity_plugin"]["administrative"]["initial_listing"]
        )
        self.assertEqual(fixture2.calls, [])
        self.assertEqual(
            self._local_snapshot(home2, data_root2), before2
        )

    def test_pending_and_invalid_journal_block_all_commands_without_administrative_calls(self):
        for journal_case in ("pending", "invalid"):
            for command in ("install", "upgrade", "rollback"):
                with self.subTest(journal=journal_case, command=command):
                    home, data_root, _plugin, fixture = (
                        self._prepare_local_home(
                            f"home-journal-{journal_case}-{command}"
                        )
                    )
                    journal_path = data_root / "transaction.json"
                    if journal_case == "pending":
                        self._publish_pending_journal(data_root)
                    else:
                        journal_path.write_text(
                            "{invalid\n", encoding="utf-8"
                        )
                    before = self._local_snapshot(home, data_root)
                    result = self._lifecycle(
                        command,
                        home=home,
                        agy=fixture,
                        admin=self._forbid_admin,
                        commit=self.sha1,
                    )
                    self._assert_lifecycle_fields(result)
                    self.assertFalse(result["ok"])
                    self.assertFalse(result["local_ok"])
                    self.assertFalse(result["local_changed"])
                    self.assertTrue(result["transaction"]["blocked"])
                    self.assertEqual(
                        result["antigravity_plugin"]["status"],
                        "not_attempted",
                    )
                    self.assertEqual(
                        result["antigravity_plugin"]["reason"],
                        "local_failure",
                    )
                    self.assertFalse(
                        result["antigravity_mutation_attempted"]
                    )
                    self.assertEqual(fixture.calls, [])
                    self.assertEqual(
                        self._local_snapshot(home, data_root), before
                    )

    def test_administrative_error_after_local_success_preserves_local_history(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-admin-error"
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        plugin_before = snapshot_tree(plugin_dir)
        fixture.fail_next_list(
            exit_code=3, stdout="list-out", stderr="list-err"
        )
        result = self._lifecycle(
            "upgrade", home=home, agy=fixture, commit=sha2
        )
        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertTrue(result["local_changed"])
        self.assertEqual(result["active_commit"], sha2)
        self.assertEqual(
            json.loads(
                (data_root / "state.json").read_text(encoding="utf-8")
            ),
            {
                "schema_version": 1,
                "active_commit": sha2,
                "previous_commit": self.sha1,
            },
        )
        self.assertEqual(
            os.readlink(data_root / "current"), f"releases/{sha2}"
        )
        self.assertFalse((data_root / "transaction.json").exists())
        self.assertTrue((data_root / "releases" / sha2).is_dir())
        self.assertTrue(
            (data_root / "releases" / f"{sha2}.json").is_file()
        )
        self.assertFalse(result["antigravity_mutation_attempted"])
        agy = result["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "error")
        self.assertEqual(agy["action"], "none")
        self.assertEqual(agy["reason"], "antigravity_listing_failed")
        raw = agy["administrative"]["initial_listing"]
        self.assertEqual(raw["status"], "error")
        self.assertEqual(raw["exit_code"], 3)
        self.assertEqual(raw["stdout"], "list-out")
        self.assertEqual(raw["stderr"], "list-err")
        self.assertIsNone(agy["administrative"]["installation"])
        self.assertEqual(self._verbs(fixture), ["list"])
        self.assertEqual(snapshot_tree(plugin_dir), plugin_before)

    def test_administrative_timeout_after_local_success_preserves_local_history(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-admin-timeout", plugin=None
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        fixture.fail_next_install(
            timeout=True, stdout="partial", stderr="slow"
        )
        result = self._lifecycle(
            "upgrade", home=home, agy=fixture, commit=sha2
        )
        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertTrue(result["local_changed"])
        self.assertEqual(result["active_commit"], sha2)
        self.assertTrue(result["antigravity_mutation_attempted"])
        self.assertEqual(
            json.loads(
                (data_root / "state.json").read_text(encoding="utf-8")
            ),
            {
                "schema_version": 1,
                "active_commit": sha2,
                "previous_commit": self.sha1,
            },
        )
        self.assertEqual(
            os.readlink(data_root / "current"), f"releases/{sha2}"
        )
        self.assertFalse((data_root / "transaction.json").exists())
        agy = result["antigravity_plugin"]
        self.assertEqual(agy["status"], "error")
        self.assertEqual(agy["action"], "install")
        self.assertEqual(agy["reason"], "installation_timeout")
        installation = agy["administrative"]["installation"]
        self.assertTrue(installation["timed_out"])
        self.assertEqual(installation["timeout_seconds"], 30)
        self.assertEqual(installation["stdout"], "partial")
        self.assertEqual(installation["stderr"], "slow")
        self.assertEqual(agy["after"]["status"], "not_installed")
        self.assertEqual(self._verbs(fixture), ["list", "install", "list"])

    def test_partial_install_failure_with_synchronized_observation_remains_failure(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-partial-install"
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        fixture.fail_next_install(
            exit_code=1,
            stdout="install-out",
            stderr="install-err",
            mutate=True,
        )
        result = self._lifecycle(
            "upgrade", home=home, agy=fixture, commit=sha2
        )
        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertEqual(result["active_commit"], sha2)
        agy = result["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "error")
        self.assertEqual(agy["action"], "replace")
        self.assertEqual(agy["reason"], "installation_failed")
        self.assertEqual(agy["before"]["status"], "out_of_sync")
        self.assertEqual(agy["after"]["status"], "synchronized")
        raw = agy["administrative"]["installation"]
        self.assertEqual(raw["status"], "error")
        self.assertEqual(raw["exit_code"], 1)
        self.assertEqual(raw["stdout"], "install-out")
        self.assertEqual(raw["stderr"], "install-err")
        self.assertEqual(
            agy["administrative"]["subsequent_listing"]["status"], "ok"
        )
        self.assertEqual(self._verbs(fixture), ["list", "install", "list"])
        self.assertEqual(self._verbs(fixture).count("install"), 1)
        self.assertNotIn("uninstall", self._verbs(fixture))
        self.assertNotIn("enable", self._verbs(fixture))
        self.assertEqual(
            json.loads(
                (data_root / "state.json").read_text(encoding="utf-8")
            )["active_commit"],
            sha2,
        )
        self.assertEqual(
            os.readlink(data_root / "current"), f"releases/{sha2}"
        )
        self.assertFalse((data_root / "transaction.json").exists())

    def test_successful_install_with_divergent_content_afterward_fails(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-post-divergent", plugin=None
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")

        def diverge(fixture):
            (fixture.plugin_dir / "plugin.json").write_text(
                "divergent\n", encoding="utf-8"
            )

        fixture.after_install = diverge
        result = self._lifecycle(
            "upgrade", home=home, agy=fixture, commit=sha2
        )
        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertEqual(result["active_commit"], sha2)
        agy = result["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "error")
        self.assertEqual(agy["action"], "install")
        self.assertEqual(agy["reason"], "post_install_out_of_sync")
        self.assertEqual(agy["before"]["status"], "not_installed")
        self.assertEqual(agy["after"]["status"], "out_of_sync")
        self.assertEqual(agy["after"]["content"], "different")
        self.assertEqual(
            agy["administrative"]["installation"]["status"], "ok"
        )
        self.assertEqual(
            agy["administrative"]["subsequent_listing"]["status"], "ok"
        )
        self.assertEqual(self._verbs(fixture), ["list", "install", "list"])
        self.assertEqual(
            json.loads(
                (data_root / "state.json").read_text(encoding="utf-8")
            )["active_commit"],
            sha2,
        )
        self.assertFalse((data_root / "transaction.json").exists())

    def test_repeat_upgrade_and_install_repair_previous_administrative_failure(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-repeat-upgrade", plugin=None
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        fixture.fail_next_install(exit_code=1)
        failed = self._lifecycle(
            "upgrade", home=home, agy=fixture, commit=sha2
        )
        self.assertFalse(failed["ok"])
        self.assertTrue(failed["local_ok"])
        self.assertEqual(failed["active_commit"], sha2)
        state_after_failure = (data_root / "state.json").read_bytes()
        self.assertEqual(self._verbs(fixture), ["list", "install", "list"])
        repaired = self._lifecycle(
            "upgrade", home=home, agy=fixture, commit=sha2
        )
        self._assert_lifecycle_fields(repaired)
        self.assertTrue(repaired["ok"])
        self.assertTrue(repaired["local_ok"])
        self.assertFalse(repaired["local_changed"])
        self.assertTrue(repaired["no_op"])
        self.assertEqual(repaired["active_commit"], sha2)
        self.assertEqual(
            (data_root / "state.json").read_bytes(), state_after_failure
        )
        self.assertEqual(
            json.loads(state_after_failure.decode("utf-8")),
            {
                "schema_version": 1,
                "active_commit": sha2,
                "previous_commit": self.sha1,
            },
        )
        self.assertEqual(
            repaired["antigravity_plugin"]["status"], "synchronized"
        )
        self.assertEqual(
            (plugin_dir / "README.txt").read_text(encoding="utf-8"), "v2\n"
        )
        self.assertFalse((data_root / "transaction.json").exists())

        home2, data_root2, plugin_dir2, fixture2 = (
            self._prepare_local_home("home-repeat-install", plugin=None)
        )
        fixture2.fail_next_install(exit_code=1)
        failed_install = self._lifecycle(
            "install", home=home2, agy=fixture2, commit=self.sha1
        )
        self.assertFalse(failed_install["ok"])
        self.assertTrue(failed_install["local_ok"])
        self.assertFalse(failed_install["local_changed"])
        state2_after_failure = (data_root2 / "state.json").read_bytes()
        repaired_install = self._lifecycle(
            "install", home=home2, agy=fixture2, commit=self.sha1
        )
        self._assert_lifecycle_fields(repaired_install)
        self.assertTrue(repaired_install["ok"])
        self.assertTrue(repaired_install["local_ok"])
        self.assertFalse(repaired_install["local_changed"])
        self.assertEqual(repaired_install["active_commit"], self.sha1)
        self.assertTrue(repaired_install["release"]["reused"])
        self.assertEqual(repaired_install["state"]["status"], "unchanged")
        self.assertEqual(
            (data_root2 / "state.json").read_bytes(), state2_after_failure
        )
        self.assertEqual(
            json.loads(state2_after_failure.decode("utf-8")),
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": None,
            },
        )
        self.assertEqual(
            repaired_install["antigravity_plugin"]["status"],
            "synchronized",
        )
        self.assertEqual(
            (plugin_dir2 / "plugin.json").read_bytes(),
            (
                data_root2 / "releases" / self.sha1 / "plugin.json"
            ).read_bytes(),
        )

    def test_local_noop_with_divergent_then_synchronized_plugin(self):
        for command in ("upgrade", "install"):
            with self.subTest(command=command):
                home, data_root, plugin_dir, fixture = (
                    self._prepare_local_home(
                        f"home-noop-plugin-{command}"
                    )
                )
                (plugin_dir / "plugin.json").write_text(
                    "divergent\n", encoding="utf-8"
                )
                before_state = (data_root / "state.json").read_bytes()
                before_current = os.readlink(data_root / "current")
                first = self._lifecycle(
                    command, home=home, agy=fixture, commit=self.sha1
                )
                self._assert_lifecycle_fields(first)
                self.assertTrue(first["ok"])
                self.assertTrue(first["local_ok"])
                self.assertFalse(first["local_changed"])
                self.assertEqual(first["active_commit"], self.sha1)
                if command == "upgrade":
                    self.assertTrue(first["no_op"])
                self.assertEqual(
                    (data_root / "state.json").read_bytes(), before_state
                )
                self.assertEqual(
                    os.readlink(data_root / "current"), before_current
                )
                agy = first["antigravity_plugin"]
                self.assertEqual(agy["status"], "synchronized")
                self.assertEqual(agy["action"], "replace")
                self.assertEqual(agy["before"]["status"], "out_of_sync")
                self.assertEqual(agy["before"]["identity"], "verified")
                self.assertEqual(agy["after"]["status"], "synchronized")
                self.assertEqual(
                    self._verbs(fixture), ["list", "install", "list"]
                )
                fixture.calls.clear()
                second = self._lifecycle(
                    command, home=home, agy=fixture, commit=self.sha1
                )
                self._assert_lifecycle_fields(second)
                self.assertTrue(second["ok"])
                self.assertFalse(second["local_changed"])
                self.assertEqual(
                    (data_root / "state.json").read_bytes(), before_state
                )
                self.assertEqual(
                    os.readlink(data_root / "current"), before_current
                )
                agy2 = second["antigravity_plugin"]
                self.assertEqual(agy2["status"], "no_op")
                self.assertEqual(agy2["action"], "none")
                self.assertEqual(agy2["before"]["status"], "synchronized")
                self.assertIsNone(agy2["after"])
                self.assertEqual(self._verbs(fixture), ["list"])
                self.assertFalse(second["antigravity_mutation_attempted"])

    def test_standalone_sync_agy_repairs_after_lifecycle_administrative_failure(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-standalone-repair", plugin=None
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        fixture.fail_next_install(exit_code=1)
        failed = self._lifecycle(
            "upgrade", home=home, agy=fixture, commit=sha2
        )
        self.assertFalse(failed["ok"])
        self.assertTrue(failed["local_ok"])
        self.assertEqual(failed["active_commit"], sha2)
        self.assertEqual(self._verbs(fixture), ["list", "install", "list"])
        self.assertEqual(self._verbs(fixture).count("install"), 1)
        before_local = self._local_snapshot(home, data_root)
        self.assertFalse(os.path.lexists(plugin_dir))
        runner = self._admin_runner(fixture)
        with patch.object(self.mod.subprocess, "run", side_effect=runner):
            repaired = self.mod.sync_agy(
                home=home,
                repo_root=self.repo,
                agy_bin="/fake/agy",
            )
        self.assertTrue(repaired["ok"])
        self.assertEqual(repaired["status"], "synchronized")
        self.assertEqual(repaired["action"], "install")
        self.assertEqual(repaired["active_commit"], sha2)
        self.assertEqual(repaired["after"]["status"], "synchronized")
        self.assertEqual(
            self._verbs(fixture), ["list", "install", "list", "list", "install", "list"]
        )
        self.assertEqual(self._local_snapshot(home, data_root), before_local)
        self.assertEqual(
            (plugin_dir / "README.txt").read_text(encoding="utf-8"), "v2\n"
        )
        self.assertEqual(
            json.loads(
                (data_root / "state.json").read_text(encoding="utf-8")
            )["active_commit"],
            sha2,
        )

    def test_explicit_skip_for_all_three_commands_never_invokes_antigravity(self):
        home, fixture = self._empty_local_home("home-skip")
        installed = self._lifecycle(
            "install",
            home=home,
            agy=fixture,
            skip_agy_plugin=True,
            admin=self._forbid_admin,
        )
        self._assert_lifecycle_fields(installed)
        self.assertTrue(installed["ok"])
        self.assertTrue(installed["local_ok"])
        self.assertTrue(installed["local_changed"])
        self.assertEqual(installed["active_commit"], self.sha1)
        self.assertTrue(installed["antigravity_skipped"])
        self.assertFalse(installed["antigravity_mutation_attempted"])
        self.assertEqual(installed["antigravity_plugin"]["status"], "skipped_by_flag")
        self.assertEqual(
            installed["antigravity_plugin"]["reason"], "skipped_by_flag"
        )
        self.assertEqual(installed["antigravity_plugin"]["action"], "none")
        self.assertEqual(installed["antigravity_plugin"]["active_commit"], self.sha1)
        self.assertEqual(
            installed["antigravity_plugin"]["administrative"],
            {
                "initial_listing": None,
                "installation": None,
                "subsequent_listing": None,
            },
        )
        self.assertFalse(installed["antigravity_plugin"]["local_changed"])
        self.assertFalse(
            installed["antigravity_plugin"]["external_mutation_attempted"]
        )
        self.assertIsNone(installed["antigravity_plugin"]["before"])
        self.assertIsNone(installed["antigravity_plugin"]["after"])
        self.assertIsNone(installed["antigravity_plugin"]["release"])
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        upgraded = self._lifecycle(
            "upgrade",
            home=home,
            agy=fixture,
            commit=sha2,
            skip_agy_plugin=True,
            admin=self._forbid_admin,
        )
        self._assert_lifecycle_fields(upgraded)
        self.assertTrue(upgraded["ok"])
        self.assertTrue(upgraded["local_ok"])
        self.assertTrue(upgraded["local_changed"])
        self.assertEqual(upgraded["active_commit"], sha2)
        self.assertTrue(upgraded["antigravity_skipped"])
        self.assertEqual(upgraded["antigravity_plugin"]["status"], "skipped_by_flag")
        self.assertEqual(
            upgraded["antigravity_plugin"]["reason"], "skipped_by_flag"
        )
        self.assertEqual(upgraded["antigravity_plugin"]["action"], "none")
        self.assertEqual(upgraded["antigravity_plugin"]["active_commit"], sha2)
        self.assertEqual(
            upgraded["antigravity_plugin"]["administrative"],
            {
                "initial_listing": None,
                "installation": None,
                "subsequent_listing": None,
            },
        )
        rolled = self._lifecycle(
            "rollback",
            home=home,
            agy=fixture,
            skip_agy_plugin=True,
            admin=self._forbid_admin,
        )
        self._assert_lifecycle_fields(rolled)
        self.assertTrue(rolled["ok"])
        self.assertTrue(rolled["local_ok"])
        self.assertTrue(rolled["local_changed"])
        self.assertEqual(rolled["active_commit"], self.sha1)
        self.assertTrue(rolled["antigravity_skipped"])
        self.assertEqual(rolled["antigravity_plugin"]["status"], "skipped_by_flag")
        self.assertEqual(
            rolled["antigravity_plugin"]["reason"], "skipped_by_flag"
        )
        self.assertEqual(rolled["antigravity_plugin"]["action"], "none")
        self.assertEqual(rolled["antigravity_plugin"]["active_commit"], self.sha1)
        self.assertEqual(
            rolled["antigravity_plugin"]["administrative"],
            {
                "initial_listing": None,
                "installation": None,
                "subsequent_listing": None,
            },
        )
        self.assertEqual(fixture.calls, [])

        parser = self.mod.build_parser()
        for command in ("install", "upgrade", "rollback"):
            for flag in ("--skip-agy", "--skip-agy-plugin"):
                with self.subTest(command=command, flag=flag):
                    args = parser.parse_args([command, flag])
                    self.assertTrue(args.skip_agy_plugin)

    def test_dry_run_for_all_three_commands_reports_intent_only(self):
        fresh_home, fresh_fixture = self._empty_local_home("home-dry-install")
        before_fresh = snapshot_tree(fresh_home)
        install_preview = self._lifecycle(
            "install",
            home=fresh_home,
            agy=fresh_fixture,
            dry_run=True,
            admin=self._forbid_admin,
        )
        self._assert_lifecycle_fields(install_preview)
        self.assertTrue(install_preview["ok"])
        self.assertTrue(install_preview["local_ok"])
        self.assertFalse(install_preview["local_changed"])
        self.assertIsNone(install_preview["active_commit"])
        install_agy = install_preview["antigravity_plugin"]
        self.assertTrue(install_agy["ok"])
        self.assertEqual(install_agy["status"], "dry_run")
        self.assertEqual(
            install_agy["action"], "inspect_then_sync_if_required"
        )
        self.assertIsNone(install_agy["active_commit"])
        self.assertIsNone(install_agy["before"])
        self.assertIsNone(install_agy["after"])
        self.assertIsNone(install_agy["release"])
        self.assertFalse(install_preview["antigravity_mutation_attempted"])
        self.assertEqual(
            install_agy["administrative"],
            {
                "initial_listing": None,
                "installation": None,
                "subsequent_listing": None,
            },
        )
        self.assertEqual(snapshot_tree(fresh_home), before_fresh)
        self.assertEqual(fresh_fixture.calls, [])

        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-dry-upgrade"
        )
        before_upgrade = self._local_snapshot(home, data_root)
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        upgrade_preview = self._lifecycle(
            "upgrade",
            home=home,
            agy=fixture,
            commit=sha2,
            dry_run=True,
            admin=self._forbid_admin,
        )
        self._assert_lifecycle_fields(upgrade_preview)
        self.assertTrue(upgrade_preview["ok"])
        self.assertTrue(upgrade_preview["local_ok"])
        self.assertFalse(upgrade_preview["local_changed"])
        self.assertEqual(upgrade_preview["active_commit"], self.sha1)
        upgrade_agy = upgrade_preview["antigravity_plugin"]
        self.assertTrue(upgrade_agy["ok"])
        self.assertEqual(upgrade_agy["status"], "dry_run")
        self.assertEqual(upgrade_agy["active_commit"], self.sha1)
        self.assertNotEqual(upgrade_preview["active_commit"], sha2)
        self.assertIsNone(upgrade_agy["release"])
        self.assertIsNone(upgrade_agy["before"])
        self.assertIsNone(upgrade_agy["after"])
        self.assertFalse(upgrade_preview["antigravity_mutation_attempted"])
        self.assertEqual(self._local_snapshot(home, data_root), before_upgrade)
        self.assertFalse((data_root / "releases" / sha2).exists())
        self.assertEqual(fixture.calls, [])

        home2, data_root2, _plugin2, fixture2 = self._prepare_local_home(
            "home-dry-rollback"
        )
        upgraded = self._lifecycle(
            "upgrade",
            home=home2,
            agy=fixture2,
            commit=sha2,
            skip_agy_plugin=True,
        )
        self.assertTrue(upgraded["ok"])
        before_rollback = self._local_snapshot(home2, data_root2)
        rollback_preview = self._lifecycle(
            "rollback",
            home=home2,
            agy=fixture2,
            dry_run=True,
            admin=self._forbid_admin,
        )
        self._assert_lifecycle_fields(rollback_preview)
        self.assertTrue(rollback_preview["ok"])
        self.assertTrue(rollback_preview["local_ok"])
        self.assertFalse(rollback_preview["local_changed"])
        self.assertEqual(rollback_preview["active_commit"], sha2)
        rollback_agy = rollback_preview["antigravity_plugin"]
        self.assertTrue(rollback_agy["ok"])
        self.assertEqual(rollback_agy["status"], "dry_run")
        self.assertEqual(rollback_agy["active_commit"], sha2)
        self.assertNotEqual(rollback_preview["active_commit"], self.sha1)
        self.assertIsNone(rollback_agy["release"])
        self.assertIsNone(rollback_agy["after"])
        self.assertFalse(rollback_preview["antigravity_mutation_attempted"])
        self.assertEqual(
            self._local_snapshot(home2, data_root2), before_rollback
        )
        self.assertEqual(fixture2.calls, [])

    def test_dry_run_combined_with_skip_prefers_explicit_skip(self):
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        cases = []
        fresh_home = self.root / "home-dry-skip-install"
        fresh_home.mkdir()
        cases.append(("install", fresh_home, None, None))
        upgrade_home, upgrade_data, _p, _f = self._prepare_local_home(
            "home-dry-skip-upgrade"
        )
        cases.append(("upgrade", upgrade_home, self.sha1, upgrade_data))
        rollback_home, rollback_data, _p2, _f2 = self._prepare_local_home(
            "home-dry-skip-rollback"
        )
        pre = self._lifecycle(
            "upgrade",
            home=rollback_home,
            agy=_f2,
            commit=sha2,
            skip_agy_plugin=True,
        )
        self.assertTrue(pre["ok"])
        cases.append(("rollback", rollback_home, sha2, rollback_data))
        for command, home, expected_active, data_root in cases:
            with self.subTest(command=command):
                fixture = StatefulAgyAdministration(
                    home.resolve()
                    / ".gemini"
                    / "config"
                    / "plugins"
                    / "superpowers-hybrid"
                )
                before = snapshot_tree(home)
                kwargs = {
                    "home": home,
                    "agy": fixture,
                    "dry_run": True,
                    "skip_agy_plugin": True,
                    "admin": self._forbid_admin,
                }
                if command != "install":
                    kwargs["commit"] = sha2 if command == "upgrade" else None
                    if command == "rollback":
                        kwargs.pop("commit")
                result = self._lifecycle(command, **kwargs)
                self._assert_lifecycle_fields(result)
                self.assertTrue(result["ok"])
                self.assertTrue(result["local_ok"])
                self.assertFalse(result["local_changed"])
                self.assertEqual(result["active_commit"], expected_active)
                self.assertTrue(result["antigravity_skipped"])
                agy = result["antigravity_plugin"]
                self.assertEqual(agy["status"], "skipped_by_flag")
                self.assertEqual(agy["reason"], "skipped_by_flag")
                self.assertNotEqual(agy["status"], "dry_run")
                self.assertEqual(agy["action"], "none")
                self.assertIsNone(agy["before"])
                self.assertIsNone(agy["after"])
                self.assertFalse(result["antigravity_mutation_attempted"])
                self.assertEqual(snapshot_tree(home), before)
                self.assertEqual(fixture.calls, [])

    def test_cli_exit_codes_and_json_contract(self):
        home1, fixture1 = self._empty_local_home("home-cli-ok")
        code, out, err = self._run_cli(
            [
                "install",
                "--home",
                str(home1),
                "--agy-bin",
                "/fake/agy",
            ],
            agy=fixture1,
        )
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self._assert_lifecycle_fields(payload)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["local_ok"])
        self.assertTrue(payload["local_changed"])
        self.assertEqual(payload["active_commit"], self.sha1)
        self.assertEqual(
            payload["antigravity_plugin"]["status"], "synchronized"
        )

        home2, fixture2 = self._empty_local_home("home-cli-admin-fail")
        fixture2.fail_next_list(exit_code=2, stderr="listing failed")
        code, out, err = self._run_cli(
            [
                "install",
                "--home",
                str(home2),
                "--agy-bin",
                "/fake/agy",
            ],
            agy=fixture2,
        )
        self.assertEqual((code, err), (1, ""))
        payload = json.loads(out)
        self._assert_lifecycle_fields(payload)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["local_ok"])
        self.assertTrue(payload["local_changed"])
        self.assertEqual(payload["active_commit"], self.sha1)
        self.assertEqual(
            payload["antigravity_plugin"]["status"], "error"
        )
        data2 = home2 / ".local" / "share" / "superpowers-hybrid"
        self.assertEqual(
            json.loads(
                (data2 / "state.json").read_text(encoding="utf-8")
            )["active_commit"],
            self.sha1,
        )
        self.assertEqual(
            os.readlink(data2 / "current"), f"releases/{self.sha1}"
        )

        home3, fixture3 = self._empty_local_home("home-cli-skip")
        code, out, err = self._run_cli(
            [
                "install",
                "--home",
                str(home3),
                "--agy-bin",
                "/fake/agy",
                "--skip-agy",
            ],
            agy=fixture3,
            admin=self._forbid_admin,
        )
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["local_ok"])
        self.assertTrue(payload["antigravity_skipped"])
        self.assertEqual(
            payload["antigravity_plugin"]["reason"], "skipped_by_flag"
        )
        self.assertEqual(fixture3.calls, [])

        home4, fixture4 = self._empty_local_home("home-cli-dry")
        code, out, err = self._run_cli(
            [
                "install",
                "--home",
                str(home4),
                "--agy-bin",
                "/fake/agy",
                "--dry-run",
            ],
            agy=fixture4,
            admin=self._forbid_admin,
        )
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["local_changed"])
        self.assertEqual(
            payload["antigravity_plugin"]["status"], "dry_run"
        )
        self.assertFalse(
            (home4 / ".local" / "share" / "superpowers-hybrid").exists()
        )
        self.assertEqual(fixture4.calls, [])

        home5, data5, _plugin5, fixture5 = self._prepare_local_home(
            "home-cli-local-fail"
        )
        self._publish_pending_journal(data5)
        code, out, err = self._run_cli(
            [
                "install",
                "--home",
                str(home5),
                "--agy-bin",
                "/fake/agy",
            ],
            agy=fixture5,
            admin=self._forbid_admin,
        )
        self.assertEqual((code, err), (1, ""))
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["local_ok"])
        self.assertEqual(
            payload["antigravity_plugin"]["status"], "not_attempted"
        )
        self.assertEqual(fixture5.calls, [])

        home6, data6, _plugin6, fixture6 = self._prepare_local_home(
            "home-cli-exception"
        )
        self._write_and_commit("README.txt", "v2\n", "second")
        code, out, err = self._run_cli(
            [
                "install",
                "--home",
                str(home6),
                "--agy-bin",
                "/fake/agy",
            ],
            agy=fixture6,
            admin=self._forbid_admin,
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("ERROR", err)
        self.assertEqual(
            (data6 / "state.json").read_bytes(),
            (home6 / ".local" / "share" / "superpowers-hybrid" / "state.json").read_bytes(),
        )
        self.assertEqual(fixture6.calls, [])

        home7, fixture7 = self._empty_local_home("home-cli-absent")
        code, out, err = self._run_cli(
            ["install", "--home", str(home7)],
            agy=fixture7,
            which=lambda name: None,
            admin=self._forbid_admin,
        )
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["local_ok"])
        self.assertTrue(payload["antigravity_optional_absence"])
        self.assertEqual(
            payload["antigravity_plugin"]["status"], "unavailable"
        )
        self.assertEqual(fixture7.calls, [])

    def test_lifecycle_preserves_complete_structured_sync_evidence(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-structured"
        )
        fixture.fail_next_install(
            exit_code=3,
            stdout="install stdout\n",
            stderr="install stderr\n",
        )
        result = self._lifecycle(
            "upgrade", home=home, agy=fixture, commit=sha2
        )
        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertTrue(result["local_changed"])
        self.assertEqual(result["active_commit"], sha2)
        self.assertTrue(result["antigravity_mutation_attempted"])
        self.assertFalse(result["antigravity_skipped"])
        self.assertFalse(result["antigravity_optional_absence"])
        agy = result["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "error")
        self.assertEqual(agy["action"], "replace")
        self.assertEqual(agy["reason"], "installation_failed")
        self.assertEqual(agy["active_commit"], sha2)
        self.assertFalse(agy["local_changed"])
        self.assertTrue(agy["external_mutation_attempted"])
        self.assertEqual(agy["before"]["status"], "out_of_sync")
        self.assertEqual(agy["before"]["identity"], "verified")
        self.assertEqual(agy["before"]["content"], "different")
        self.assertEqual(agy["after"]["status"], "out_of_sync")
        initial = agy["administrative"]["initial_listing"]
        self.assertEqual(initial["status"], "ok")
        self.assertEqual(initial["exit_code"], 0)
        self.assertEqual(
            initial["command"], ["/fake/agy", "plugin", "list", "--json"]
        )
        installation = agy["administrative"]["installation"]
        self.assertEqual(installation["status"], "error")
        self.assertEqual(installation["exit_code"], 3)
        self.assertEqual(
            installation["command"],
            [
                "/fake/agy",
                "plugin",
                "install",
                str(data_root / "releases" / sha2),
            ],
        )
        self.assertEqual(installation["stdout"], "install stdout")
        self.assertEqual(installation["stderr"], "install stderr")
        subsequent = agy["administrative"]["subsequent_listing"]
        self.assertEqual(subsequent["status"], "ok")
        self.assertEqual(subsequent["exit_code"], 0)
        for semantic in (agy["before"], agy["after"]):
            self.assertIn("status", semantic)
            self.assertIn("identity", semantic)
            self.assertIn("content", semantic)
            self.assertIn("enabled", semantic)
            self.assertNotIn("exit_code", semantic)
            self.assertNotIn("stderr", semantic)
        rendered = json.dumps(result)
        self.assertNotIn('"files":', rendered)
        self.assertNotIn('"manifest"', rendered)
        self.assertEqual(len(fixture.calls), 3)
        self.assertEqual(
            set(fixture.calls[0][1]),
            {"timeout", "env", "capture_output", "text", "check"},
        )

    def test_switch_failure_before_change_reports_false_local_changed(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-localchange-before", materialize=True
        )
        before_local = self._local_snapshot(home, data_root)
        before_state = (data_root / "state.json").read_bytes()
        before_current = os.readlink(data_root / "current")

        with patch.object(
            self.mod,
            "_build_transaction_journal",
            side_effect=OSError("simulated journal preparation failure"),
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], False)
        self.assertEqual(result["failure_stage"], "transaction_preparation")
        self.assertEqual(
            result["original_error"], "simulated journal preparation failure"
        )
        self.assertIn("simulated journal preparation failure", result["error"])
        self.assertEqual(
            result["antigravity_plugin"]["status"], "not_attempted"
        )
        self.assertEqual(
            result["antigravity_plugin"]["reason"], "local_failure"
        )
        self.assertEqual((data_root / "state.json").read_bytes(), before_state)
        self.assertEqual(os.readlink(data_root / "current"), before_current)
        self.assertFalse((data_root / "transaction.json").exists())
        self.assertEqual(self._local_snapshot(home, data_root), before_local)
        self.assertEqual(fixture.calls, [])

    def test_switch_failure_after_change_reports_true_local_changed(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-localchange-after", materialize=True
        )
        before_state = (data_root / "state.json").read_bytes()

        with patch.object(
            self.mod,
            "_publish_state_bytes",
            side_effect=OSError("simulated state publication failure"),
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertTrue(result["release"]["reused"])
        self.assertEqual(result["failure_stage"], "state_publication")
        self.assertEqual(
            result["original_error"], "simulated state publication failure"
        )
        self.assertTrue(result["transaction"]["present"])
        self.assertEqual(os.readlink(data_root / "current"), f"releases/{sha2}")
        self.assertEqual((data_root / "state.json").read_bytes(), before_state)
        self.assertTrue((data_root / "transaction.json").is_file())
        self.assertEqual(
            result["antigravity_plugin"]["status"], "not_attempted"
        )
        self.assertEqual(fixture.calls, [])

    def test_materialization_failure_reports_residual_persistent_change(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-localchange-materialize"
        )

        def materialize_then_fail(**kwargs):
            residual = data_root / "releases" / sha2
            residual.mkdir(parents=True)
            (residual / "README.txt").write_text("partial\n", encoding="utf-8")
            raise self.mod.ReleaseError(
                "simulated materialization failure after publication"
            )

        with patch.object(
            self.mod, "materialize_release", side_effect=materialize_then_fail
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertEqual(result["target"]["status"], "materialization_error")
        self.assertIn(
            "simulated materialization failure after publication",
            result["error"],
        )
        self.assertEqual(
            result["target"]["error"],
            "simulated materialization failure after publication",
        )
        self.assertTrue((data_root / "releases" / sha2).is_dir())
        self.assertEqual(
            json.loads(
                (data_root / "state.json").read_text(encoding="utf-8")
            ),
            {
                "schema_version": 1,
                "active_commit": self.sha1,
                "previous_commit": None,
            },
        )
        self.assertEqual(
            result["antigravity_plugin"]["status"], "not_attempted"
        )
        self.assertEqual(fixture.calls, [])

    def test_journal_publication_failure_ignores_preexisting_stale_temp(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-journal-stale-temp", materialize=True
        )
        stale_temp = data_root / ".transaction.json.tmp-stale"
        stale_temp.write_bytes(b"pre-existing stale residue\n")
        before_local = self._local_snapshot(home, data_root)
        before_state = (data_root / "state.json").read_bytes()
        before_current = os.readlink(data_root / "current")

        with patch.object(
            self.mod,
            "_publish_transaction_journal",
            side_effect=OSError("simulated failure before journal publication"),
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], False)
        self.assertEqual(result["failure_stage"], "journal_publication")
        self.assertEqual(
            result["original_error"],
            "simulated failure before journal publication",
        )
        self.assertIs(result["transaction"]["present"], False)
        self.assertFalse((data_root / "transaction.json").exists())
        self.assertEqual(stale_temp.read_bytes(), b"pre-existing stale residue\n")
        self.assertEqual((data_root / "state.json").read_bytes(), before_state)
        self.assertEqual(os.readlink(data_root / "current"), before_current)
        self.assertEqual(
            self._local_snapshot(home, data_root), before_local
        )
        self.assertEqual(fixture.calls, [])

    def test_journal_publication_failure_reports_operation_owned_temp_residue(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-journal-owned-temp", materialize=True
        )
        owned_temp = data_root / ".transaction.json.tmp-owned"
        before_state = (data_root / "state.json").read_bytes()
        before_current = os.readlink(data_root / "current")

        def publish_and_leave_residue(data_root_arg, journal):
            (data_root_arg / owned_temp.name).write_bytes(b"owned residue\n")
            raise OSError("simulated publication failure with residue")

        with patch.object(
            self.mod,
            "_publish_transaction_journal",
            side_effect=publish_and_leave_residue,
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertEqual(result["failure_stage"], "journal_publication")
        self.assertTrue(owned_temp.is_file())
        self.assertEqual(owned_temp.read_bytes(), b"owned residue\n")
        self.assertEqual((data_root / "state.json").read_bytes(), before_state)
        self.assertEqual(os.readlink(data_root / "current"), before_current)
        self.assertFalse((data_root / "transaction.json").exists())
        self.assertEqual(fixture.calls, [])

    def test_materialization_failure_with_reused_validated_release_is_no_change(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-materialize-reused-early", materialize=True
        )
        release_dir = data_root / "releases" / sha2
        manifest_path = data_root / "releases" / f"{sha2}.json"
        release_before = snapshot_tree(release_dir)
        manifest_before = manifest_path.read_bytes()
        state_before = (data_root / "state.json").read_bytes()
        current_before = os.readlink(data_root / "current")

        with patch.object(
            self.mod,
            "materialize_release",
            side_effect=self.mod.ReleaseError(
                "simulated early failure before release change"
            ),
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], False)
        self.assertEqual(result["target"]["status"], "materialization_error")
        self.assertEqual(
            result["target"]["error"],
            "simulated early failure before release change",
        )
        self.assertEqual(snapshot_tree(release_dir), release_before)
        self.assertEqual(manifest_path.read_bytes(), manifest_before)
        self.assertEqual((data_root / "state.json").read_bytes(), state_before)
        self.assertEqual(os.readlink(data_root / "current"), current_before)
        self.assertFalse((data_root / "transaction.json").exists())
        self.assertEqual(fixture.calls, [])

    def test_materialization_failure_ignores_preexisting_staging_and_manifest_temps(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-materialize-stale-temps"
        )
        releases = data_root / "releases"
        stale_staging = releases / f".staging-{sha2}-stale"
        stale_staging.mkdir()
        stale_manifest = releases / f".manifest-{sha2}-stale.json"
        stale_manifest.write_bytes(b"stale manifest temp\n")
        state_before = (data_root / "state.json").read_bytes()
        current_before = os.readlink(data_root / "current")

        with patch.object(
            self.mod,
            "materialize_release",
            side_effect=self.mod.ReleaseError(
                "simulated early failure with stale temps"
            ),
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], False)
        self.assertEqual(result["target"]["status"], "materialization_error")
        self.assertTrue(stale_staging.is_dir())
        self.assertEqual(stale_manifest.read_bytes(), b"stale manifest temp\n")
        self.assertFalse((releases / sha2).exists())
        self.assertFalse((releases / f"{sha2}.json").exists())
        self.assertEqual((data_root / "state.json").read_bytes(), state_before)
        self.assertEqual(os.readlink(data_root / "current"), current_before)
        self.assertFalse((data_root / "transaction.json").exists())
        self.assertEqual(fixture.calls, [])

    def test_materialization_failure_reports_new_staging_residue(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-materialize-owned-temp"
        )
        releases = data_root / "releases"
        owned_staging = releases / f".staging-{sha2}-owned"
        state_before = (data_root / "state.json").read_bytes()
        current_before = os.readlink(data_root / "current")

        def materialize_and_leave_residue(**kwargs):
            owned_staging.mkdir()
            (owned_staging / "partial.txt").write_text(
                "partial\n", encoding="utf-8"
            )
            raise self.mod.ReleaseError(
                "simulated materialization failure with staging residue"
            )

        with patch.object(
            self.mod,
            "materialize_release",
            side_effect=materialize_and_leave_residue,
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertEqual(result["target"]["status"], "materialization_error")
        self.assertTrue(owned_staging.is_dir())
        self.assertEqual(
            (owned_staging / "partial.txt").read_text(encoding="utf-8"),
            "partial\n",
        )
        self.assertEqual((data_root / "state.json").read_bytes(), state_before)
        self.assertEqual(os.readlink(data_root / "current"), current_before)
        self.assertFalse((data_root / "transaction.json").exists())
        self.assertEqual(fixture.calls, [])

    def test_materialization_failure_with_indeterminate_release_observation_is_null(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-materialize-indeterminate"
        )
        release_dir = data_root / "releases" / sha2
        manifest_path = data_root / "releases" / f"{sha2}.json"
        real_lexists = self.mod._lexists_strict
        failed = {"value": False}

        def lexists_after_failure(path):
            if failed["value"] and Path(path) in (release_dir, manifest_path):
                raise self.mod.ReleaseError(
                    "simulated release inspection failure after materialization error"
                )
            return real_lexists(path)

        def materialize_then_fail(**kwargs):
            failed["value"] = True
            raise self.mod.ReleaseError(
                "simulated early failure before release change"
            )

        with patch.object(
            self.mod, "materialize_release", side_effect=materialize_then_fail
        ), patch.object(
            self.mod, "_lexists_strict", side_effect=lexists_after_failure
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIsNone(result["local_changed"])
        self.assertIn('"local_changed": null', json.dumps(result))
        self.assertEqual(result["target"]["status"], "materialization_error")
        self.assertEqual(fixture.calls, [])

    def test_materialization_failure_with_release_exists_and_manifest_unreadable_is_true(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-materialize-release-confirmed"
        )
        release_dir = data_root / "releases" / sha2
        manifest_path = data_root / "releases" / f"{sha2}.json"
        real_lexists = self.mod._lexists_strict
        failed = {"value": False}

        def lexists_after_failure(path):
            if failed["value"] and Path(path) == manifest_path and release_dir.exists():
                raise self.mod.ReleaseError(
                    "simulated manifest inspection failure after release publication"
                )
            return real_lexists(path)

        def materialize_then_fail(**kwargs):
            failed["value"] = True
            release_dir.mkdir()
            (release_dir / "partial.txt").write_text(
                "partial\n", encoding="utf-8"
            )
            raise self.mod.ReleaseError(
                "simulated materialization failure after release publication"
            )

        with patch.object(
            self.mod, "materialize_release", side_effect=materialize_then_fail
        ), patch.object(
            self.mod, "_lexists_strict", side_effect=lexists_after_failure
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertEqual(result["target"]["status"], "materialization_error")
        self.assertTrue(release_dir.is_dir())
        self.assertEqual(fixture.calls, [])

    def test_materialization_failure_with_manifest_exists_and_release_unreadable_is_true(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-materialize-manifest-confirmed"
        )
        release_dir = data_root / "releases" / sha2
        manifest_path = data_root / "releases" / f"{sha2}.json"
        real_lexists = self.mod._lexists_strict
        failed = {"value": False}

        def lexists_after_failure(path):
            if failed["value"] and Path(path) == release_dir and manifest_path.exists():
                raise self.mod.ReleaseError(
                    "simulated release inspection failure after manifest publication"
                )
            return real_lexists(path)

        def materialize_then_fail(**kwargs):
            failed["value"] = True
            manifest_path.write_text("partial\n", encoding="utf-8")
            raise self.mod.ReleaseError(
                "simulated materialization failure after manifest publication"
            )

        with patch.object(
            self.mod, "materialize_release", side_effect=materialize_then_fail
        ), patch.object(
            self.mod, "_lexists_strict", side_effect=lexists_after_failure
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertEqual(result["target"]["status"], "materialization_error")
        self.assertTrue(manifest_path.is_file())
        self.assertEqual(fixture.calls, [])

    def test_indeterminate_switch_failure_serializes_null_local_changed(self):
        home, data_root, _plugin, fixture, sha2 = self._prepare_upgrade_target(
            "home-localchange-null", materialize=True
        )
        before_state = (data_root / "state.json").read_bytes()
        before_current = os.readlink(data_root / "current")
        real_inspect_journal = self.mod._inspect_transaction_journal
        calls = {"count": 0}

        def inspect_then_fail(root):
            calls["count"] += 1
            if calls["count"] == 1:
                return real_inspect_journal(root)
            return {
                "kind": "inspection_error",
                "path": data_root / "transaction.json",
                "journal": None,
                "raw": None,
                "error": "simulated journal observation failure",
            }

        with patch.object(
            self.mod,
            "_publish_transaction_journal",
            side_effect=OSError("simulated journal publication failure"),
        ), patch.object(
            self.mod,
            "_inspect_transaction_journal",
            side_effect=inspect_then_fail,
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIsNone(result["local_changed"])
        self.assertEqual(result["failure_stage"], "journal_publication")
        self.assertEqual(
            result["original_error"], "simulated journal publication failure"
        )
        self.assertIsNone(result["transaction"]["present"])
        self.assertEqual(
            json.loads(json.dumps(result))["local_changed"], None
        )
        self.assertIn('"local_changed": null', json.dumps(result))
        self.assertEqual((data_root / "state.json").read_bytes(), before_state)
        self.assertEqual(os.readlink(data_root / "current"), before_current)
        self.assertFalse((data_root / "transaction.json").exists())
        self.assertEqual(
            result["antigravity_plugin"]["status"], "not_attempted"
        )
        self.assertEqual(fixture.calls, [])

    def test_administrative_failure_after_local_noop_keeps_local_changed_false(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-admin-noop"
        )
        before_local = self._local_snapshot(home, data_root)
        before_state = (data_root / "state.json").read_bytes()
        fixture.fail_next_list(
            exit_code=2, stdout="noop-list-out", stderr="noop-list-err"
        )
        result = self._lifecycle(
            "upgrade", home=home, agy=fixture, commit=self.sha1
        )
        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertIs(result["local_changed"], False)
        self.assertTrue(result["no_op"])
        self.assertEqual(result["active_commit"], self.sha1)
        self.assertEqual((data_root / "state.json").read_bytes(), before_state)
        self.assertEqual(self._local_snapshot(home, data_root), before_local)
        agy = result["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "error")
        self.assertEqual(agy["action"], "none")
        self.assertEqual(agy["reason"], "antigravity_listing_failed")
        self.assertEqual(
            agy["administrative"]["initial_listing"]["exit_code"], 2
        )
        self.assertEqual(self._verbs(fixture), ["list"])
        self.assertFalse(result["antigravity_mutation_attempted"])

    def test_local_failure_preserves_diagnostics_when_active_observation_fails(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-localerror-supplement"
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        real_inspect_state = self.mod._inspect_state
        calls = {"count": 0}

        def inspect_then_fail(root):
            calls["count"] += 1
            if calls["count"] == 2:
                raise PermissionError(
                    "simulated supplemental state observation failure"
                )
            return real_inspect_state(root)

        with patch.object(
            self.mod,
            "_publish_state_bytes",
            side_effect=OSError("simulated state publication failure"),
        ), patch.object(
            self.mod, "_inspect_state", side_effect=inspect_then_fail
        ):
            result = self._lifecycle(
                "upgrade",
                home=home,
                agy=fixture,
                commit=sha2,
                admin=self._forbid_admin,
            )

        self._assert_lifecycle_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertEqual(result["failure_stage"], "state_publication")
        self.assertEqual(
            result["original_error"], "simulated state publication failure"
        )
        self.assertIn("simulated state publication failure", result["error"])
        self.assertNotIn(
            "simulated supplemental state observation failure", result["error"]
        )
        self.assertEqual(
            result["active_commit_inspection_error"],
            "simulated supplemental state observation failure",
        )
        self.assertTrue(result["transaction"]["present"])
        self.assertFalse(result["transaction"]["finalized"])
        self.assertEqual(
            result["antigravity_plugin"]["status"], "not_attempted"
        )
        self.assertEqual(
            result["antigravity_plugin"]["reason"], "local_failure"
        )
        self.assertEqual(fixture.calls, [])
        self.assertFalse(result["antigravity_mutation_attempted"])

    def test_uninstall_and_status_protected_contracts(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-protected"
        )
        plugin_before = snapshot_tree(plugin_dir)
        local_before = self._local_snapshot(home, data_root)
        runner = self._admin_runner(fixture)
        with patch.object(self.mod.subprocess, "run", side_effect=runner):
            status = self.mod.check_status(
                home=home,
                repo_root=self.repo,
                agy_bin="/fake/agy",
                skip_agy_plugin=False,
            )
        self.assertEqual(status["antigravity"]["status"], "synchronized")
        self.assertEqual(status["antigravity"]["identity"], "verified")
        self.assertEqual(status["antigravity"]["content"], "matching")
        self.assertEqual(status["antigravity"]["enabled"], True)
        self.assertEqual(status["antigravity_plugins"]["status"], "ok")
        self.assertEqual(self._verbs(fixture), ["list"])
        self.assertEqual(self._local_snapshot(home, data_root), local_before)
        self.assertEqual(snapshot_tree(plugin_dir), plugin_before)

        fixture.calls.clear()
        with patch.object(self.mod.subprocess, "run", side_effect=runner):
            uninstalled = self.mod.uninstall_all(
                home=home,
                repo_root=self.repo,
                skip_agy_plugin=False,
                agy_bin="/fake/agy",
            )
        self.assertTrue(uninstalled["ok"])
        self.assertTrue(uninstalled["local_ok"])
        self.assertEqual(uninstalled["antigravity_plugin"]["status"], "uninstalled")
        self.assertEqual(self._verbs(fixture), ["list", "list", "uninstall", "list"])
        self.assertEqual(self._verbs(fixture).count("uninstall"), 1)
        self.assertFalse(os.path.lexists(plugin_dir))
        self.assertTrue((data_root / "releases" / self.sha1).is_dir())
        self.assertFalse((data_root / "state.json").exists())
        self.assertFalse(os.path.lexists(data_root / "current"))
        self.assertNotEqual(snapshot_tree(plugin_dir), plugin_before)

        fresh_home, fresh_data, fresh_plugin, fresh_fixture = (
            self._prepare_local_home("home-protected-skip")
        )
        fresh_plugin_before = snapshot_tree(fresh_plugin)
        skipped = self.mod.uninstall_all(
            home=fresh_home,
            repo_root=self.repo,
            skip_agy_plugin=True,
            agy_bin="/fake/agy",
        )
        self.assertTrue(skipped["ok"])
        self.assertEqual(skipped["antigravity_plugin"]["status"], "skipped_by_flag")
        self.assertEqual(fresh_fixture.calls, [])
        self.assertEqual(snapshot_tree(fresh_plugin), fresh_plugin_before)
        self.assertTrue((fresh_data / "releases" / self.sha1).is_dir())
        self.assertFalse((fresh_data / "state.json").exists())
        self.assertFalse(os.path.lexists(fresh_data / "current"))

    def test_recover_remains_local_only_without_administrative_calls(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-recover"
        )
        self._publish_pending_journal(data_root)
        plugin_before = snapshot_tree(plugin_dir)
        state_before = (data_root / "state.json").read_bytes()
        current_before = os.readlink(data_root / "current")
        runner = self._admin_runner(fixture, admin=self._forbid_admin)
        with patch.object(self.mod.subprocess, "run", side_effect=runner):
            classification = self.mod.classify_recovery(
                home=home, repo_root=self.repo
            )
            execution = self.mod.execute_recovery(
                home=home, repo_root=self.repo
            )
        self.assertEqual(
            classification["journal"]["classification"], "valid"
        )
        self.assertEqual(
            classification["action"], self.mod.RECOVERY_ACTION_FINALIZE
        )
        self.assertTrue(execution["ok"])
        self.assertEqual(execution["action"], self.mod.RECOVERY_ACTION_FINALIZE)
        self.assertTrue(execution["finalized"])
        self.assertFalse((data_root / "transaction.json").exists())
        self.assertEqual((data_root / "state.json").read_bytes(), state_before)
        self.assertEqual(os.readlink(data_root / "current"), current_before)
        self.assertEqual(snapshot_tree(plugin_dir), plugin_before)
        self.assertEqual(fixture.calls, [])

    def test_standalone_sync_agy_still_fails_when_agy_is_unavailable(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-standalone-unavailable"
        )
        before_local = self._local_snapshot(home, data_root)
        which_calls = []

        def which(name):
            which_calls.append(name)
            return None

        runner = self._admin_runner(fixture, admin=self._forbid_admin)
        with patch.object(
            self.mod.subprocess, "run", side_effect=runner
        ), patch.object(self.mod.shutil, "which", side_effect=which):
            result = self.mod.sync_agy(
                home=home,
                repo_root=self.repo,
                agy_bin=None,
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["reason"], "antigravity_unavailable")
        self.assertEqual(
            result["administrative"]["initial_listing"],
            {
                "status": "skipped_missing_agy",
                "command": ["agy", "plugin", "list", "--json"],
            },
        )
        self.assertEqual(which_calls, ["agy"])
        self.assertEqual(fixture.calls, [])
        self.assertEqual(self._local_snapshot(home, data_root), before_local)

    def test_lifecycle_preserves_call_and_timeout_limits(self):
        home, _data_root, _plugin, fixture = self._prepare_local_home(
            "home-limits", plugin=None
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        result = self._lifecycle(
            "upgrade", home=home, agy=fixture, commit=sha2
        )
        self.assertTrue(result["ok"])
        self.assertEqual(len(fixture.calls), 3)
        self.assertEqual(self._verbs(fixture), ["list", "install", "list"])
        self.assertEqual(self._verbs(fixture).count("install"), 1)
        for argv, kwargs in fixture.calls:
            self.assertEqual(kwargs["timeout"], 30)
            self.assertNotIn("uninstall", argv)
            self.assertNotIn("enable", argv)
        self.assertEqual(
            fixture.calls[1][0][1:3], ["plugin", "install"]
        )

    def test_rollback_synchronizes_without_development_checkout(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-rollback-no-checkout"
        )
        sha2 = self._write_and_commit("README.txt", "v2\n", "second")
        upgraded = self._lifecycle(
            "upgrade",
            home=home,
            agy=fixture,
            commit=sha2,
            skip_agy_plugin=True,
        )
        self.assertTrue(upgraded["ok"])
        self._copy_release_to(data_root, sha2, plugin_dir)
        removed_repo = self.root / "removed-repo"
        self.repo.rename(removed_repo)
        self.assertFalse(self.repo.exists())
        result = self._lifecycle(
            "rollback",
            home=home,
            agy=fixture,
            repo_root=removed_repo,
        )
        self._assert_lifecycle_fields(result)
        self.assertTrue(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertTrue(result["local_changed"])
        self.assertEqual(result["active_commit"], self.sha1)
        self.assertEqual(result["state"]["active_commit"], self.sha1)
        self.assertEqual(result["state"]["previous_commit"], sha2)
        self.assertFalse((data_root / "transaction.json").exists())
        agy = result["antigravity_plugin"]
        self.assertEqual(agy["status"], "synchronized")
        self.assertEqual(agy["action"], "replace")
        self.assertEqual(
            fixture.calls[1][0][3],
            str(data_root / "releases" / self.sha1),
        )
        self.assertEqual(
            (plugin_dir / "README.txt").read_text(encoding="utf-8"), "v1\n"
        )
        self.assertFalse(self.repo.exists())

    def test_uninstall_allows_verified_synchronized_divergent_and_disabled(self):
        expected_before = {
            "synchronized": "synchronized",
            "out_of_sync": "out_of_sync",
            "disabled": "disabled",
        }
        for case in ("synchronized", "out_of_sync", "disabled"):
            with self.subTest(case=case):
                home, data_root, plugin_dir, fixture = (
                    self._prepare_local_home(f"home-uninstall-{case}")
                )
                if case == "out_of_sync":
                    (plugin_dir / "plugin.json").write_text(
                        "changed\n", encoding="utf-8"
                    )
                elif case == "disabled":
                    fixture.enabled = False
                persistent = home / ".gemini" / "antigravity" / "data.txt"
                persistent.parent.mkdir(parents=True, exist_ok=True)
                persistent.write_text("keep\n", encoding="utf-8")
                result = self._lifecycle("uninstall", home=home, agy=fixture)
                self._assert_uninstall_fields(result)
                self.assertTrue(result["ok"])
                self.assertTrue(result["local_ok"])
                self.assertTrue(result["local_changed"])
                self.assertFalse(result["antigravity_skipped"])
                self.assertFalse(result["antigravity_optional_absence"])
                self.assertTrue(result["antigravity_mutation_attempted"])
                self._assert_local_uninstalled(home, data_root)
                self.assertFalse(os.path.lexists(plugin_dir))
                self.assertEqual(
                    persistent.read_text(encoding="utf-8"), "keep\n"
                )
                self.assertFalse((plugin_dir / "persistent.txt").exists())
                self.assertEqual(
                    self._verbs(fixture), ["list", "list", "uninstall", "list"]
                )
                self.assertEqual(self._verbs(fixture).count("uninstall"), 1)
                uninstall_call = fixture.calls[2]
                self.assertEqual(
                    uninstall_call[0],
                    [
                        "/fake/agy",
                        "plugin",
                        "uninstall",
                        "superpowers-hybrid",
                    ],
                )
                for _argv, kwargs in fixture.calls:
                    self.assertEqual(kwargs["timeout"], 30)
                    submitted = kwargs["env"]
                    self.assertEqual(
                        submitted["HOME"], str(home.resolve())
                    )
                    self.assertFalse(
                        any(key.startswith("XDG_") for key in submitted)
                    )
                    self.assertNotIn("GEMINI_HOME", submitted)
                agy = result["antigravity_plugin"]
                self.assertTrue(agy["ok"])
                self.assertEqual(agy["status"], "uninstalled")
                self.assertEqual(agy["action"], "uninstall")
                self.assertIsNone(agy["reason"])
                self.assertTrue(agy["external_mutation_attempted"])
                self.assertEqual(
                    agy["before"]["status"], expected_before[case]
                )
                self.assertEqual(agy["before"]["identity"], "verified")
                self.assertEqual(
                    agy["before"]["enabled"], case != "disabled"
                )
                self.assertEqual(
                    agy["recheck"]["status"], expected_before[case]
                )
                self.assertEqual(agy["recheck"]["identity"], "verified")
                self.assertEqual(agy["after"]["status"], "not_installed")
                self.assertEqual(
                    agy["administrative"]["initial_listing"]["status"], "ok"
                )
                self.assertEqual(
                    agy["administrative"]["recheck_listing"]["status"], "ok"
                )
                self.assertEqual(
                    agy["administrative"]["uninstallation"]["status"], "ok"
                )
                self.assertEqual(
                    agy["administrative"]["subsequent_listing"]["status"],
                    "ok",
                )

    def test_uninstall_cli_success_and_external_failure_exit_codes(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-uninstall-cli"
        )
        code, out, err = self._run_cli(
            [
                "uninstall",
                "--home",
                str(home),
                "--agy-bin",
                "/fake/agy",
            ],
            agy=fixture,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self._assert_uninstall_fields(payload)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["local_ok"])
        self.assertEqual(
            payload["antigravity_plugin"]["status"], "uninstalled"
        )
        self._assert_local_uninstalled(home, data_root)
        self.assertFalse(os.path.lexists(plugin_dir))
        self.assertEqual(
            self._verbs(fixture), ["list", "list", "uninstall", "list"]
        )

        failed_home, failed_data, failed_plugin, failed_fixture = (
            self._prepare_local_home("home-uninstall-cli-failure")
        )
        failed_fixture.fail_next_uninstall(exit_code=1, mutate=False)
        code, out, err = self._run_cli(
            [
                "uninstall",
                "--home",
                str(failed_home),
                "--agy-bin",
                "/fake/agy",
            ],
            agy=failed_fixture,
        )
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self._assert_uninstall_fields(payload)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["local_ok"])
        self._assert_local_uninstalled(failed_home, failed_data)
        self.assertTrue(failed_plugin.is_dir())
        agy = payload["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "error")
        self.assertEqual(agy["action"], "uninstall")
        self.assertEqual(agy["reason"], "uninstallation_failed")
        self.assertTrue(agy["external_mutation_attempted"])

    def test_uninstall_cli_skip_aliases_and_dry_run_make_no_calls(self):
        parser = self.mod.build_parser()
        for flag in ("--skip-agy", "--skip-agy-plugin"):
            self.assertTrue(
                parser.parse_args(["uninstall", flag]).skip_agy_plugin
            )
        for flag in ("--skip-agy", "--skip-agy-plugin"):
            with self.subTest(flag=flag):
                home, data_root, _plugin, fixture = (
                    self._prepare_local_home(f"home-cli-skip-{flag}")
                )
                code, out, err = self._run_cli(
                    [
                        "uninstall",
                        "--home",
                        str(home),
                        "--agy-bin",
                        "/fake/agy",
                        flag,
                    ],
                    agy=fixture,
                    admin=self._forbid_admin,
                    which=self._forbid_admin,
                )
                self.assertEqual(code, 0, err)
                self.assertEqual(err, "")
                payload = json.loads(out)
                self._assert_uninstall_fields(payload)
                self.assertTrue(payload["ok"])
                self.assertTrue(payload["antigravity_skipped"])
                self.assertFalse(payload["antigravity_mutation_attempted"])
                self.assertEqual(
                    payload["antigravity_plugin"]["status"],
                    "skipped_by_flag",
                )
                self._assert_local_uninstalled(home, data_root)
                self.assertEqual(fixture.calls, [])

        dry_home, dry_data, _plugin, dry_fixture = (
            self._prepare_local_home("home-cli-dry-uninstall")
        )
        before = self._local_snapshot(dry_home, dry_data)
        code, out, err = self._run_cli(
            [
                "uninstall",
                "--home",
                str(dry_home),
                "--agy-bin",
                "/fake/agy",
                "--dry-run",
            ],
            agy=dry_fixture,
            admin=self._forbid_admin,
            which=self._forbid_admin,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self._assert_uninstall_fields(payload)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["local_ok"])
        self.assertFalse(payload["local_changed"])
        self.assertFalse(payload["antigravity_skipped"])
        self.assertFalse(payload["antigravity_mutation_attempted"])
        agy = payload["antigravity_plugin"]
        self.assertEqual(agy["status"], "dry_run")
        self.assertEqual(agy["action"], "inspect_then_uninstall_if_present")
        self.assertIsNone(agy["before"])
        self.assertIsNone(agy["recheck"])
        self.assertIsNone(agy["after"])
        self.assertEqual(
            agy["administrative"],
            {
                "initial_listing": None,
                "recheck_listing": None,
                "uninstallation": None,
                "subsequent_listing": None,
            },
        )
        self.assertEqual(self._local_snapshot(dry_home, dry_data), before)
        self.assertEqual(dry_fixture.calls, [])

    def test_uninstall_verified_absence_is_idempotent_success(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-uninstall-absent", plugin=None
        )
        result = self._lifecycle("uninstall", home=home, agy=fixture)
        self._assert_uninstall_fields(result)
        self.assertTrue(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertTrue(result["local_changed"])
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertFalse(result["antigravity_optional_absence"])
        self._assert_local_uninstalled(home, data_root)
        self.assertFalse(os.path.lexists(plugin_dir))
        self.assertEqual(self._verbs(fixture), ["list", "list"])
        agy = result["antigravity_plugin"]
        self.assertTrue(agy["ok"])
        self.assertEqual(agy["status"], "not_installed")
        self.assertEqual(agy["action"], "none")
        self.assertEqual(agy["reason"], "already_absent")
        self.assertFalse(agy["external_mutation_attempted"])
        self.assertEqual(agy["before"]["status"], "not_installed")
        self.assertEqual(agy["recheck"]["status"], "not_installed")
        self.assertIsNone(agy["after"])
        self.assertIsNone(agy["administrative"]["uninstallation"])
        self.assertIsNone(agy["administrative"]["subsequent_listing"])

        again_fixture = StatefulAgyAdministration(plugin_dir)
        before_local = self._local_snapshot(home, data_root)
        again = self._lifecycle("uninstall", home=home, agy=again_fixture)
        self._assert_uninstall_fields(again)
        self.assertTrue(again["ok"])
        self.assertTrue(again["local_ok"])
        self.assertFalse(again["local_changed"])
        self.assertEqual(
            again["antigravity_plugin"]["status"], "not_installed"
        )
        self.assertEqual(self._verbs(again_fixture), ["list", "list"])
        self.assertFalse(os.path.lexists(data_root / "current"))
        self.assertFalse((data_root / "state.json").exists())
        self.assertTrue((data_root / "releases" / self.sha1).is_dir())
        self.assertEqual(self._local_snapshot(home, data_root), before_local)

    def test_uninstall_blocks_initial_unverified_or_unreadable_identity(self):
        cases = (
            "ambiguous_duplicate",
            "source_other",
            "wrong_path",
            "invalid_enabled",
            "missing_version",
            "residual_path",
            "unsafe_symlink",
            "listing_malformed",
            "listing_nonzero",
            "listing_timeout",
        )
        for case in cases:
            with self.subTest(case=case):
                home, data_root, plugin_dir, fixture = (
                    self._prepare_local_home(f"home-uninstall-block-{case}")
                )
                external = None
                if case == "ambiguous_duplicate":
                    fixture.entries_override = [
                        fixture.entry(),
                        fixture.entry(),
                    ]
                    expected_status = "blocked"
                    expected_reason = "plugin_unverified"
                elif case == "source_other":
                    fixture.entries_override = [
                        fixture.entry(source="other")
                    ]
                    expected_status = "blocked"
                    expected_reason = "plugin_unverified"
                elif case == "wrong_path":
                    fixture.entries_override = [
                        fixture.entry(path="/tmp/untrusted-plugin")
                    ]
                    expected_status = "blocked"
                    expected_reason = "plugin_unverified"
                elif case == "invalid_enabled":
                    fixture.entries_override = [
                        fixture.entry(enabled="yes")
                    ]
                    expected_status = "blocked"
                    expected_reason = "plugin_unverified"
                elif case == "missing_version":
                    fixture.entries_override = [
                        fixture.entry(version="")
                    ]
                    expected_status = "blocked"
                    expected_reason = "plugin_unverified"
                elif case == "residual_path":
                    fixture.entries_override = []
                    expected_status = "blocked"
                    expected_reason = "plugin_unverified"
                elif case == "unsafe_symlink":
                    self._remove_path(plugin_dir)
                    external = self.root / f"unsafe-{case}"
                    external.mkdir()
                    (external / "plugin.json").write_text(
                        "{}\n", encoding="utf-8"
                    )
                    plugin_dir.symlink_to(external)
                    expected_status = "blocked"
                    expected_reason = "plugin_unverified"
                elif case == "listing_malformed":
                    fixture.fail_next_list(
                        exit_code=0, stdout="{invalid", stderr=""
                    )
                    expected_status = "blocked"
                    expected_reason = "plugin_unverified"
                elif case == "listing_nonzero":
                    fixture.fail_next_list(
                        exit_code=2, stdout="", stderr="list failed"
                    )
                    expected_status = "error"
                    expected_reason = "antigravity_listing_failed"
                else:
                    fixture.fail_next_list(
                        timeout=True, stdout="partial", stderr="slow"
                    )
                    expected_status = "error"
                    expected_reason = "antigravity_listing_timeout"
                plugin_before = snapshot_tree(plugin_dir)
                external_before = (
                    snapshot_tree(external) if external is not None else None
                )
                result = self._lifecycle("uninstall", home=home, agy=fixture)
                self._assert_uninstall_fields(result)
                self.assertFalse(result["ok"])
                self.assertTrue(result["local_ok"])
                self.assertTrue(result["local_changed"])
                self.assertFalse(result["antigravity_mutation_attempted"])
                self.assertFalse(result["antigravity_optional_absence"])
                self._assert_local_uninstalled(home, data_root)
                self.assertEqual(snapshot_tree(plugin_dir), plugin_before)
                if external is not None:
                    self.assertEqual(snapshot_tree(external), external_before)
                self.assertEqual(self._verbs(fixture), ["list"])
                self.assertNotIn("uninstall", self._verbs(fixture))
                agy = result["antigravity_plugin"]
                self.assertFalse(agy["ok"])
                self.assertEqual(agy["status"], expected_status)
                self.assertEqual(agy["action"], "none")
                self.assertEqual(agy["reason"], expected_reason)
                self.assertFalse(agy["external_mutation_attempted"])
                self.assertIsNotNone(agy["before"])
                if expected_status == "error":
                    self.assertEqual(agy["before"]["status"], "error")
                else:
                    self.assertEqual(
                        agy["before"]["status"], "unverified"
                    )
                self.assertIsNone(agy["recheck"])
                self.assertIsNone(agy["after"])
                self.assertIsNotNone(
                    agy["administrative"]["initial_listing"]
                )
                self.assertIsNone(
                    agy["administrative"]["recheck_listing"]
                )
                self.assertIsNone(agy["administrative"]["uninstallation"])
                self.assertIsNone(
                    agy["administrative"]["subsequent_listing"]
                )
                if case == "listing_timeout":
                    self.assertTrue(
                        agy["administrative"]["initial_listing"]["timed_out"]
                    )
                    self.assertEqual(
                        agy["administrative"]["initial_listing"][
                            "timeout_seconds"
                        ],
                        30,
                    )

    def test_uninstall_blocks_changed_identity_after_local_completion(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-uninstall-stale-appear", plugin=None
        )
        list_calls = {"count": 0}

        def appearing_admin(args, **kwargs):
            if list(args[1:]) == ["plugin", "list", "--json"]:
                list_calls["count"] += 1
                if list_calls["count"] == 2:
                    self._copy_release_to(data_root, self.sha1, plugin_dir)
            return fixture.run(args, **kwargs)

        result = self._lifecycle(
            "uninstall",
            home=home,
            agy=fixture,
            admin=appearing_admin,
        )
        self._assert_uninstall_fields(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["local_ok"])
        self._assert_local_uninstalled(home, data_root)
        self.assertTrue(plugin_dir.is_dir())
        self.assertEqual(self._verbs(fixture), ["list", "list"])
        agy = result["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "blocked")
        self.assertEqual(agy["action"], "none")
        self.assertEqual(agy["reason"], "plugin_identity_changed")
        self.assertEqual(agy["before"]["status"], "not_installed")
        self.assertEqual(agy["recheck"]["identity"], "verified")
        self.assertFalse(agy["external_mutation_attempted"])

        home2, data_root2, plugin2, fixture2 = self._prepare_local_home(
            "home-uninstall-stale-version"
        )
        before_plugin = snapshot_tree(plugin2)
        list_calls2 = {"count": 0}

        def changed_admin(args, **kwargs):
            if list(args[1:]) == ["plugin", "list", "--json"]:
                list_calls2["count"] += 1
                if list_calls2["count"] == 2:
                    fixture2.entries_override = [
                        fixture2.entry(version="9.9.9")
                    ]
            return fixture2.run(args, **kwargs)

        second = self._lifecycle(
            "uninstall",
            home=home2,
            agy=fixture2,
            admin=changed_admin,
        )
        self._assert_uninstall_fields(second)
        self.assertFalse(second["ok"])
        self.assertTrue(second["local_ok"])
        self._assert_local_uninstalled(home2, data_root2)
        self.assertEqual(snapshot_tree(plugin2), before_plugin)
        self.assertEqual(self._verbs(fixture2), ["list", "list"])
        agy2 = second["antigravity_plugin"]
        self.assertEqual(agy2["status"], "blocked")
        self.assertEqual(agy2["reason"], "plugin_identity_changed")
        self.assertEqual(agy2["before"]["version"], "0.1.0")
        self.assertEqual(agy2["recheck"]["version"], "9.9.9")
        self.assertFalse(agy2["external_mutation_attempted"])

    def test_uninstall_blocks_recheck_failure_or_unsafe_identity(self):
        for case in ("nonzero", "timeout", "unsafe"):
            with self.subTest(case=case):
                home, data_root, plugin_dir, fixture = (
                    self._prepare_local_home(f"home-uninstall-recheck-{case}")
                )
                list_calls = {"count": 0}
                external = self.root / f"recheck-unsafe-{case}"

                def recheck_admin(args, **kwargs):
                    if list(args[1:]) == ["plugin", "list", "--json"]:
                        list_calls["count"] += 1
                        if list_calls["count"] == 2:
                            if case == "nonzero":
                                fixture.fail_next_list(
                                    exit_code=2,
                                    stdout="",
                                    stderr="recheck failed",
                                )
                            elif case == "timeout":
                                fixture.fail_next_list(
                                    timeout=True,
                                    stdout="partial",
                                    stderr="slow",
                                )
                            else:
                                self._remove_path(plugin_dir)
                                external.mkdir()
                                plugin_dir.symlink_to(external)
                    return fixture.run(args, **kwargs)

                before_plugin = snapshot_tree(plugin_dir)
                result = self._lifecycle(
                    "uninstall",
                    home=home,
                    agy=fixture,
                    admin=recheck_admin,
                )
                self._assert_uninstall_fields(result)
                self.assertFalse(result["ok"])
                self.assertTrue(result["local_ok"])
                self._assert_local_uninstalled(home, data_root)
                self.assertEqual(self._verbs(fixture), ["list", "list"])
                self.assertNotIn("uninstall", self._verbs(fixture))
                agy = result["antigravity_plugin"]
                self.assertFalse(agy["ok"])
                self.assertEqual(agy["action"], "none")
                self.assertFalse(agy["external_mutation_attempted"])
                if case == "nonzero":
                    self.assertEqual(agy["status"], "error")
                    self.assertEqual(agy["reason"], "recheck_listing_failed")
                    self.assertEqual(snapshot_tree(plugin_dir), before_plugin)
                elif case == "timeout":
                    self.assertEqual(agy["status"], "error")
                    self.assertEqual(agy["reason"], "recheck_listing_timeout")
                    self.assertEqual(snapshot_tree(plugin_dir), before_plugin)
                else:
                    self.assertEqual(agy["status"], "blocked")
                    self.assertEqual(agy["reason"], "plugin_unverified")
                    self.assertTrue(plugin_dir.is_symlink())
                    self.assertEqual(
                        os.readlink(plugin_dir), str(external)
                    )
                self.assertIsNone(agy["after"])
                self.assertIsNone(agy["administrative"]["uninstallation"])
                self.assertIsNone(
                    agy["administrative"]["subsequent_listing"]
                )

    def test_uninstall_absent_executable_versus_invalid_explicit_path(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-uninstall-no-agy"
        )
        plugin_before = snapshot_tree(plugin_dir)
        empty_bin = self.root / "empty-bin-for-uninstall"
        empty_bin.mkdir()
        which_calls = []

        def missing_which(name):
            which_calls.append(name)
            return None

        with patch.dict(os.environ, {"PATH": str(empty_bin)}):
            result = self._lifecycle(
                "uninstall",
                home=home,
                agy=fixture,
                agy_bin=None,
                which=missing_which,
                admin=self._forbid_admin,
            )
        self._assert_uninstall_fields(result)
        self.assertTrue(result["ok"])
        self.assertTrue(result["local_ok"])
        self.assertTrue(result["local_changed"])
        self.assertTrue(result["antigravity_optional_absence"])
        self.assertFalse(result["antigravity_skipped"])
        self.assertFalse(result["antigravity_mutation_attempted"])
        self._assert_local_uninstalled(home, data_root)
        self.assertEqual(snapshot_tree(plugin_dir), plugin_before)
        self.assertEqual(which_calls, ["agy"])
        self.assertEqual(fixture.calls, [])
        agy = result["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "unavailable")
        self.assertEqual(agy["action"], "none")
        self.assertEqual(agy["reason"], "antigravity_unavailable")
        self.assertEqual(agy["before"]["status"], "unavailable")
        self.assertEqual(
            agy["administrative"]["initial_listing"],
            {
                "status": "skipped_missing_agy",
                "command": ["agy", "plugin", "list", "--json"],
            },
        )
        self.assertIsNone(agy["recheck"])
        self.assertIsNone(agy["administrative"]["recheck_listing"])
        self.assertIsNone(agy["administrative"]["uninstallation"])

        explicit_home, explicit_data, explicit_plugin, explicit_fixture = (
            self._prepare_local_home("home-uninstall-explicit-missing")
        )
        explicit_before = snapshot_tree(explicit_plugin)
        calls = []

        def missing_admin(args, **kwargs):
            calls.append(list(args))
            raise FileNotFoundError("simulated missing explicit executable")

        failed = self._lifecycle(
            "uninstall",
            home=explicit_home,
            agy=explicit_fixture,
            agy_bin="/explicit/missing/agy",
            admin=missing_admin,
        )
        self._assert_uninstall_fields(failed)
        self.assertFalse(failed["ok"])
        self.assertTrue(failed["local_ok"])
        self.assertFalse(failed["antigravity_optional_absence"])
        self.assertFalse(failed["antigravity_mutation_attempted"])
        self._assert_local_uninstalled(explicit_home, explicit_data)
        self.assertEqual(snapshot_tree(explicit_plugin), explicit_before)
        agy = failed["antigravity_plugin"]
        self.assertFalse(agy["ok"])
        self.assertEqual(agy["status"], "error")
        self.assertEqual(agy["action"], "none")
        self.assertEqual(agy["reason"], "antigravity_listing_failed")
        self.assertEqual(agy["before"]["status"], "error")
        raw = agy["administrative"]["initial_listing"]
        self.assertEqual(raw["status"], "error")
        self.assertEqual(
            raw["command"],
            ["/explicit/missing/agy", "plugin", "list", "--json"],
        )
        self.assertIn("simulated missing explicit executable", raw["stderr"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(explicit_fixture.calls, [])
        self.assertIsNone(agy["recheck"])
        self.assertIsNone(agy["administrative"]["recheck_listing"])

        empty_home, empty_data, empty_plugin, empty_fixture = (
            self._prepare_local_home("home-uninstall-explicit-empty")
        )
        empty_before = snapshot_tree(empty_plugin)
        empty_which = []

        def recorded_which(name):
            empty_which.append(name)
            return "/unexpected/agy"

        empty = self._lifecycle(
            "uninstall",
            home=empty_home,
            agy=empty_fixture,
            agy_bin="",
            which=recorded_which,
            admin=self._forbid_admin,
        )
        self._assert_uninstall_fields(empty)
        self.assertFalse(empty["ok"])
        self.assertTrue(empty["local_ok"])
        self.assertFalse(empty["antigravity_optional_absence"])
        self._assert_local_uninstalled(empty_home, empty_data)
        self.assertEqual(snapshot_tree(empty_plugin), empty_before)
        self.assertEqual(empty_which, [])
        self.assertEqual(empty_fixture.calls, [])
        agy = empty["antigravity_plugin"]
        self.assertEqual(agy["status"], "error")
        self.assertEqual(agy["reason"], "antigravity_listing_failed")
        raw = agy["administrative"]["initial_listing"]
        self.assertEqual(raw["command"], ["", "plugin", "list", "--json"])
        self.assertIn("empty", raw["stderr"].lower())

    def test_uninstall_command_failures_and_post_verification_failures(self):
        cases = (
            "nonzero_present",
            "nonzero_absent",
            "timeout_present",
            "timeout_absent",
            "malformed_post_listing",
            "listed_but_absent",
            "retained_plugin_data",
            "plugin_recreated",
        )
        for case in cases:
            with self.subTest(case=case):
                home, data_root, plugin_dir, fixture = (
                    self._prepare_local_home(f"home-uninstall-fail-{case}")
                )
                admin = None
                if case in ("nonzero_present", "nonzero_absent"):
                    fixture.fail_next_uninstall(
                        exit_code=1,
                        stdout="uninstall-out",
                        stderr="uninstall-err",
                        mutate=case == "nonzero_absent",
                    )
                elif case in ("timeout_present", "timeout_absent"):
                    fixture.fail_next_uninstall(
                        timeout=True,
                        stdout="partial",
                        stderr="slow",
                        mutate=case == "timeout_absent",
                    )
                elif case == "malformed_post_listing":
                    list_calls = {"count": 0}

                    def malformed_admin(args, **kwargs):
                        if list(args[1:]) == ["plugin", "list", "--json"]:
                            list_calls["count"] += 1
                            if list_calls["count"] == 3:
                                fixture.fail_next_list(
                                    exit_code=0,
                                    stdout="{invalid",
                                    stderr="",
                                )
                        return fixture.run(args, **kwargs)

                    admin = malformed_admin
                elif case == "listed_but_absent":
                    def listed_only(active_fixture):
                        active_fixture.entries_override = [
                            active_fixture.entry()
                        ]

                    fixture.after_uninstall = listed_only
                elif case == "retained_plugin_data":
                    def retain_data(active_fixture):
                        active_fixture.entries_override = []
                        active_fixture.plugin_dir.mkdir(parents=True)
                        (
                            active_fixture.plugin_dir / "persistent.txt"
                        ).write_text("retained\n", encoding="utf-8")

                    fixture.after_uninstall = retain_data
                else:
                    def recreate_plugin(active_fixture):
                        self._copy_release_to(
                            data_root, self.sha1, active_fixture.plugin_dir
                        )

                    fixture.after_uninstall = recreate_plugin
                result = self._lifecycle(
                    "uninstall", home=home, agy=fixture, admin=admin
                )
                self._assert_uninstall_fields(result)
                self.assertFalse(result["ok"])
                self.assertTrue(result["local_ok"])
                self.assertTrue(result["local_changed"])
                self.assertTrue(result["antigravity_mutation_attempted"])
                self._assert_local_uninstalled(home, data_root)
                self.assertEqual(
                    self._verbs(fixture),
                    ["list", "list", "uninstall", "list"],
                )
                self.assertEqual(self._verbs(fixture).count("uninstall"), 1)
                agy = result["antigravity_plugin"]
                self.assertFalse(agy["ok"])
                self.assertEqual(agy["status"], "error")
                self.assertEqual(agy["action"], "uninstall")
                self.assertTrue(agy["external_mutation_attempted"])
                self.assertIsNotNone(agy["after"])
                if case in ("nonzero_present", "nonzero_absent"):
                    self.assertEqual(
                        agy["reason"], "uninstallation_failed"
                    )
                    raw = agy["administrative"]["uninstallation"]
                    self.assertEqual(raw["status"], "error")
                    self.assertEqual(raw["exit_code"], 1)
                    self.assertEqual(raw["stdout"], "uninstall-out")
                    self.assertEqual(raw["stderr"], "uninstall-err")
                    if case == "nonzero_present":
                        self.assertEqual(
                            agy["after"]["status"], "synchronized"
                        )
                        self.assertTrue(plugin_dir.is_dir())
                    else:
                        self.assertEqual(
                            agy["after"]["status"], "not_installed"
                        )
                        self.assertFalse(os.path.lexists(plugin_dir))
                elif case in ("timeout_present", "timeout_absent"):
                    self.assertEqual(
                        agy["reason"], "uninstallation_timeout"
                    )
                    raw = agy["administrative"]["uninstallation"]
                    self.assertTrue(raw["timed_out"])
                    self.assertEqual(raw["timeout_seconds"], 30)
                    if case == "timeout_present":
                        self.assertEqual(
                            agy["after"]["status"], "synchronized"
                        )
                        self.assertTrue(plugin_dir.is_dir())
                    else:
                        self.assertEqual(
                            agy["after"]["status"], "not_installed"
                        )
                        self.assertFalse(os.path.lexists(plugin_dir))
                elif case == "malformed_post_listing":
                    self.assertEqual(
                        agy["reason"], "post_uninstall_unverified"
                    )
                    self.assertEqual(agy["after"]["status"], "unverified")
                    self.assertEqual(
                        agy["administrative"]["uninstallation"]["status"],
                        "ok",
                    )
                    self.assertEqual(
                        agy["administrative"]["subsequent_listing"]["stdout"],
                        "{invalid",
                    )
                    self.assertFalse(os.path.lexists(plugin_dir))
                elif case == "listed_but_absent":
                    self.assertEqual(
                        agy["reason"], "post_uninstall_unverified"
                    )
                    self.assertEqual(agy["after"]["status"], "unverified")
                    self.assertFalse(os.path.lexists(plugin_dir))
                elif case == "retained_plugin_data":
                    self.assertEqual(
                        agy["reason"], "post_uninstall_unverified"
                    )
                    self.assertEqual(agy["after"]["status"], "unverified")
                    self.assertTrue(plugin_dir.is_dir())
                    self.assertEqual(
                        (plugin_dir / "persistent.txt").read_text(
                            encoding="utf-8"
                        ),
                        "retained\n",
                    )
                else:
                    self.assertEqual(
                        agy["reason"], "post_uninstall_synchronized"
                    )
                    self.assertEqual(agy["after"]["status"], "synchronized")
                    self.assertTrue(plugin_dir.is_dir())

    def test_uninstall_manual_retry_with_local_artifacts_absent(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-uninstall-retry-present"
        )
        fixture.fail_next_uninstall(exit_code=1, mutate=False)
        first = self._lifecycle("uninstall", home=home, agy=fixture)
        self._assert_uninstall_fields(first)
        self.assertFalse(first["ok"])
        self.assertTrue(first["local_ok"])
        self._assert_local_uninstalled(home, data_root)
        self.assertTrue(plugin_dir.is_dir())
        self.assertEqual(self._verbs(fixture).count("uninstall"), 1)
        self.assertEqual(
            self._verbs(fixture),
            ["list", "list", "uninstall", "list"],
        )
        local_after_failure = self._local_snapshot(home, data_root)

        second = self._lifecycle("uninstall", home=home, agy=fixture)
        self._assert_uninstall_fields(second)
        self.assertTrue(second["ok"])
        self.assertTrue(second["local_ok"])
        self.assertFalse(second["local_changed"])
        self.assertTrue(second["antigravity_mutation_attempted"])
        self._assert_local_uninstalled(home, data_root)
        self.assertEqual(self._local_snapshot(home, data_root), local_after_failure)
        self.assertFalse(os.path.lexists(plugin_dir))
        self.assertEqual(self._verbs(fixture).count("uninstall"), 2)
        agy = second["antigravity_plugin"]
        self.assertTrue(agy["ok"])
        self.assertEqual(agy["status"], "uninstalled")
        self.assertEqual(agy["action"], "uninstall")
        self.assertEqual(agy["before"]["identity"], "verified")
        self.assertEqual(agy["recheck"]["identity"], "verified")
        self.assertEqual(agy["after"]["status"], "not_installed")

        other_home, other_data, other_plugin, other_fixture = (
            self._prepare_local_home("home-uninstall-retry-absent")
        )
        other_fixture.fail_next_uninstall(exit_code=1, mutate=True)
        failed = self._lifecycle(
            "uninstall", home=other_home, agy=other_fixture
        )
        self._assert_uninstall_fields(failed)
        self.assertFalse(failed["ok"])
        self.assertTrue(failed["local_ok"])
        self.assertEqual(
            failed["antigravity_plugin"]["reason"], "uninstallation_failed"
        )
        self.assertEqual(
            failed["antigravity_plugin"]["after"]["status"], "not_installed"
        )
        self._assert_local_uninstalled(other_home, other_data)
        self.assertFalse(os.path.lexists(other_plugin))
        self.assertEqual(self._verbs(other_fixture).count("uninstall"), 1)

        retried = self._lifecycle(
            "uninstall", home=other_home, agy=other_fixture
        )
        self._assert_uninstall_fields(retried)
        self.assertTrue(retried["ok"])
        self.assertTrue(retried["local_ok"])
        self.assertFalse(retried["local_changed"])
        self.assertFalse(retried["antigravity_mutation_attempted"])
        self._assert_local_uninstalled(other_home, other_data)
        self.assertEqual(self._verbs(other_fixture).count("uninstall"), 1)
        self.assertEqual(
            self._verbs(other_fixture),
            ["list", "list", "uninstall", "list", "list", "list"],
        )
        agy2 = retried["antigravity_plugin"]
        self.assertTrue(agy2["ok"])
        self.assertEqual(agy2["status"], "not_installed")
        self.assertEqual(agy2["action"], "none")
        self.assertEqual(agy2["reason"], "already_absent")

    def test_uninstall_preflight_and_transaction_blocks_never_call_admin(self):
        home, data_root, _plugin, fixture = self._prepare_local_home(
            "home-uninstall-journal-block"
        )
        self._publish_pending_journal(data_root)
        before = self._local_snapshot(home, data_root)
        result = self._lifecycle(
            "uninstall",
            home=home,
            agy=fixture,
            admin=self._forbid_admin,
        )
        self._assert_uninstall_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertFalse(result["local_changed"])
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertFalse(result["antigravity_skipped"])
        self.assertTrue(result["transaction"]["blocked"])
        self.assertEqual(result["antigravity_plugin"]["status"], "not_attempted")
        self.assertEqual(
            result["antigravity_plugin"]["reason"], "local_failure"
        )
        self.assertEqual(
            result["antigravity_plugin"]["administrative"],
            {
                "initial_listing": None,
                "recheck_listing": None,
                "uninstallation": None,
                "subsequent_listing": None,
            },
        )
        self.assertEqual(fixture.calls, [])
        self.assertEqual(self._local_snapshot(home, data_root), before)

        for state_case in ("invalid", "divergent"):
            with self.subTest(state_case=state_case):
                bad_home, bad_data, _plugin, bad_fixture = (
                    self._prepare_local_home(
                        f"home-uninstall-state-{state_case}"
                    )
                )
                state_path = bad_data / "state.json"
                if state_case == "invalid":
                    state_path.write_text("{invalid\n", encoding="utf-8")
                else:
                    self._write_state_file(
                        {
                            "schema_version": 1,
                            "active_commit": "2" * 40,
                            "previous_commit": None,
                        },
                        data_root=bad_data,
                    )
                before_bad = self._local_snapshot(bad_home, bad_data)
                bad = self._lifecycle(
                    "uninstall",
                    home=bad_home,
                    agy=bad_fixture,
                    admin=self._forbid_admin,
                )
                self._assert_uninstall_fields(bad)
                self.assertFalse(bad["ok"])
                self.assertFalse(bad["local_ok"])
                self.assertFalse(bad["antigravity_mutation_attempted"])
                self.assertEqual(
                    bad["antigravity_plugin"]["status"], "not_attempted"
                )
                self.assertEqual(
                    bad["antigravity_plugin"]["reason"], "local_failure"
                )
                self.assertEqual(bad_fixture.calls, [])
                self.assertEqual(
                    self._local_snapshot(bad_home, bad_data), before_bad
                )
                preview = self._lifecycle(
                    "uninstall",
                    home=bad_home,
                    agy=bad_fixture,
                    dry_run=True,
                    admin=self._forbid_admin,
                )
                self.assertFalse(preview["ok"])
                self.assertEqual(
                    preview["antigravity_plugin"]["status"], "not_attempted"
                )
                self.assertEqual(bad_fixture.calls, [])
                self.assertEqual(
                    self._local_snapshot(bad_home, bad_data), before_bad
                )

        dry_home, dry_data, _plugin, dry_fixture = (
            self._prepare_local_home("home-uninstall-api-dry-run")
        )
        before_dry = self._local_snapshot(dry_home, dry_data)
        preview = self._lifecycle(
            "uninstall",
            home=dry_home,
            agy=dry_fixture,
            dry_run=True,
            admin=self._forbid_admin,
        )
        self._assert_uninstall_fields(preview)
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["local_ok"])
        self.assertFalse(preview["local_changed"])
        agy = preview["antigravity_plugin"]
        self.assertEqual(agy["status"], "dry_run")
        self.assertEqual(agy["action"], "inspect_then_uninstall_if_present")
        self.assertIsNone(agy["before"])
        self.assertIsNone(agy["recheck"])
        self.assertIsNone(agy["after"])
        self.assertFalse(agy["external_mutation_attempted"])
        self.assertEqual(self._local_snapshot(dry_home, dry_data), before_dry)
        self.assertEqual(dry_fixture.calls, [])

    def test_uninstall_local_failures_never_trigger_external_uninstall(self):
        for case in ("link", "current", "state", "restoration"):
            with self.subTest(case=case):
                home, data_root, plugin_dir, fixture = (
                    self._prepare_local_home(f"home-uninstall-local-{case}")
                )
                state_path = data_root / "state.json"
                current_path = data_root / "current"
                paths = self._managed_paths(home)
                state_before = state_path.read_bytes()
                current_target = os.readlink(current_path)
                plugin_before = snapshot_tree(plugin_dir)
                real_unlink = Path.unlink
                target = {
                    "link": paths["delegate_cli"],
                    "current": current_path,
                    "state": state_path,
                    "restoration": state_path,
                }[case]

                def failing_unlink(path, *args, **kwargs):
                    if path == target:
                        raise PermissionError(
                            f"simulated {case} removal failure"
                        )
                    return real_unlink(path, *args, **kwargs)

                with ExitStack() as stack:
                    stack.enter_context(
                        patch.object(Path, "unlink", failing_unlink)
                    )
                    if case == "restoration":
                        real_publish = self.mod._publish_symlink

                        def failing_restore(path, restore_target):
                            if path == current_path:
                                raise OSError(
                                    "simulated current restoration failure"
                                )
                            return real_publish(path, restore_target)

                        stack.enter_context(
                            patch.object(
                                self.mod,
                                "_publish_symlink",
                                failing_restore,
                            )
                        )
                    result = self._lifecycle(
                        "uninstall", home=home, agy=fixture
                    )
                self._assert_uninstall_fields(result)
                self.assertFalse(result["ok"])
                self.assertFalse(result["local_ok"])
                self.assertFalse(result["antigravity_mutation_attempted"])
                self.assertFalse(result["antigravity_skipped"])
                self.assertEqual(self._verbs(fixture), ["list"])
                self.assertNotIn("uninstall", self._verbs(fixture))
                self.assertEqual(snapshot_tree(plugin_dir), plugin_before)
                agy = result["antigravity_plugin"]
                self.assertFalse(agy["ok"])
                self.assertEqual(agy["status"], "not_attempted")
                self.assertEqual(agy["action"], "none")
                self.assertEqual(agy["reason"], "local_failure")
                self.assertEqual(agy["before"]["identity"], "verified")
                self.assertIsNone(agy["recheck"])
                self.assertIsNone(agy["after"])
                self.assertIsNone(agy["administrative"]["uninstallation"])
                self.assertIsNone(
                    agy["administrative"]["subsequent_listing"]
                )
                if case == "link":
                    self.assertEqual(
                        result["delegate_cli"]["status"], "removal_error"
                    )
                    self.assertTrue(paths["delegate_cli"].is_symlink())
                    self.assertEqual(state_path.read_bytes(), state_before)
                    self.assertEqual(
                        os.readlink(current_path), current_target
                    )
                elif case == "current":
                    self.assertEqual(
                        result["current"]["status"], "removal_error"
                    )
                    self.assertTrue(current_path.is_symlink())
                    self.assertEqual(state_path.read_bytes(), state_before)
                elif case == "state":
                    self.assertEqual(
                        result["state"]["status"], "removal_error"
                    )
                    self.assertEqual(result["current"]["status"], "restored")
                    self.assertEqual(
                        os.readlink(current_path), current_target
                    )
                    self.assertEqual(state_path.read_bytes(), state_before)
                else:
                    self.assertEqual(
                        result["state"]["status"], "removal_error"
                    )
                    self.assertEqual(
                        result["current"]["status"], "restoration_error"
                    )
                    self.assertFalse(os.path.lexists(current_path))
                    self.assertEqual(state_path.read_bytes(), state_before)

    def test_uninstall_reports_confirmed_changes_with_links_already_absent(self):
        for case in (
            "restoration_error",
            "state_removed_then_error",
            "current_removed_then_error",
            "link_removed_then_error",
        ):
            with self.subTest(case=case):
                home, data_root, plugin_dir, fixture = (
                    self._prepare_local_home(
                        f"home-uninstall-confirmed-{case}"
                    )
                )
                links = self._managed_paths(home)
                for name, path in links.items():
                    if (
                        case != "link_removed_then_error"
                        or name != "delegate_cli"
                    ):
                        path.unlink()
                current_path = data_root / "current"
                state_path = data_root / "state.json"
                current_target = os.readlink(current_path)
                state_before = state_path.read_bytes()
                plugin_before = snapshot_tree(plugin_dir)
                real_unlink = Path.unlink

                def post_unlink_fault(path, *args, **kwargs):
                    if (
                        case.startswith("link_")
                        and path == links["delegate_cli"]
                        or case.startswith("current_")
                        and path == current_path
                        or case.startswith("state_")
                        and path == state_path
                    ):
                        real_unlink(path, *args, **kwargs)
                        raise OSError(f"simulated post-unlink {case} failure")
                    if case == "restoration_error" and path == state_path:
                        raise PermissionError(
                            "simulated state removal failure"
                        )
                    return real_unlink(path, *args, **kwargs)

                with ExitStack() as stack:
                    stack.enter_context(
                        patch.object(Path, "unlink", post_unlink_fault)
                    )
                    if case == "restoration_error":
                        real_publish = self.mod._publish_symlink

                        def failing_restore(path, target):
                            if path == current_path:
                                raise OSError(
                                    "simulated current restoration failure"
                                )
                            return real_publish(path, target)

                        stack.enter_context(
                            patch.object(
                                self.mod, "_publish_symlink", failing_restore
                            )
                        )
                    result = self._lifecycle(
                        "uninstall", home=home, agy=fixture
                    )

                self._assert_uninstall_fields(result)
                self.assertFalse(result["ok"])
                self.assertFalse(result["local_ok"])
                self.assertIs(result["local_changed"], True)
                self.assertFalse(result["antigravity_mutation_attempted"])
                self.assertEqual(self._verbs(fixture), ["list"])
                self.assertEqual(
                    result["antigravity_plugin"]["reason"], "local_failure"
                )
                self.assertEqual(snapshot_tree(plugin_dir), plugin_before)
                if case == "restoration_error":
                    self.assertEqual(
                        result["state"]["status"], "removal_error"
                    )
                    self.assertEqual(
                        result["current"]["status"], "restoration_error"
                    )
                    self.assertFalse(os.path.lexists(current_path))
                    self.assertEqual(state_path.read_bytes(), state_before)
                elif case == "state_removed_then_error":
                    self.assertEqual(
                        result["state"]["status"], "removal_error"
                    )
                    self.assertFalse(os.path.lexists(state_path))
                    self.assertEqual(result["current"]["status"], "restored")
                    self.assertEqual(os.readlink(current_path), current_target)
                elif case == "current_removed_then_error":
                    self.assertEqual(
                        result["current"]["status"], "removal_error"
                    )
                    self.assertFalse(os.path.lexists(current_path))
                    self.assertEqual(state_path.read_bytes(), state_before)
                else:
                    self.assertEqual(
                        result["delegate_cli"]["status"], "removal_error"
                    )
                    self.assertFalse(os.path.lexists(links["delegate_cli"]))
                    self.assertEqual(os.readlink(current_path), current_target)
                    self.assertEqual(state_path.read_bytes(), state_before)

    def test_uninstall_complete_restoration_reports_false_local_changed(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-uninstall-restored"
        )
        links = self._managed_paths(home)
        for path in links.values():
            path.unlink()
        current_path = data_root / "current"
        state_path = data_root / "state.json"
        current_before = self.mod._inspect_path(current_path)
        current_target = os.readlink(current_path)
        state_before = state_path.read_bytes()
        plugin_before = snapshot_tree(plugin_dir)
        real_unlink = Path.unlink

        def failing_state_unlink(path, *args, **kwargs):
            if path == state_path:
                raise PermissionError("simulated state removal failure")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", failing_state_unlink):
            result = self._lifecycle("uninstall", home=home, agy=fixture)

        self._assert_uninstall_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], False)
        self.assertEqual(result["state"]["status"], "removal_error")
        self.assertEqual(result["current"]["status"], "restored")
        self.assertEqual(os.readlink(current_path), current_target)
        self.assertEqual(self.mod._inspect_path(current_path), current_before)
        self.assertEqual(state_path.read_bytes(), state_before)
        for path in links.values():
            self.assertFalse(os.path.lexists(path))
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(self._verbs(fixture), ["list"])
        self.assertEqual(
            result["antigravity_plugin"]["reason"], "local_failure"
        )
        self.assertEqual(snapshot_tree(plugin_dir), plugin_before)

    def test_uninstall_indeterminate_local_observation_reports_null(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-uninstall-indeterminate"
        )
        links = self._managed_paths(home)
        for path in links.values():
            path.unlink()
        current_path = data_root / "current"
        state_path = data_root / "state.json"
        current_before = self.mod._inspect_path(current_path)
        current_target = os.readlink(current_path)
        state_before = state_path.read_bytes()
        plugin_before = snapshot_tree(plugin_dir)
        real_unlink = Path.unlink
        real_inspect_state = self.mod._inspect_state
        failed = {"value": False}

        def failing_state_unlink(path, *args, **kwargs):
            if path == state_path:
                failed["value"] = True
                raise PermissionError("simulated state removal failure")
            return real_unlink(path, *args, **kwargs)

        def indeterminate_state_inspection(root):
            if failed["value"] and Path(root) == data_root:
                return {
                    "kind": "inspection_error",
                    "path": state_path,
                    "state": None,
                    "raw": None,
                    "error": "simulated state observation failure",
                }
            return real_inspect_state(root)

        with patch.object(
            Path, "unlink", failing_state_unlink
        ), patch.object(
            self.mod, "_inspect_state", indeterminate_state_inspection
        ):
            result = self._lifecycle("uninstall", home=home, agy=fixture)

        self._assert_uninstall_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIsNone(result["local_changed"])
        self.assertIn('"local_changed": null', json.dumps(result))
        self.assertEqual(result["state"]["status"], "removal_error")
        self.assertEqual(result["current"]["status"], "restored")
        self.assertEqual(os.readlink(current_path), current_target)
        self.assertEqual(self.mod._inspect_path(current_path), current_before)
        self.assertEqual(state_path.read_bytes(), state_before)
        for path in links.values():
            self.assertFalse(os.path.lexists(path))
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(self._verbs(fixture), ["list"])
        self.assertEqual(
            result["antigravity_plugin"]["reason"], "local_failure"
        )
        self.assertEqual(snapshot_tree(plugin_dir), plugin_before)

    def test_uninstall_confirmed_change_dominates_indeterminate_observation(self):
        home, data_root, plugin_dir, fixture = self._prepare_local_home(
            "home-uninstall-confirmed-over-indeterminate"
        )
        links = self._managed_paths(home)
        for name, path in links.items():
            if name != "delegate_cli":
                path.unlink()
        current_path = data_root / "current"
        state_path = data_root / "state.json"
        current_target = os.readlink(current_path)
        state_before = state_path.read_bytes()
        plugin_before = snapshot_tree(plugin_dir)
        real_unlink = Path.unlink
        real_inspect_state = self.mod._inspect_state
        failed = {"value": False}

        def failing_state_unlink(path, *args, **kwargs):
            if path == state_path:
                failed["value"] = True
                raise PermissionError("simulated state removal failure")
            return real_unlink(path, *args, **kwargs)

        def indeterminate_state_inspection(root):
            if failed["value"] and Path(root) == data_root:
                return {
                    "kind": "inspection_error",
                    "path": state_path,
                    "state": None,
                    "raw": None,
                    "error": "simulated state observation failure",
                }
            return real_inspect_state(root)

        with patch.object(
            Path, "unlink", failing_state_unlink
        ), patch.object(
            self.mod, "_inspect_state", indeterminate_state_inspection
        ):
            result = self._lifecycle("uninstall", home=home, agy=fixture)

        self._assert_uninstall_fields(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["local_ok"])
        self.assertIs(result["local_changed"], True)
        self.assertEqual(result["state"]["status"], "removal_error")
        self.assertFalse(os.path.lexists(links["delegate_cli"]))
        self.assertEqual(result["current"]["status"], "restored")
        self.assertEqual(os.readlink(current_path), current_target)
        self.assertEqual(state_path.read_bytes(), state_before)
        self.assertFalse(result["antigravity_mutation_attempted"])
        self.assertEqual(self._verbs(fixture), ["list"])
        self.assertEqual(
            result["antigravity_plugin"]["reason"], "local_failure"
        )
        self.assertEqual(snapshot_tree(plugin_dir), plugin_before)


if __name__ == "__main__":
    unittest.main()
