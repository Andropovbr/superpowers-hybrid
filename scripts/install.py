#!/usr/bin/env python3
"""Global Linux/WSL installer and uninstaller for superpowers-hybrid (V1)."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import warnings
from pathlib import Path
from typing import Mapping

PLUGIN_NAME = "superpowers-hybrid"
REPO_ROOT = Path(__file__).resolve().parent.parent
DELEGATE_CLI_SRC = REPO_ROOT / "bin" / "delegate-cli"
DELEGATE_CHAIN_SRC = REPO_ROOT / "bin" / "delegate-chain"
SKILL_SRC = REPO_ROOT / "skills" / PLUGIN_NAME
OPENCODE_READER_SRC = REPO_ROOT / "opencode" / "agents" / "hybrid-reader.md"

DEFAULT_CONFIG = {
    "enabled": True,
    "review_frequency": "per-task",
    "default_timeout_seconds": 600,
    "phase_preferences": {},
    "on_quota": "ask",
    "fallback_chains": {},
}

RELEASE_SCHEMA = 1
STATE_SCHEMA = 1
STATE_FILENAME = "state.json"
TRANSACTION_SCHEMA = 1
TRANSACTION_FILENAME = "transaction.json"
TRANSACTION_OPERATIONS = ("upgrade", "rollback")
RECOVERY_ACTION_NONE = "none"
RECOVERY_ACTION_FINALIZE = "finalize"
RECOVERY_ACTION_RESTORE_CURRENT = "restore_current"
RECOVERY_ACTION_BLOCKED = "blocked"
RECOVERY_ACTIONS = (
    RECOVERY_ACTION_NONE,
    RECOVERY_ACTION_FINALIZE,
    RECOVERY_ACTION_RESTORE_CURRENT,
    RECOVERY_ACTION_BLOCKED,
)
# Bounds for journal inspection and publication. A journal contains two
# Base64-encoded state snapshots, each of which is a small JSON object, so these
# fixed limits leave ample room while rejecting unbounded input.
MAX_JOURNAL_BYTES = 1024 * 1024
MAX_STATE_SNAPSHOT_BYTES = 256 * 1024
MAX_JOURNAL_STATE_B64_LENGTH = 4 * ((MAX_STATE_SNAPSHOT_BYTES + 2) // 3)
REQUIRED_RELEASE_FILES = (
    "bin/delegate-cli",
    "bin/delegate-chain",
    "scripts/install.py",
    "skills/superpowers-hybrid/SKILL.md",
    "opencode/agents/hybrid-reader.md",
    "plugin.json",
)
EXECUTABLE_RELEASE_FILES = ("bin/delegate-cli", "bin/delegate-chain")
FULL_COMMIT_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
LOWER_COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MODE_RE = re.compile(r"^(?:0644|0755)$")
AGY_COMMAND_TIMEOUT_SECONDS = 30
ANTIGRAVITY_PLUGIN_PATH_PARTS = (".gemini", "config", "plugins", PLUGIN_NAME)
EMPTY_AGY_BIN_ERROR = "Explicit Antigravity executable path is empty"


class ReleaseError(RuntimeError):
    """A release could not be selected, materialized, or validated."""


class ReleaseUnavailableError(ReleaseError):
    """A release or its manifest is missing."""


class ReleaseInvalidError(ReleaseError):
    """A release or manifest is provably invalid."""


class ReleaseInspectionError(ReleaseError):
    """A release or manifest could not be inspected or read."""


class StateError(ReleaseError):
    """Lifecycle state could not be inspected, validated, or published."""


class JournalError(ReleaseError):
    """A transaction journal could not be inspected, validated, or published."""


class JournalInvalidError(JournalError):
    """A transaction journal is provably invalid."""


class JournalExistsError(JournalError, FileExistsError):
    """A transaction journal already exists and was preserved."""


class JournalDurabilityError(JournalError, OSError):
    """A transaction journal was published but durability could not be confirmed."""


def _config_home(home: Path, env: Mapping[str, str]) -> Path:
    """XDG base directory rule: XDG_CONFIG_HOME when set to an absolute path, else ~/.config."""
    value = env.get("XDG_CONFIG_HOME", "")
    return Path(value) if value and Path(value).is_absolute() else home / ".config"


def _data_home(home: Path, env: Mapping[str, str]) -> Path:
    """XDG base directory rule: XDG_DATA_HOME when set to an absolute path, else ~/.local/share."""
    value = env.get("XDG_DATA_HOME", "")
    return Path(value) if value and Path(value).is_absolute() else home / ".local" / "share"


def _resolve_home(home: Path | None, env: Mapping[str, str] | None) -> tuple[Path, Path]:
    """The home directory and the config directory for one run.

    With an explicit --home and no explicit env, the process's XDG_CONFIG_HOME is not
    used, so an install into another home never writes into the caller's config.
    """
    if home is None:
        home_dir = Path.home()
        active_env = os.environ if env is None else env
    else:
        home_dir = Path(home)
        active_env = env or {}
    return home_dir, _config_home(home_dir, active_env)


def resolve_data_root(
    *, home: Path | None = None, env: Mapping[str, str] | None = None
) -> Path:
    """The Hybrid data directory for one run, applying the XDG data-home rule.

    An explicit --home isolates the run from inherited XDG_DATA_HOME, matching _resolve_home.
    """
    if home is None:
        if env is not None and "HOME" in env:
            home_dir = Path(env["HOME"])
        else:
            home_dir = Path.home()
        active_env = os.environ if env is None else env
    else:
        home_dir = Path(home)
        active_env = env or {}
    return _data_home(home_dir, active_env) / PLUGIN_NAME


def _run_git(repo_root: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ReleaseError(f"Cannot run git: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise ReleaseError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout


def resolve_release_commit(repo_root: Path = REPO_ROOT, commit: str | None = None) -> str:
    """Resolve committed HEAD, or validate an explicitly supplied full commit SHA."""
    if commit is None:
        sha = _run_git(repo_root, "rev-parse", "--verify", "HEAD^{commit}").strip()
        if not LOWER_COMMIT_RE.fullmatch(sha):
            raise ReleaseError(f"Could not resolve a full commit SHA for HEAD: {sha!r}")
        return sha
    if not isinstance(commit, str) or not FULL_COMMIT_RE.fullmatch(commit):
        raise ReleaseError(f"Explicit commit must be a full commit SHA: {commit!r}")
    sha = commit.lower()
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "-t", sha],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ReleaseError(f"Cannot run git: {exc}") from exc
    if proc.returncode != 0:
        raise ReleaseError(f"Unknown commit: {sha}")
    object_type = proc.stdout.strip()
    if object_type != "commit":
        raise ReleaseError(f"Selected object is not a commit: {sha} ({object_type})")
    return sha


def _checkout_is_dirty(repo_root: Path) -> bool:
    status = _run_git(repo_root, "status", "--porcelain", "--untracked-files=normal")
    return bool(status.strip())


def release_paths(data_root: Path, commit: str) -> tuple[Path, Path]:
    if not isinstance(commit, str) or not LOWER_COMMIT_RE.fullmatch(commit):
        raise ReleaseError(f"Release name requires a full lowercase commit SHA: {commit!r}")
    releases = Path(data_root) / "releases"
    return releases / commit, releases / f"{commit}.json"


def _normalize_relative_path(name: object, *, allow_trailing_slash: bool = False) -> str | None:
    """Validate a relative POSIX path, optionally normalizing a directory trailing slash."""
    if not isinstance(name, str) or not name or "\\" in name or name.startswith("/"):
        return None
    trimmed = name.rstrip("/") if allow_trailing_slash else name
    if not trimmed:
        return None
    parts = trimmed.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if ".git" in parts:
        return None
    return "/".join(parts)


def _normalize_archive_path(name: str) -> str:
    normalized = _normalize_relative_path(name, allow_trailing_slash=True)
    if normalized is None:
        raise ReleaseError(f"Unsafe archive path: {name!r}")
    return normalized


def _archive_member_kind(member: tarfile.TarInfo) -> str:
    if member.issym():
        return "symlink"
    if member.islnk():
        return "hardlink"
    if member.ischr() or member.isblk() or member.isdev():
        return "device"
    if member.isfifo():
        return "fifo"
    return "unsupported"


def _extract_archive(archive: bytes, destination: Path) -> dict[str, dict[str, str]]:
    """Extract a tar archive into destination, rejecting anything outside plain files/dirs."""
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink() or not destination.is_dir():
        raise ReleaseError(f"Invalid extraction destination: {destination}")
    files: dict[str, dict[str, str]] = {}
    seen_files: set[str] = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            for member in tar:
                rel = _normalize_archive_path(member.name)
                target = destination.joinpath(*rel.split("/"))
                if member.isdir():
                    if target.is_symlink() or (target.exists() and not target.is_dir()):
                        raise ReleaseError(f"Conflicting directory in archive: {rel}")
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isreg():
                    kind = _archive_member_kind(member)
                    raise ReleaseError(f"Unsupported archive entry ({kind}): {rel}")
                if rel in seen_files:
                    raise ReleaseError(f"Duplicate archive entry: {rel}")
                if os.path.lexists(target):
                    raise ReleaseError(f"Archive entry already exists: {rel}")
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.parent.is_symlink():
                    raise ReleaseError(f"Unsafe archive parent: {rel}")
                source = tar.extractfile(member)
                if source is None:
                    raise ReleaseError(f"Could not read archive entry: {rel}")
                digest = hashlib.sha256()
                try:
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as out:
                        while True:
                            chunk = source.read(65536)
                            if not chunk:
                                break
                            out.write(chunk)
                            digest.update(chunk)
                finally:
                    source.close()
                mode = 0o755 if member.mode & 0o111 else 0o644
                os.chmod(target, mode)
                seen_files.add(rel)
                files[rel] = {
                    "mode": f"{mode:04o}",
                    "sha256": digest.hexdigest(),
                }
    except tarfile.TarError as exc:
        raise ReleaseError(f"Invalid tar archive: {exc}") from exc
    for root, dirnames, _ in os.walk(destination):
        for dirname in dirnames:
            os.chmod(Path(root) / dirname, 0o755)
    os.chmod(destination, 0o755)
    return dict(sorted(files.items()))


def _inspect_git_tree(repo_root: Path, commit: str) -> dict[str, tuple[str, str]]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "ls-tree", "-r", "-z", commit],
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise ReleaseError(f"Cannot run git: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise ReleaseError(f"git ls-tree failed for {commit}: {detail}")
    entries: dict[str, tuple[str, str]] = {}
    for record in proc.stdout.split(b"\0"):
        if not record:
            continue
        meta, sep, path_bytes = record.partition(b"\t")
        fields = meta.split(b" ")
        rel = os.fsdecode(path_bytes)
        if not sep or len(fields) != 3:
            raise ReleaseError(f"Malformed git tree entry for {commit}: {record!r}")
        mode, kind, oid = (field.decode("ascii", "replace") for field in fields)
        if mode == "160000" or kind == "commit":
            raise ReleaseError(f"Submodules are not supported: {rel}")
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ReleaseError(f"Unsupported Git tree entry ({mode} {kind}): {rel}")
        if len(oid) not in (40, 64):
            raise ReleaseError(f"Unsupported Git object hash in tree entry: {rel}")
        entries[rel] = (mode, oid)
    return entries


def _git_blob_oid(path: Path, object_format: str) -> str:
    size = path.stat().st_size
    digest = hashlib.new(object_format)
    digest.update(f"blob {size}\0".encode("ascii"))
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _verify_tree_snapshot(
    destination: Path,
    commit: str,
    expected: dict[str, tuple[str, str]],
    files: dict[str, dict[str, str]],
) -> None:
    errors: list[str] = []
    expected_paths = set(expected)
    actual_paths = set(files)
    for rel in sorted(expected_paths - actual_paths):
        errors.append(f"missing from archive: {rel}")
    for rel in sorted(actual_paths - expected_paths):
        errors.append(f"unexpected in archive: {rel}")
    for rel in sorted(expected_paths & actual_paths):
        mode, oid = expected[rel]
        expected_mode = "0755" if mode == "100755" else "0644"
        actual_mode = files[rel]["mode"]
        if actual_mode != expected_mode:
            errors.append(
                f"mode mismatch for {rel}: archive {actual_mode}, tree {expected_mode}"
            )
        object_format = "sha256" if len(oid) == 64 else "sha1"
        try:
            actual_oid = _git_blob_oid(destination / rel, object_format)
        except OSError as exc:
            errors.append(f"cannot verify extracted content for {rel}: {exc}")
            continue
        if actual_oid != oid:
            errors.append(f"content mismatch for {rel}")
    if errors:
        raise ReleaseError(
            f"Git archive does not match selected tree {commit}: " + "; ".join(errors)
        )


def _extract_git_archive(repo_root: Path, commit: str, destination: Path) -> dict[str, dict[str, str]]:
    expected = _inspect_git_tree(repo_root, commit)
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "archive", "--format=tar", commit],
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise ReleaseError(f"Cannot run git archive: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise ReleaseError(f"git archive failed for {commit}: {detail}")
    files = _extract_archive(proc.stdout, destination)
    _verify_tree_snapshot(destination, commit, expected, files)
    return files


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _load_manifest(manifest_path: Path) -> dict:
    path = Path(manifest_path)
    try:
        st = path.lstat()
    except FileNotFoundError as exc:
        raise ReleaseUnavailableError(f"Release manifest is missing: {path}") from exc
    except OSError as exc:
        raise ReleaseInspectionError(
            f"Cannot inspect release manifest {path}: {exc}"
        ) from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ReleaseInvalidError(f"Release manifest is not a regular file: {path}")

    def no_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ReleaseInvalidError(f"Duplicate key in manifest: {key!r}")
            result[key] = value
        return result

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReleaseInspectionError(f"Cannot read release manifest {path}: {exc}") from exc
    except UnicodeError as exc:
        raise ReleaseInvalidError(f"Invalid release manifest {path}: {exc}") from exc
    try:
        data = json.loads(text, object_pairs_hook=no_duplicate_keys)
    except ReleaseInvalidError:
        raise
    except json.JSONDecodeError as exc:
        raise ReleaseInvalidError(f"Invalid release manifest {path}: {exc}") from exc

    if not isinstance(data, dict) or set(data.keys()) != {"schema", "commit", "files"}:
        raise ReleaseInvalidError(f"Invalid release manifest structure: {path}")
    schema = data["schema"]
    if type(schema) is not int or schema != RELEASE_SCHEMA:
        raise ReleaseInvalidError(f"Unsupported release manifest schema: {schema!r}")
    commit = data["commit"]
    if not isinstance(commit, str) or not LOWER_COMMIT_RE.fullmatch(commit):
        raise ReleaseInvalidError(f"Invalid commit in release manifest: {commit!r}")
    files = data["files"]
    if not isinstance(files, dict):
        raise ReleaseInvalidError(f"Invalid files table in release manifest: {path}")
    for rel, entry in files.items():
        if _normalize_relative_path(rel) is None:
            raise ReleaseInvalidError(f"Unsafe path in release manifest: {rel!r}")
        if not isinstance(entry, dict) or set(entry.keys()) != {"mode", "sha256"}:
            raise ReleaseInvalidError(f"Invalid manifest entry for {rel!r}")
        mode = entry["mode"]
        if not isinstance(mode, str) or not MODE_RE.fullmatch(mode):
            raise ReleaseInvalidError(f"Invalid mode for {rel!r}: {mode!r}")
        if not isinstance(entry["sha256"], str) or not SHA256_RE.fullmatch(entry["sha256"]):
            raise ReleaseInvalidError(f"Invalid content hash for {rel!r}")
    for required in REQUIRED_RELEASE_FILES:
        if required not in files:
            raise ReleaseInvalidError(f"Release manifest is missing required file: {required}")
    for executable in EXECUTABLE_RELEASE_FILES:
        if not int(files[executable]["mode"], 8) & 0o111:
            raise ReleaseInvalidError(f"Required runtime file is not executable: {executable}")
    return data


def _scan_tree(root: Path, *, traversal_label: str) -> dict:
    """Inspect a directory tree without following symlinks or reading unsafe entries."""
    actual_files: dict[str, tuple[int, str]] = {}
    actual_dirs: set[str] = set()
    invalid_entries: list[str] = []
    inspection_errors: list[str] = []

    def walk_error(exc: OSError) -> None:
        raise ReleaseInspectionError(
            f"Cannot traverse {traversal_label} {root}: {exc}"
        ) from exc

    for walk_root, dirnames, filenames in os.walk(
        root, topdown=True, followlinks=False, onerror=walk_error
    ):
        root_path = Path(walk_root)
        kept_dirs = []
        for name in dirnames:
            path = root_path / name
            rel = path.relative_to(root).as_posix()
            try:
                st = path.lstat()
            except OSError as exc:
                inspection_errors.append(f"cannot inspect directory {rel}: {exc}")
                continue
            if stat.S_ISLNK(st.st_mode):
                invalid_entries.append(f"invalid symlink: {rel}")
            elif not stat.S_ISDIR(st.st_mode):
                invalid_entries.append(f"invalid non-directory: {rel}")
            else:
                actual_dirs.add(rel)
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in filenames:
            path = root_path / name
            rel = path.relative_to(root).as_posix()
            try:
                st = path.lstat()
            except OSError as exc:
                inspection_errors.append(f"cannot inspect file {rel}: {exc}")
                continue
            if stat.S_ISLNK(st.st_mode):
                invalid_entries.append(f"invalid symlink: {rel}")
            elif not stat.S_ISREG(st.st_mode):
                invalid_entries.append(f"invalid non-regular file: {rel}")
            else:
                try:
                    digest = _sha256_file(path)
                except OSError as exc:
                    inspection_errors.append(f"unreadable file: {rel}: {exc}")
                    continue
                actual_files[rel] = (stat.S_IMODE(st.st_mode), digest)
    return {
        "files": actual_files,
        "directories": actual_dirs,
        "invalid_entries": invalid_entries,
        "inspection_errors": inspection_errors,
    }


def _manifest_tree_differences(
    expected_files: dict, scan: dict, *, check_modes: bool
) -> list[str]:
    """Compare a scanned tree against manifest file entries."""
    expected_dirs: set[str] = set()
    for rel in expected_files:
        parts = rel.split("/")[:-1]
        for index in range(1, len(parts) + 1):
            expected_dirs.add("/".join(parts[:index]))
    actual_files = scan["files"]
    actual_dirs = scan["directories"]
    errors: list[str] = []
    for rel, entry in expected_files.items():
        if rel not in actual_files:
            errors.append(f"missing file: {rel}")
            continue
        mode, digest = actual_files[rel]
        if check_modes and f"{mode:04o}" != entry["mode"]:
            errors.append(f"modified mode: {rel}")
        if digest != entry["sha256"]:
            errors.append(f"modified content: {rel}")
    for rel in actual_files:
        if rel not in expected_files:
            errors.append(f"unexpected file: {rel}")
    for rel in actual_dirs:
        if rel not in expected_dirs:
            errors.append(f"unexpected directory: {rel}")
    return errors


def validate_release(
    release_dir: Path,
    manifest_path: Path,
    *,
    expected_commit: str | None = None,
) -> dict:
    """Validate a materialized release against its manifest, raising ReleaseError on any mismatch."""
    release_dir = Path(release_dir)
    manifest = _load_manifest(manifest_path)
    if expected_commit is not None:
        expected = expected_commit.lower()
        if manifest["commit"] != expected:
            raise ReleaseInvalidError(
                f"Release manifest commit {manifest['commit']} does not match {expected}"
            )
    try:
        dir_stat = release_dir.lstat()
    except FileNotFoundError as exc:
        raise ReleaseUnavailableError(f"Release directory is missing: {release_dir}") from exc
    except OSError as exc:
        raise ReleaseInspectionError(
            f"Cannot inspect release directory {release_dir}: {exc}"
        ) from exc
    if stat.S_ISLNK(dir_stat.st_mode) or not stat.S_ISDIR(dir_stat.st_mode):
        raise ReleaseInvalidError(f"Release path is not a directory: {release_dir}")

    scan = _scan_tree(release_dir, traversal_label="release directory")
    errors = list(scan["invalid_entries"])
    errors.extend(
        _manifest_tree_differences(manifest["files"], scan, check_modes=True)
    )
    if scan["inspection_errors"]:
        raise ReleaseInspectionError(
            f"Cannot inspect release {release_dir}: "
            + "; ".join(scan["inspection_errors"] + errors)
        )
    if errors:
        raise ReleaseInvalidError(f"Invalid release {release_dir}: " + "; ".join(errors))
    return manifest


def _cleanup_path(path: Path, *, is_dir: bool) -> str | None:
    """Remove a path created by this run; return a diagnostic if cleanup fails."""
    try:
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            return f"{path}: {exc}"
        if is_dir:
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as exc:
        return f"{path}: {exc}"
    return None


def materialize_release(
    *,
    repo_root: Path = REPO_ROOT,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    data_root: Path | None = None,
    commit: str | None = None,
) -> dict:
    """Materialize one committed Git snapshot into the data root, reusing only valid releases."""
    repo_root = Path(repo_root)
    root = Path(data_root) if data_root is not None else resolve_data_root(home=home, env=env)
    commit_sha = resolve_release_commit(repo_root, commit)
    warning_messages: list[str] = []
    if _checkout_is_dirty(repo_root):
        message = (
            f"Source checkout {repo_root} is dirty; materializing committed content only "
            f"({commit_sha})"
        )
        warnings.warn(message, RuntimeWarning, stacklevel=2)
        warning_messages.append(message)

    release_dir, manifest_path = release_paths(root, commit_sha)
    release_exists = _lexists_strict(release_dir)
    manifest_exists = _lexists_strict(manifest_path)
    if release_exists or manifest_exists:
        valid_shapes = (
            release_exists
            and manifest_exists
            and release_dir.is_dir()
            and not release_dir.is_symlink()
            and manifest_path.is_file()
            and not manifest_path.is_symlink()
        )
        if not valid_shapes:
            raise ReleaseError(
                f"Conflicting release paths exist for {commit_sha}; refusing to overwrite"
            )
        try:
            validate_release(release_dir, manifest_path, expected_commit=commit_sha)
        except ReleaseError as exc:
            raise ReleaseError(
                f"Existing release for {commit_sha} is invalid or corrupt; refusing to overwrite: {exc}"
            ) from exc
        return {
            "commit": commit_sha,
            "release_dir": release_dir,
            "manifest_path": manifest_path,
            "reused": True,
            "warnings": warning_messages,
        }

    releases_dir = release_dir.parent
    releases_dir.mkdir(parents=True, exist_ok=True)
    staging_dir: Path | None = Path(
        tempfile.mkdtemp(prefix=f".staging-{commit_sha}-", dir=str(releases_dir))
    )
    temp_manifest: Path | None = None
    try:
        files = _extract_git_archive(repo_root, commit_sha, staging_dir)
        manifest = {"schema": RELEASE_SCHEMA, "commit": commit_sha, "files": files}
        fd, temp_name = tempfile.mkstemp(
            prefix=f".manifest-{commit_sha}-", suffix=".json", dir=str(releases_dir)
        )
        temp_manifest = Path(temp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        validate_release(staging_dir, temp_manifest, expected_commit=commit_sha)
        if _lexists_strict(release_dir) or _lexists_strict(manifest_path):
            raise ReleaseError(
                f"Release paths appeared during staging for {commit_sha}; refusing to overwrite"
            )
        os.rename(staging_dir, release_dir)
        staging_dir = None
        try:
            os.replace(temp_manifest, manifest_path)
        except BaseException as exc:
            cleanup_failures: list[str] = []
            release_failure = _cleanup_path(release_dir, is_dir=True)
            if release_failure:
                cleanup_failures.append(release_failure)
            manifest_failure = _cleanup_path(temp_manifest, is_dir=False)
            temp_manifest = None
            if manifest_failure:
                cleanup_failures.append(manifest_failure)
            if cleanup_failures:
                raise ReleaseError(
                    f"Failed to publish release for {commit_sha}: {exc}; "
                    "cleanup failed, residual paths: "
                    + "; ".join(cleanup_failures)
                ) from exc
            raise
        temp_manifest = None
        return {
            "commit": commit_sha,
            "release_dir": release_dir,
            "manifest_path": manifest_path,
            "reused": False,
            "warnings": warning_messages,
        }
    except BaseException as exc:
        cleanup_failures = []
        if staging_dir is not None:
            staging_failure = _cleanup_path(staging_dir, is_dir=True)
            staging_dir = None
            if staging_failure:
                cleanup_failures.append(staging_failure)
        if temp_manifest is not None:
            manifest_failure = _cleanup_path(temp_manifest, is_dir=False)
            temp_manifest = None
            if manifest_failure:
                cleanup_failures.append(manifest_failure)
        if cleanup_failures:
            raise ReleaseError(
                f"Failed to materialize release for {commit_sha}: {exc}; "
                "cleanup failed, residual paths: "
                + "; ".join(cleanup_failures)
            ) from exc
        raise


def _targets(home: Path, bin_dir: Path | None, config_home: Path) -> tuple[Path, Path, Path, Path, Path, Path, Path]:
    resolved_bin = bin_dir if bin_dir is not None else (home / ".local" / "bin")
    cli_link = resolved_bin / "delegate-cli"
    chain_link = resolved_bin / "delegate-chain"
    codex_skill_link = home / ".agents" / "skills" / PLUGIN_NAME
    claude_skill_link = home / ".claude" / "skills" / PLUGIN_NAME
    # opencode also reads the two links above, unless OPENCODE_DISABLE_CLAUDE_CODE is set.
    opencode_skill_link = config_home / "opencode" / "skills" / PLUGIN_NAME
    # Read-only agent for opencode native subagents.
    opencode_reader_link = config_home / "opencode" / "agents" / "hybrid-reader.md"
    config_file = config_home / PLUGIN_NAME / "config.json"
    return (
        cli_link, chain_link, codex_skill_link, claude_skill_link, opencode_skill_link,
        opencode_reader_link, config_file,
    )


MANAGED_LINKS = (
    ("delegate_cli", "bin/delegate-cli"),
    ("delegate_chain", "bin/delegate-chain"),
    ("codex_skill", "skills/superpowers-hybrid"),
    ("claude_skill", "skills/superpowers-hybrid"),
    ("opencode_skill", "skills/superpowers-hybrid"),
    ("opencode_reader_agent", "opencode/agents/hybrid-reader.md"),
)


def _lexical_absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def _managed_links(
    targets: tuple[Path, ...],
    *,
    data_root: Path,
    repo_root: Path,
) -> list[dict]:
    (
        cli_link,
        chain_link,
        codex_link,
        claude_link,
        opencode_link,
        reader_link,
        _config_file,
    ) = targets
    paths = {
        "delegate_cli": cli_link,
        "delegate_chain": chain_link,
        "codex_skill": codex_link,
        "claude_skill": claude_link,
        "opencode_skill": opencode_link,
        "opencode_reader_agent": reader_link,
    }
    root = _lexical_absolute(data_root)
    repo = _lexical_absolute(repo_root)
    return [
        {
            "key": key,
            "path": paths[key],
            "rel": rel,
            "expected_target": str(root / "current" / rel),
            "legacy_source": repo / rel,
        }
        for key, rel in MANAGED_LINKS
    ]


def _legacy_target_matches(raw_target: object, source_path: Path) -> bool:
    """Recognize only the absolute resolved target the original installer wrote."""
    if not isinstance(raw_target, str) or not raw_target:
        return False
    if not Path(raw_target).is_absolute():
        return False
    try:
        expected = os.fspath(Path(source_path).resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        return False
    return raw_target == expected


def _inspect_path(path: Path) -> dict:
    """Inspect a path without treating filesystem errors as absence."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return {"kind": "missing", "raw_target": None, "error": None}
    except OSError as exc:
        return {"kind": "inspection_error", "raw_target": None, "error": str(exc)}
    if not stat.S_ISLNK(st.st_mode):
        return {"kind": "non_symlink", "raw_target": None, "error": None}
    try:
        raw = os.readlink(path)
    except OSError as exc:
        return {"kind": "inspection_error", "raw_target": None, "error": str(exc)}
    return {"kind": "symlink", "raw_target": raw, "error": None}


def _lexists_strict(path: Path) -> bool:
    """Return whether path exists lexically, raising ReleaseError on inspection errors."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ReleaseError(f"Cannot inspect {path}: {exc}") from exc
    return True


def _state_path(data_root: Path) -> Path:
    return Path(data_root) / STATE_FILENAME


def _validate_state_data(data: object, path: Path) -> dict:
    if not isinstance(data, dict):
        raise StateError(f"State file must contain a JSON object: {path}")
    expected = {"schema_version", "active_commit", "previous_commit"}
    keys = set(data.keys())
    if keys != expected:
        missing = sorted(expected - keys)
        unexpected = sorted(keys - expected)
        details: list[str] = []
        if missing:
            details.append("missing: " + ", ".join(missing))
        if unexpected:
            details.append("unexpected: " + ", ".join(unexpected))
        raise StateError(f"Invalid state structure in {path} ({'; '.join(details)})")
    schema = data["schema_version"]
    if type(schema) is not int or schema != STATE_SCHEMA:
        raise StateError(f"Unsupported state schema version in {path}: {schema!r}")
    active = data["active_commit"]
    if not isinstance(active, str) or not LOWER_COMMIT_RE.fullmatch(active):
        raise StateError(f"Invalid active_commit in state {path}: {active!r}")
    previous = data["previous_commit"]
    if previous is not None:
        if not isinstance(previous, str) or not LOWER_COMMIT_RE.fullmatch(previous):
            raise StateError(f"Invalid previous_commit in state {path}: {previous!r}")
    return {
        "schema_version": STATE_SCHEMA,
        "active_commit": active,
        "previous_commit": previous,
    }


def _parse_state_bytes(raw: bytes, path: Path) -> dict:
    """Decode and validate exact state.json bytes with duplicate-key rejection."""
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise StateError(f"State file is not valid UTF-8: {path}: {exc}") from exc

    def no_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise StateError(f"Duplicate key in state file {path}: {key!r}")
            result[key] = value
        return result

    try:
        data = json.loads(text, object_pairs_hook=no_duplicate_keys)
    except StateError:
        raise
    except json.JSONDecodeError as exc:
        raise StateError(f"Malformed state JSON in {path}: {exc}") from exc
    except (RecursionError, ValueError) as exc:
        raise StateError(f"Malformed state JSON in {path}: {exc}") from exc
    return _validate_state_data(data, path)


def _inspect_state(data_root: Path) -> dict:
    """Inspect state.json without following symlinks or treating errors as absence."""
    path = _state_path(data_root)
    try:
        st = path.lstat()
    except FileNotFoundError:
        return {
            "kind": "absent",
            "path": path,
            "state": None,
            "raw": None,
            "error": None,
        }
    except OSError as exc:
        return {
            "kind": "inspection_error",
            "path": path,
            "state": None,
            "raw": None,
            "error": str(exc),
        }
    if stat.S_ISLNK(st.st_mode):
        return {
            "kind": "invalid",
            "path": path,
            "state": None,
            "raw": None,
            "error": f"State file is a symlink, not a regular file: {path}",
        }
    if not stat.S_ISREG(st.st_mode):
        return {
            "kind": "invalid",
            "path": path,
            "state": None,
            "raw": None,
            "error": f"State file is not a regular file: {path}",
        }
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return {
            "kind": "inspection_error",
            "path": path,
            "state": None,
            "raw": None,
            "error": str(exc),
        }
    try:
        validated = _parse_state_bytes(raw, path)
    except StateError as exc:
        return {
            "kind": "invalid",
            "path": path,
            "state": None,
            "raw": raw,
            "error": str(exc),
        }
    return {
        "kind": "valid",
        "path": path,
        "state": validated,
        "raw": raw,
        "error": None,
    }


def _publish_state_bytes(state_path: Path, payload: bytes) -> None:
    """Atomically publish state.json bytes, flushing and syncing the temporary file."""
    temp_path: Path | None = None
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{state_path.name}.tmp-", dir=str(state_path.parent)
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fd = None
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if fd is not None:
                os.close(fd)
        os.replace(temp_path, state_path)
        temp_path = None
    except BaseException as exc:
        cleanup_failure: str | None = None
        if temp_path is not None:
            cleanup_failure = _cleanup_path(temp_path, is_dir=False)
        if cleanup_failure is not None:
            raise ReleaseError(
                f"Failed to publish state {state_path}: {exc}; "
                f"cleanup failed: {cleanup_failure}"
            ) from exc
        raise


def _serialize_state(state: dict, state_path: Path) -> bytes:
    """Validate and serialize state exactly as published to state.json."""
    validated = _validate_state_data(state, state_path)
    return (json.dumps(validated, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _publish_state(state_path: Path, state: dict) -> None:
    _publish_state_bytes(state_path, _serialize_state(state, state_path))


def _transaction_path(data_root: Path) -> Path:
    return Path(data_root) / TRANSACTION_FILENAME


def _decode_journal_state_snapshot(
    value: object, journal_path: Path, label: str
) -> dict:
    if not isinstance(value, dict):
        raise JournalInvalidError(
            f"{label.capitalize()} snapshot in transaction journal {journal_path} "
            "must be a JSON object"
        )
    expected = {"current_target", "state_bytes_b64"}
    keys = set(value.keys())
    if keys != expected:
        details: list[str] = []
        missing = sorted(expected - keys)
        unexpected = sorted(keys - expected)
        if missing:
            details.append("missing: " + ", ".join(missing))
        if unexpected:
            details.append("unexpected: " + ", ".join(unexpected))
        raise JournalInvalidError(
            f"Invalid {label} snapshot structure in transaction journal "
            f"{journal_path} ({'; '.join(details)})"
        )
    target = value["current_target"]
    if not isinstance(target, str):
        raise JournalInvalidError(
            f"Invalid {label} current_target in transaction journal "
            f"{journal_path}: {target!r}"
        )
    if _current_commit_from_target(target) is None:
        raise JournalInvalidError(
            f"Invalid {label} current_target in transaction journal "
            f"{journal_path}: {target!r}"
        )
    encoded = value["state_bytes_b64"]
    if not isinstance(encoded, str):
        raise JournalInvalidError(
            f"Invalid {label} state_bytes_b64 in transaction journal "
            f"{journal_path}: {encoded!r}"
        )
    if len(encoded) > MAX_JOURNAL_STATE_B64_LENGTH:
        raise JournalInvalidError(
            f"{label.capitalize()} state snapshot in transaction journal "
            f"{journal_path} exceeds maximum decoded size of "
            f"{MAX_STATE_SNAPSHOT_BYTES} bytes"
        )
    try:
        decoded = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeError) as exc:
        raise JournalInvalidError(
            f"Invalid Base64 in {label} state_bytes_b64 of transaction journal "
            f"{journal_path}: {exc}"
        ) from exc
    if base64.b64encode(decoded).decode("ascii") != encoded:
        raise JournalInvalidError(
            f"Noncanonical Base64 in {label} state_bytes_b64 of transaction journal "
            f"{journal_path}"
        )
    if len(decoded) > MAX_STATE_SNAPSHOT_BYTES:
        raise JournalInvalidError(
            f"{label.capitalize()} state snapshot in transaction journal "
            f"{journal_path} exceeds maximum decoded size of "
            f"{MAX_STATE_SNAPSHOT_BYTES} bytes"
        )
    return {
        "current_target": target,
        "state_bytes": decoded,
    }


def _validate_internal_journal_state_snapshot(
    value: object, journal_path: Path, label: str
) -> tuple[dict, dict]:
    """Validate an internal snapshot (exact state bytes) and its decoded state."""
    if not isinstance(value, dict):
        raise JournalInvalidError(
            f"{label.capitalize()} snapshot in transaction journal {journal_path} "
            "must be a JSON object"
        )
    expected = {"current_target", "state_bytes"}
    keys = set(value.keys())
    if keys != expected:
        details: list[str] = []
        missing = sorted(expected - keys)
        unexpected = sorted(keys - expected)
        if missing:
            details.append("missing: " + ", ".join(missing))
        if unexpected:
            details.append("unexpected: " + ", ".join(unexpected))
        raise JournalInvalidError(
            f"Invalid {label} snapshot structure in transaction journal "
            f"{journal_path} ({'; '.join(details)})"
        )
    target = value["current_target"]
    if not isinstance(target, str) or _current_commit_from_target(target) is None:
        raise JournalInvalidError(
            f"Invalid {label} current_target in transaction journal "
            f"{journal_path}: {target!r}"
        )
    raw = value["state_bytes"]
    if not isinstance(raw, bytes):
        raise JournalInvalidError(
            f"{label.capitalize()} state snapshot for transaction journal "
            f"{journal_path} must be bytes"
        )
    if len(raw) > MAX_STATE_SNAPSHOT_BYTES:
        raise JournalInvalidError(
            f"{label.capitalize()} state snapshot in transaction journal "
            f"{journal_path} exceeds maximum decoded size of "
            f"{MAX_STATE_SNAPSHOT_BYTES} bytes"
        )
    try:
        state = _parse_state_bytes(
            raw, Path(f"{journal_path} ({label} snapshot)")
        )
    except StateError as exc:
        raise JournalInvalidError(
            f"Invalid {label} state snapshot in transaction journal "
            f"{journal_path}: {exc}"
        ) from exc
    return {"current_target": target, "state_bytes": raw}, state


def _validate_journal_envelope(data: object, journal_path: Path) -> tuple[object, object]:
    if not isinstance(data, dict):
        raise JournalInvalidError(
            f"Transaction journal must contain a JSON object: {journal_path}"
        )
    expected = {"schema_version", "operation", "before", "after"}
    keys = set(data.keys())
    if keys != expected:
        details: list[str] = []
        missing = sorted(expected - keys)
        unexpected = sorted(keys - expected)
        if missing:
            details.append("missing: " + ", ".join(missing))
        if unexpected:
            details.append("unexpected: " + ", ".join(unexpected))
        raise JournalInvalidError(
            f"Invalid transaction journal structure in {journal_path} "
            f"({'; '.join(details)})"
        )
    schema = data["schema_version"]
    if type(schema) is not int or schema != TRANSACTION_SCHEMA:
        raise JournalInvalidError(
            f"Unsupported transaction journal schema version in "
            f"{journal_path}: {schema!r}"
        )
    operation = data["operation"]
    if not isinstance(operation, str) or operation not in TRANSACTION_OPERATIONS:
        raise JournalInvalidError(
            f"Unsupported transaction journal operation in {journal_path}: "
            f"{operation!r}"
        )
    return schema, operation


def _validate_internal_transaction_journal(data: object, path: Path) -> dict:
    """Validate the authoritative internal journal representation."""
    journal_path = Path(path)
    schema, operation = _validate_journal_envelope(data, journal_path)
    before, before_state = _validate_internal_journal_state_snapshot(
        data["before"], journal_path, "before"
    )
    after, after_state = _validate_internal_journal_state_snapshot(
        data["after"], journal_path, "after"
    )
    before_commit = _current_commit_from_target(before["current_target"])
    after_commit = _current_commit_from_target(after["current_target"])
    if before_commit != before_state["active_commit"]:
        raise JournalInvalidError(
            f"Before current_target {before['current_target']!r} does not match "
            f"state active_commit {before_state['active_commit']!r} in transaction "
            f"journal {journal_path}"
        )
    if after_commit != after_state["active_commit"]:
        raise JournalInvalidError(
            f"After current_target {after['current_target']!r} does not match "
            f"state active_commit {after_state['active_commit']!r} in transaction "
            f"journal {journal_path}"
        )
    if before_state["active_commit"] == after_state["active_commit"]:
        raise JournalInvalidError(
            f"Transaction journal {journal_path} does not change active_commit: "
            f"{before_state['active_commit']}"
        )
    if after_state["previous_commit"] != before_state["active_commit"]:
        raise JournalInvalidError(
            f"After previous_commit {after_state['previous_commit']!r} must equal "
            f"before active_commit {before_state['active_commit']!r} in transaction "
            f"journal {journal_path}"
        )
    return {
        "schema_version": schema,
        "operation": operation,
        "before": before,
        "after": after,
    }


def _validate_transaction_journal_data(data: object, path: Path) -> dict:
    """Validate schema version 1 wire journal data and return the internal form."""
    journal_path = Path(path)
    schema, operation = _validate_journal_envelope(data, journal_path)
    before = _decode_journal_state_snapshot(data["before"], journal_path, "before")
    after = _decode_journal_state_snapshot(data["after"], journal_path, "after")
    return _validate_internal_transaction_journal(
        {
            "schema_version": schema,
            "operation": operation,
            "before": before,
            "after": after,
        },
        journal_path,
    )


def _build_transaction_journal(
    operation: str,
    before_target: str,
    before_state_bytes: bytes,
    after_target: str,
    after_state_bytes: bytes,
    *,
    path: Path | None = None,
) -> dict:
    """Build and validate an internal journal from exact state bytes."""
    journal_path = Path(path) if path is not None else Path(TRANSACTION_FILENAME)
    return _validate_internal_transaction_journal(
        {
            "schema_version": TRANSACTION_SCHEMA,
            "operation": operation,
            "before": {
                "current_target": before_target,
                "state_bytes": before_state_bytes,
            },
            "after": {
                "current_target": after_target,
                "state_bytes": after_state_bytes,
            },
        },
        journal_path,
    )


def _serialize_transaction_journal(journal: dict, journal_path: Path) -> bytes:
    """Validate internal journal content and serialize the persistent wire format."""
    journal_path = Path(journal_path)
    validated = _validate_internal_transaction_journal(journal, journal_path)
    wire = {
        "schema_version": validated["schema_version"],
        "operation": validated["operation"],
        "before": {
            "current_target": validated["before"]["current_target"],
            "state_bytes_b64": base64.b64encode(
                validated["before"]["state_bytes"]
            ).decode("ascii"),
        },
        "after": {
            "current_target": validated["after"]["current_target"],
            "state_bytes_b64": base64.b64encode(
                validated["after"]["state_bytes"]
            ).decode("ascii"),
        },
    }
    payload = (
        json.dumps(wire, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    if len(payload) > MAX_JOURNAL_BYTES:
        raise JournalInvalidError(
            f"Transaction journal {journal_path} exceeds maximum size of "
            f"{MAX_JOURNAL_BYTES} bytes"
        )
    return payload


def _inspect_transaction_journal(data_root: Path) -> dict:
    """Inspect transaction.json read-only without following symlinks or using Git."""
    path = _transaction_path(data_root)
    try:
        st = path.lstat()
    except FileNotFoundError:
        return {
            "kind": "absent",
            "path": path,
            "journal": None,
            "raw": None,
            "error": None,
        }
    except OSError as exc:
        return {
            "kind": "inspection_error",
            "path": path,
            "journal": None,
            "raw": None,
            "error": str(exc),
        }
    if stat.S_ISLNK(st.st_mode):
        return {
            "kind": "invalid",
            "path": path,
            "journal": None,
            "raw": None,
            "error": f"Transaction journal is a symlink, not a regular file: {path}",
        }
    if not stat.S_ISREG(st.st_mode):
        return {
            "kind": "invalid",
            "path": path,
            "journal": None,
            "raw": None,
            "error": f"Transaction journal is not a regular file: {path}",
        }
    if st.st_size > MAX_JOURNAL_BYTES:
        return {
            "kind": "invalid",
            "path": path,
            "journal": None,
            "raw": None,
            "error": (
                f"Transaction journal {path} exceeds maximum size of "
                f"{MAX_JOURNAL_BYTES} bytes"
            ),
        }
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_JOURNAL_BYTES + 1)
    except OSError as exc:
        return {
            "kind": "inspection_error",
            "path": path,
            "journal": None,
            "raw": None,
            "error": str(exc),
        }
    if len(raw) > MAX_JOURNAL_BYTES:
        return {
            "kind": "invalid",
            "path": path,
            "journal": None,
            "raw": None,
            "error": (
                f"Transaction journal {path} exceeds maximum size of "
                f"{MAX_JOURNAL_BYTES} bytes"
            ),
        }
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        return {
            "kind": "invalid",
            "path": path,
            "journal": None,
            "raw": raw,
            "error": f"Transaction journal is not valid UTF-8: {path}: {exc}",
        }

    def no_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise JournalInvalidError(
                    f"Duplicate key in transaction journal {path}: {key!r}"
                )
            result[key] = value
        return result

    def reject_constant(token):
        raise JournalInvalidError(
            f"Invalid JSON constant in transaction journal {path}: {token}"
        )

    try:
        data = json.loads(
            text,
            object_pairs_hook=no_duplicate_keys,
            parse_constant=reject_constant,
        )
    except JournalInvalidError as exc:
        return {
            "kind": "invalid",
            "path": path,
            "journal": None,
            "raw": raw,
            "error": str(exc),
        }
    except json.JSONDecodeError as exc:
        return {
            "kind": "invalid",
            "path": path,
            "journal": None,
            "raw": raw,
            "error": f"Malformed transaction journal JSON in {path}: {exc}",
        }
    except (RecursionError, ValueError) as exc:
        return {
            "kind": "invalid",
            "path": path,
            "journal": None,
            "raw": raw,
            "error": f"Malformed transaction journal JSON in {path}: {exc}",
        }
    try:
        validated = _validate_transaction_journal_data(data, path)
    except JournalInvalidError as exc:
        return {
            "kind": "invalid",
            "path": path,
            "journal": None,
            "raw": raw,
            "error": str(exc),
        }
    return {
        "kind": "valid",
        "path": path,
        "journal": validated,
        "raw": raw,
        "error": None,
    }


def _sync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(directory, flags)
    sync_failure: BaseException | None = None
    try:
        os.fsync(fd)
    except BaseException as exc:
        sync_failure = exc
    close_failure: OSError | None = None
    try:
        os.close(fd)
    except OSError as exc:
        close_failure = exc
    if sync_failure is not None and close_failure is not None:
        raise OSError(
            f"{sync_failure}; directory descriptor close failed: {close_failure}"
        ) from sync_failure
    if sync_failure is not None:
        raise sync_failure
    if close_failure is not None:
        raise close_failure


def _sync_regular_file_read_only(path: Path) -> None:
    """Synchronize one regular file through a read-only, non-symlink descriptor."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    sync_failure: BaseException | None = None
    close_failure: OSError | None = None
    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise OSError(f"Refusing to synchronize non-regular file: {path}")
        os.fsync(fd)
    except BaseException as exc:
        sync_failure = exc
    finally:
        try:
            os.close(fd)
        except OSError as exc:
            close_failure = exc
    if sync_failure is not None:
        if close_failure is not None and isinstance(sync_failure, OSError):
            raise OSError(
                f"{sync_failure}; file descriptor close failed: {close_failure}"
            ) from sync_failure
        raise sync_failure
    if close_failure is not None:
        raise close_failure


def _publish_transaction_journal_bytes(journal_path: Path, payload: bytes) -> None:
    journal_path = Path(journal_path)
    temp_path: Path | None = None
    published = False
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{journal_path.name}.tmp-", dir=str(journal_path.parent)
        )
        temp_path = Path(temp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fd = None
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if fd is not None:
                os.close(fd)
        try:
            os.link(temp_path, journal_path)
        except FileExistsError as exc:
            raise JournalExistsError(
                f"Transaction journal already exists and was preserved: {journal_path}"
            ) from exc
        published = True
        cleanup_failure: str | None = None
        cleanup_error: OSError | None = None
        try:
            temp_path.unlink()
            temp_path = None
        except OSError as exc:
            cleanup_error = exc
            cleanup_failure = f"{temp_path}: {exc}"
        sync_failure: OSError | None = None
        try:
            _sync_directory(journal_path.parent)
        except OSError as exc:
            sync_failure = exc
        if sync_failure is not None and cleanup_failure is not None:
            raise JournalDurabilityError(
                f"Transaction journal was published to {journal_path}, but "
                f"parent directory synchronization failed and durability could "
                f"not be confirmed: {sync_failure}; temporary file cleanup "
                f"failed: {cleanup_failure}"
            ) from sync_failure
        if sync_failure is not None:
            raise JournalDurabilityError(
                f"Transaction journal was published to {journal_path}, but "
                f"parent directory synchronization failed and durability could "
                f"not be confirmed: {sync_failure}"
            ) from sync_failure
        if cleanup_failure is not None:
            raise JournalError(
                f"Transaction journal was published to {journal_path}, but "
                f"temporary file cleanup failed: {cleanup_failure}"
            ) from cleanup_error
    except BaseException as exc:
        if published:
            raise
        cleanup_failure = None
        if temp_path is not None:
            cleanup_failure = _cleanup_path(temp_path, is_dir=False)
        if cleanup_failure is not None:
            raise JournalError(
                f"Failed to publish transaction journal {journal_path}: {exc}; "
                f"cleanup failed: {cleanup_failure}"
            ) from exc
        raise


def _publish_transaction_journal(data_root: Path, journal: dict) -> bytes:
    """Validate and atomically publish a new transaction journal without overwrite."""
    journal_path = _transaction_path(data_root)
    payload = _serialize_transaction_journal(journal, journal_path)
    _publish_transaction_journal_bytes(journal_path, payload)
    return payload


def _transaction_status_from_inspection(inspected: dict) -> dict:
    """Project journal inspection into a read-only status summary without state bytes."""
    kind = inspected["kind"]
    result = {
        "path": str(inspected["path"]),
        "status": kind,
        "valid": kind == "valid",
        "operation": None,
        "before_commit": None,
        "after_commit": None,
    }
    if inspected.get("error") is not None:
        result["error"] = inspected["error"]
    if kind == "valid":
        journal = inspected["journal"]
        before_target = journal["before"]["current_target"]
        after_target = journal["after"]["current_target"]
        result.update(
            {
                "operation": journal["operation"],
                "before_commit": _current_commit_from_target(before_target),
                "after_commit": _current_commit_from_target(after_target),
                "before_current_target": before_target,
                "after_current_target": after_target,
            }
        )
    return result


def _transaction_status(data_root: Path) -> dict:
    return _transaction_status_from_inspection(
        _inspect_transaction_journal(data_root)
    )


def _transaction_mutation_guard(data_root: Path, command: str) -> dict:
    """Block lifecycle mutation whenever a transaction journal is present."""
    inspected = _inspect_transaction_journal(data_root)
    summary = _transaction_status_from_inspection(inspected)
    kind = inspected["kind"]
    if kind == "absent":
        return {"blocked": False, "transaction": {**summary, "blocked": False}}
    if kind == "valid":
        detail = (
            f"valid journal records {summary['operation']} from "
            f"{summary['before_commit']} to {summary['after_commit']}"
        )
    elif kind == "invalid":
        detail = f"invalid journal: {inspected['error']}"
    else:
        detail = f"journal inspection failed: {inspected['error']}"
    return {
        "blocked": True,
        "error": (
            f"Refusing {command}: pending transaction journal "
            f"{inspected['path']} blocks lifecycle mutation ({detail}); "
            "interrupted transaction recovery is not implemented"
        ),
        "transaction": {**summary, "blocked": True},
    }


def _recovery_journal_summary(inspected: dict) -> dict:
    """Project journal inspection into a read-only summary without payload bytes."""
    summary = _transaction_status_from_inspection(inspected)
    journal = {
        "path": summary["path"],
        "classification": summary["status"],
        "operation": summary["operation"],
        "before_commit": summary["before_commit"],
        "after_commit": summary["after_commit"],
        "before_current_target": summary.get("before_current_target"),
        "after_current_target": summary.get("after_current_target"),
    }
    if summary.get("error") is not None:
        journal["error"] = summary["error"]
    return journal


def _classify_recovery_current(
    current_path: Path,
    before_target: str | None,
    after_target: str | None,
) -> dict:
    """Classify the observed current symlink against exact journal target strings."""
    observed = _observe_current_pointer(current_path)
    entry = {
        "path": str(current_path),
        "classification": None,
        "observed_kind": observed["kind"],
        "raw_target": observed.get("target"),
    }
    if observed.get("error") is not None:
        entry["error"] = observed["error"]
    if observed["observation"] != "observed":
        entry["classification"] = "inspection_error"
        return entry
    kind = observed["kind"]
    if kind == "missing":
        entry["classification"] = "missing"
        return entry
    if kind != "symlink":
        entry["classification"] = "non_regular"
        return entry
    raw = observed["target"]
    if before_target is None:
        entry["classification"] = "observed"
    elif raw == before_target:
        entry["classification"] = "before"
    elif raw == after_target:
        entry["classification"] = "after"
    elif _current_commit_from_target(raw) is not None:
        entry["classification"] = "unknown"
    else:
        entry["classification"] = "foreign_symlink"
    return entry


def _classify_recovery_state(
    state_path: Path,
    before_bytes: bytes | None,
    after_bytes: bytes | None,
) -> dict:
    """Classify observed state bytes against exact journal snapshots without following symlinks."""
    observed = _observe_state_snapshot(state_path)
    entry = {
        "path": str(state_path),
        "classification": None,
        "observed_kind": observed["kind"],
        "sha256": None,
        "byte_length": None,
    }
    if observed.get("error") is not None:
        entry["error"] = observed["error"]
    raw = observed.get("bytes")
    if raw is not None:
        entry["sha256"] = hashlib.sha256(raw).hexdigest()
        entry["byte_length"] = len(raw)
    if observed["observation"] != "observed":
        entry["classification"] = "inspection_error"
        return entry
    kind = observed["kind"]
    if kind == "absent":
        entry["classification"] = "missing"
        return entry
    if kind == "symlink":
        entry["classification"] = "foreign_symlink"
        return entry
    if kind == "oversized":
        entry["classification"] = "oversized"
        return entry
    if kind != "regular":
        entry["classification"] = "non_regular"
        return entry
    if before_bytes is None:
        entry["classification"] = "observed"
    elif raw == before_bytes:
        entry["classification"] = "before"
    elif raw == after_bytes:
        entry["classification"] = "after"
    else:
        entry["classification"] = "unknown"
    return entry


def _classify_recovery_managed_links(specs: list[dict]) -> dict:
    """Check all managed links against the stable lexical ownership contract."""
    links: dict[str, dict] = {}
    errors: list[str] = []
    valid_count = 0
    has_inspection_error = False
    for spec in specs:
        path = Path(spec["path"])
        classified = _classify_managed_link(path, spec)
        kind = classified["kind"]
        entry = {
            "path": str(path),
            "classification": kind,
            "raw_target": classified.get("raw_target"),
            "expected_target": spec["expected_target"],
        }
        if classified.get("error") is not None:
            entry["error"] = classified["error"]
        if kind == "managed":
            valid_count += 1
        elif kind == "missing":
            errors.append(f"{spec['key']}: managed link {path} is missing")
        elif kind == "foreign":
            errors.append(
                f"{spec['key']}: managed link {path} is foreign "
                f"({classified.get('raw_target')!r})"
            )
        elif kind == "legacy":
            errors.append(
                f"{spec['key']}: managed link {path} is legacy; stable managed "
                "ownership is required"
            )
        elif kind == "non_symlink":
            errors.append(
                f"{spec['key']}: managed link {path} is a non-symlink path"
            )
        elif kind == "inspection_error":
            has_inspection_error = True
            errors.append(
                f"{spec['key']}: cannot inspect managed link {path}: "
                f"{classified.get('error')}"
            )
        else:
            errors.append(
                f"{spec['key']}: managed link {path} has unexpected state {kind!r}"
            )
        links[spec["key"]] = entry
    if not errors and valid_count == len(specs):
        status = "valid"
    elif has_inspection_error:
        status = "inspection_error"
    else:
        status = "invalid"
    return {
        "status": status,
        "valid": status == "valid",
        "expected_count": len(specs),
        "valid_count": valid_count,
        "links": links,
        "errors": errors,
    }


def _classify_recovery_release(data_root: Path, commit: str) -> dict:
    """Validate the release required by the matrix using existing release validation."""
    validated = _status_rollback_target(data_root, commit)
    status = "valid" if validated["status"] == "available" else validated["status"]
    entry = {
        "required": True,
        "commit": commit,
        "release_dir": validated.get("release_dir"),
        "manifest_path": validated.get("manifest_path"),
        "status": status,
        "valid": bool(validated.get("valid")),
    }
    if validated.get("error") is not None:
        entry["error"] = validated["error"]
    return entry


def _no_required_release() -> dict:
    return {
        "required": False,
        "commit": None,
        "release_dir": None,
        "manifest_path": None,
        "status": "not_required",
        "valid": False,
    }


def _resolve_recovery_context(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> tuple[Path, list[dict]]:
    if repo_root is None:
        repo_root = REPO_ROOT
    repo_root = Path(repo_root)
    home_dir, config_home = _resolve_home(home, env)
    data_root = resolve_data_root(home=home, env=env)
    targets = _targets(home_dir, bin_dir, config_home)
    specs = _managed_links(targets, data_root=data_root, repo_root=repo_root)
    return data_root, specs


def _classify_recovery_from_journal(
    data_root: Path,
    specs: list[dict],
    inspected_journal: dict,
) -> dict:
    """Classify fresh artifact observations against one captured journal inspection."""
    current_path = _current_path(data_root)
    state_path = _state_path(data_root)
    journal = _recovery_journal_summary(inspected_journal)
    journal_kind = journal["classification"]
    if journal_kind == "valid":
        internal = inspected_journal["journal"]
        before_target = internal["before"]["current_target"]
        after_target = internal["after"]["current_target"]
        before_bytes = internal["before"]["state_bytes"]
        after_bytes = internal["after"]["state_bytes"]
    else:
        before_target = None
        after_target = None
        before_bytes = None
        after_bytes = None

    current_entry = _classify_recovery_current(
        current_path, before_target, after_target
    )
    state_entry = _classify_recovery_state(
        state_path, before_bytes, after_bytes
    )
    managed_links = _classify_recovery_managed_links(specs)

    blocking_reasons: list[str] = []
    diagnostics: list[str] = []

    def block(reason: str) -> None:
        blocking_reasons.append(reason)
        diagnostics.append(reason)

    def note(message: str) -> None:
        diagnostics.append(message)

    application_state = None
    matrix_action = None
    required_commit = None

    if journal_kind == "absent":
        note(
            "No transaction journal is recorded; an absent journal does not "
            "establish installation health."
        )
    elif journal_kind == "invalid":
        block(
            f"Transaction journal {journal['path']} is invalid: "
            f"{journal.get('error')}"
        )
    elif journal_kind == "inspection_error":
        block(
            f"Cannot inspect transaction journal {journal['path']}: "
            f"{journal.get('error')}"
        )
    else:
        note(
            f"Valid {journal['operation']} journal records transaction "
            f"{journal['before_commit']} -> {journal['after_commit']}."
        )
        current_class = current_entry["classification"]
        state_class = state_entry["classification"]
        current_recognized = current_class in ("before", "after")
        state_recognized = state_class in ("before", "after")
        if not current_recognized:
            detail = current_entry.get("error")
            suffix = f" ({detail})" if detail else ""
            block(
                f"Current pointer {current_path} is {current_class}{suffix}; "
                "recovery requires an exact before or after target match"
            )
        if not state_recognized:
            detail = state_entry.get("error")
            suffix = f": {detail}" if detail else ""
            block(
                f"State file {state_path} is {state_class}{suffix}; recovery "
                "requires exact before or after state bytes"
            )
        if current_recognized and state_recognized:
            pair = (current_class, state_class)
            if pair == ("before", "before"):
                application_state = "not_applied"
                matrix_action = RECOVERY_ACTION_FINALIZE
                required_commit = journal["before_commit"]
            elif pair == ("after", "before"):
                application_state = "partially_applied"
                matrix_action = RECOVERY_ACTION_RESTORE_CURRENT
                required_commit = journal["before_commit"]
            elif pair == ("after", "after"):
                application_state = "applied"
                matrix_action = RECOVERY_ACTION_FINALIZE
                required_commit = journal["after_commit"]
            elif pair == ("before", "after"):
                application_state = "conflicting"
                block(
                    "Current pointer matches the before target while state "
                    "matches the after snapshot; conflicting recovery is blocked"
                )
            else:
                application_state = "indeterminate"
                block(
                    f"Unrecognized current/state classification pair: {pair!r}"
                )
            if application_state is not None:
                note(
                    f"Recovery matrix classification: {application_state}; "
                    f"matrix action: {matrix_action or 'blocked'}."
                )
        else:
            application_state = "indeterminate"

    if required_commit is not None:
        required_release = _classify_recovery_release(
            data_root, required_commit
        )
        if not required_release["valid"]:
            detail = required_release.get("error")
            suffix = f": {detail}" if detail else ""
            block(
                f"Required release {required_commit} is "
                f"{required_release['status']}{suffix}"
            )
        else:
            note(f"Required release {required_commit} is valid.")
    else:
        required_release = _no_required_release()

    if not managed_links["valid"]:
        if journal_kind == "valid":
            for message in managed_links["errors"]:
                block(f"Managed link ownership check failed: {message}")
        else:
            for message in managed_links["errors"]:
                note(f"Managed link observation: {message}")

    if journal_kind == "absent":
        action = RECOVERY_ACTION_NONE
    elif blocking_reasons:
        action = RECOVERY_ACTION_BLOCKED
    elif matrix_action is not None:
        action = matrix_action
    else:
        action = RECOVERY_ACTION_BLOCKED
        blocking_reasons.append(
            "No permitted recovery action could be determined from the "
            "journal and observed artifacts"
        )
        diagnostics.append(blocking_reasons[-1])

    note(
        "Read-only classification only; no recovery action was executed and "
        "a future executor must revalidate observations, the required "
        "release, and ownership before mutation."
    )
    return {
        "journal": journal,
        "current": current_entry,
        "state": state_entry,
        "before_commit": journal["before_commit"],
        "after_commit": journal["after_commit"],
        "application_state": application_state,
        "action": action,
        "blocked": bool(blocking_reasons),
        "blocking_reasons": blocking_reasons,
        "required_release": required_release,
        "managed_links": managed_links,
        "diagnostics": diagnostics,
    }


def classify_recovery(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> dict:
    """Read-only classification of an interrupted transaction recovery.

    This only inspects the journal, current pointer, state and managed links and
    validates the release required by the recovery matrix. It performs no
    mutation and does not call Git or any harness. An eventual executor must
    revalidate observations and ownership before mutation.
    """
    data_root, specs = _resolve_recovery_context(
        home=home,
        bin_dir=bin_dir,
        env=env,
        repo_root=repo_root,
    )
    inspected_journal = _inspect_transaction_journal(data_root)
    return _classify_recovery_from_journal(data_root, specs, inspected_journal)


def _recovery_artifact_summary(
    data_root: Path,
    specs: list[dict],
    *,
    required_commit: str | None = None,
    expected_current_target: str | None = None,
    expected_state_bytes: bytes | None = None,
    _internal: dict | None = None,
) -> dict:
    """Report read-only recovery artifacts without raw state bytes or Base64."""
    journal_inspection = _inspect_transaction_journal(data_root)
    if _internal is not None:
        _internal["journal_inspection"] = journal_inspection
    journal = _recovery_journal_summary(journal_inspection)
    raw_journal = journal_inspection.get("raw")
    journal["sha256"] = (
        hashlib.sha256(raw_journal).hexdigest()
        if isinstance(raw_journal, bytes)
        else None
    )
    journal["byte_length"] = (
        len(raw_journal) if isinstance(raw_journal, bytes) else None
    )

    current_path = _current_path(data_root)
    observed_current = _observe_current_pointer(current_path)
    current_entry = {
        "path": str(current_path),
        "observation": observed_current["observation"],
        "kind": observed_current["kind"],
        "target": observed_current.get("target"),
    }
    if observed_current.get("error") is not None:
        current_entry["error"] = observed_current["error"]
    if expected_current_target is not None:
        current_entry["expected_target"] = expected_current_target
        current_entry["matches_expected_target"] = bool(
            observed_current["observation"] == "observed"
            and observed_current["kind"] == "symlink"
            and observed_current["target"] == expected_current_target
        )

    state_path = _state_path(data_root)
    observed_state = _observe_state_snapshot(state_path)
    state_entry = {
        "path": str(state_path),
        "observation": observed_state["observation"],
        "kind": observed_state["kind"],
        "sha256": None,
        "byte_length": None,
    }
    raw_state = observed_state.get("bytes")
    if isinstance(raw_state, bytes):
        state_entry["sha256"] = hashlib.sha256(raw_state).hexdigest()
        state_entry["byte_length"] = len(raw_state)
    if observed_state.get("error") is not None:
        state_entry["error"] = observed_state["error"]
    if expected_state_bytes is not None:
        expected_sha = hashlib.sha256(expected_state_bytes).hexdigest()
        state_entry["expected_sha256"] = expected_sha
        state_entry["expected_byte_length"] = len(expected_state_bytes)
        state_entry["matches_expected_bytes"] = bool(
            observed_state["observation"] == "observed"
            and observed_state["kind"] == "regular"
            and raw_state == expected_state_bytes
        )

    if required_commit is not None:
        required_release = _classify_recovery_release(
            data_root, required_commit
        )
    else:
        required_release = _no_required_release()
    return {
        "journal": journal,
        "current": current_entry,
        "state": state_entry,
        "required_release": required_release,
        "managed_links": _classify_recovery_managed_links(specs),
    }


def _validate_recovery_observation(
    *,
    data_root: Path,
    specs: list[dict],
    captured_raw: bytes,
    captured_journal: dict,
    expected_action: str,
    expected_application_state: str,
    expected_current_class: str,
    expected_state_class: str,
    expected_current_target: str,
    expected_state_bytes: bytes,
    expected_commit: str,
) -> tuple[dict | None, dict, str | None]:
    """Revalidate one fresh observation against the captured journal transaction."""
    inspected = _inspect_transaction_journal(data_root)
    if inspected["kind"] != "valid":
        detail = inspected.get("error") or (
            f"transaction journal is {inspected['kind']}"
        )
        return None, inspected, f"transaction journal is no longer valid: {detail}"
    if inspected.get("raw") != captured_raw:
        return (
            None,
            inspected,
            "transaction journal bytes no longer match the captured journal "
            "transaction",
        )
    fresh_internal = inspected["journal"]
    if fresh_internal != captured_journal:
        return (
            None,
            inspected,
            "validated transaction journal content no longer matches the "
            "captured journal transaction",
        )
    classification = _classify_recovery_from_journal(
        data_root, specs, inspected
    )
    errors: list[str] = []
    if classification["blocked"]:
        errors.extend(classification.get("blocking_reasons") or [])
    if classification["action"] != expected_action:
        errors.append(
            f"fresh recovery action is {classification['action']!r}, "
            f"expected {expected_action!r}"
        )
    if classification["application_state"] != expected_application_state:
        errors.append(
            f"fresh recovery application state is "
            f"{classification['application_state']!r}, "
            f"expected {expected_application_state!r}"
        )
    current_entry = classification["current"]
    if current_entry["classification"] != expected_current_class:
        detail = current_entry.get("error")
        suffix = f": {detail}" if detail else ""
        errors.append(
            f"fresh current pointer classification is "
            f"{current_entry['classification']!r}{suffix}, "
            f"expected {expected_current_class!r}"
        )
    if current_entry.get("raw_target") != expected_current_target:
        errors.append(
            f"fresh current pointer target is "
            f"{current_entry.get('raw_target')!r}, "
            f"expected {expected_current_target!r}"
        )
    state_entry = classification["state"]
    if state_entry["classification"] != expected_state_class:
        detail = state_entry.get("error")
        suffix = f": {detail}" if detail else ""
        errors.append(
            f"fresh state classification is "
            f"{state_entry['classification']!r}{suffix}, "
            f"expected {expected_state_class!r}"
        )
    expected_sha = hashlib.sha256(expected_state_bytes).hexdigest()
    if (
        state_entry.get("sha256") != expected_sha
        or state_entry.get("byte_length") != len(expected_state_bytes)
    ):
        errors.append(
            "fresh state bytes do not match the expected state snapshot "
            f"(expected sha256 {expected_sha}, byte length "
            f"{len(expected_state_bytes)})"
        )
    required_release = classification["required_release"]
    if (
        not required_release.get("valid")
        or required_release.get("commit") != expected_commit
    ):
        detail = required_release.get("error")
        suffix = f": {detail}" if detail else ""
        errors.append(
            f"required release {expected_commit} is "
            f"{required_release.get('status')!r} (valid="
            f"{required_release.get('valid')!r}){suffix}"
        )
    if not classification["managed_links"].get("valid"):
        errors.extend(classification["managed_links"].get("errors") or [])
    if errors:
        return classification, inspected, "; ".join(errors)
    return classification, inspected, None


def execute_recovery(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> dict:
    """Execute one internal, serial recovery action from fresh observations."""
    data_root, specs = _resolve_recovery_context(
        home=home,
        bin_dir=bin_dir,
        env=env,
        repo_root=repo_root,
    )
    current_path = _current_path(data_root)
    state_path = _state_path(data_root)
    journal_path = _transaction_path(data_root)

    diagnostics: list[str] = []
    flags = {
        "current_publication_attempted": False,
        "current_publication_operation_confirmed": False,
        "current_sync_confirmed": False,
        "restored_current": False,
        "state_file_sync_confirmed": False,
        "state_dir_sync_confirmed": False,
        "journal_ownership_verified": False,
        "journal_removal_attempted": False,
        "journal_removal_operation_confirmed": False,
        "journal_removal_confirmed": False,
        "journal_removal_durability_confirmed": False,
        "journal_removed": False,
        "verified": False,
        "finalized": False,
        "mutated": False,
        "mutation_uncertain": False,
    }
    captured_raw: bytes | None = None
    before_journal_raw: bytes | None = None
    captured_journal: dict | None = None
    captured_operation: str | None = None
    captured_before_commit: str | None = None
    captured_after_commit: str | None = None
    expected_commit: str | None = None
    expected_current_target: str | None = None
    expected_state_bytes: bytes | None = None

    def make_result(
        *,
        status: str,
        ok: bool,
        action: str,
        blocked: bool,
        error: str | None,
        original_error: str | None,
        failure_stage: str | None,
        before: dict | None,
        intended_plan: dict | None,
    ) -> dict:
        observed_internal: dict = {}
        try:
            observed = _recovery_artifact_summary(
                data_root,
                specs,
                required_commit=expected_commit,
                expected_current_target=expected_current_target,
                expected_state_bytes=expected_state_bytes,
                _internal=observed_internal,
            )
        except Exception as exc:
            observed = {
                "error": f"Failed to observe recovery artifacts: {exc}",
                "journal": {
                    "path": str(journal_path),
                    "classification": "inspection_error",
                    "error": str(exc),
                },
                "current": {"path": str(current_path)},
                "state": {"path": str(state_path)},
                "required_release": _no_required_release(),
                "managed_links": {
                    "valid": False,
                    "errors": [f"cannot inspect managed links: {exc}"],
                },
            }
        observed_journal = observed.get("journal") or {}
        observed_current = observed.get("current") or {}
        observed_state = observed.get("state") or {}
        observed_kind = observed_journal.get("classification")
        present = (
            None
            if observed_kind in (None, "inspection_error")
            else observed_kind != "absent"
        )
        observation_errors: list[str] = []
        if observed.get("error") is not None:
            observation_errors.append(str(observed["error"]))
        if (
            observed_current.get("observation") == "unverifiable"
            and observed_current.get("error") is not None
        ):
            observation_errors.append(
                f"current observation failed: {observed_current['error']}"
            )
        if (
            observed_state.get("observation") == "unverifiable"
            and observed_state.get("error") is not None
        ):
            observation_errors.append(
                f"state observation failed: {observed_state['error']}"
            )
        if (
            observed_journal.get("classification") == "inspection_error"
            and observed_journal.get("error") is not None
        ):
            observation_errors.append(
                f"journal observation failed: {observed_journal['error']}"
            )

        before_data = before if isinstance(before, dict) else {}
        before_current = before_data.get("current") or {}
        before_journal = before_data.get("journal") or {}
        before_current_kind = before_current.get("observed_kind")
        before_current_target = before_current.get("raw_target")
        before_journal_kind = before_journal.get("classification")
        before_journal_known = before_journal_kind in (
            "absent",
            "valid",
            "invalid",
        )
        before_journal_present = before_journal_kind not in (
            None,
            "absent",
            "inspection_error",
        )
        observed_inspection = observed_internal.get("journal_inspection")
        observed_raw = (
            observed_inspection.get("raw")
            if isinstance(observed_inspection, dict)
            and isinstance(observed_inspection.get("raw"), bytes)
            else None
        )
        comparison_raw = (
            captured_raw
            if isinstance(captured_raw, bytes)
            else before_journal_raw
            if isinstance(before_journal_raw, bytes)
            else None
        )
        journal_inspection_unverifiable = bool(observed.get("error")) or (
            observed_kind in (None, "inspection_error")
        )
        if not before_journal_known or journal_inspection_unverifiable:
            journal_relation = "unverifiable"
            journal_observed_change = None
            journal_content_matches = None
        elif observed_kind == "absent":
            journal_content_matches = None
            if before_journal_kind == "absent":
                journal_relation = "absent"
                journal_observed_change = False
            else:
                journal_relation = "removed"
                journal_observed_change = True
        elif before_journal_kind == "absent":
            journal_relation = "newly_present"
            journal_observed_change = True
            journal_content_matches = (
                False if isinstance(comparison_raw, bytes) else None
            )
        elif isinstance(observed_raw, bytes) and isinstance(
            comparison_raw, bytes
        ):
            if observed_raw == comparison_raw:
                journal_relation = "unchanged"
                journal_observed_change = False
                journal_content_matches = True
            else:
                journal_relation = "changed"
                journal_observed_change = True
                journal_content_matches = False
        elif observed_kind != before_journal_kind:
            journal_relation = "changed"
            journal_observed_change = True
            journal_content_matches = None
        else:
            journal_relation = "unverifiable"
            journal_observed_change = None
            journal_content_matches = None

        current_observed_change: bool | None = None
        observed_current_matches_expected = bool(
            expected_current_target is not None
            and observed_current.get("observation") == "observed"
            and observed_current.get("kind") == "symlink"
            and observed_current.get("target") == expected_current_target
        )
        restored_current = False
        if flags["current_publication_attempted"]:
            if observed_current.get("observation") != "observed":
                flags["mutation_uncertain"] = True
            else:
                if (
                    before_current_kind == "symlink"
                    and before_current_target is not None
                ):
                    current_observed_change = not (
                        observed_current.get("kind") == "symlink"
                        and observed_current.get("target")
                        == before_current_target
                    )
                if observed_current_matches_expected:
                    restored_current = True
                    if current_observed_change is not False:
                        flags["mutated"] = True
                elif current_observed_change:
                    flags["mutated"] = True

        journal_removed = bool(
            flags["journal_removal_attempted"] and observed_kind == "absent"
        )
        journal_removal_confirmed = journal_removed
        if flags["journal_removal_attempted"]:
            if observed_kind == "absent":
                if before_journal_present:
                    flags["mutated"] = True
            elif journal_inspection_unverifiable:
                flags["mutation_uncertain"] = True
            elif (
                journal_observed_change
                and flags["journal_removal_operation_confirmed"]
            ):
                flags["mutated"] = True

        has_final_expectation = bool(
            action
            in (RECOVERY_ACTION_FINALIZE, RECOVERY_ACTION_RESTORE_CURRENT)
            and expected_current_target is not None
            and expected_state_bytes is not None
        )
        final_observation_mismatches: list[str] = []
        final_observation_ok = False
        if flags["finalized"] and has_final_expectation:
            if observed_current.get("observation") != "observed":
                current_final_ok = False
            else:
                current_final_ok = observed_current_matches_expected
                if not current_final_ok:
                    final_observation_mismatches.append(
                        f"final current pointer {current_path} observes "
                        f"{observed_current.get('kind')} target "
                        f"{observed_current.get('target')!r} instead of "
                        f"expected target {expected_current_target!r}"
                    )
            if observed_state.get("observation") != "observed":
                state_final_ok = False
            else:
                state_final_ok = bool(
                    observed_state.get("matches_expected_bytes")
                )
                if not state_final_ok:
                    final_observation_mismatches.append(
                        f"final state file {state_path} does not match the "
                        "expected state snapshot bytes"
                    )
            if observed_kind != "absent":
                journal_final_ok = False
                if not journal_inspection_unverifiable:
                    final_observation_mismatches.append(
                        f"final transaction journal {journal_path} is still "
                        f"present ({observed_kind})"
                    )
            else:
                journal_final_ok = True
            final_observation_ok = bool(
                current_final_ok
                and state_final_ok
                and journal_final_ok
                and not observation_errors
            )
            if (
                not final_observation_ok
                and not final_observation_mismatches
                and not observation_errors
            ):
                final_observation_mismatches.append(
                    "final recovery observation did not confirm the expected "
                    "artifacts"
                )

        finalized = bool(
            flags["finalized"]
            and flags["verified"]
            and flags["journal_removal_operation_confirmed"]
            and flags["journal_removal_durability_confirmed"]
            and final_observation_ok
        )

        if observation_errors:
            diagnostics.extend(observation_errors)
            if error is not None:
                additions = [
                    message
                    for message in observation_errors
                    if message not in error
                ]
                if additions:
                    error = f"{error}; " + "; ".join(additions)
            else:
                error = "; ".join(observation_errors)
                ok = False
                status = "error"
        if final_observation_mismatches:
            diagnostics.extend(final_observation_mismatches)
            if error is not None:
                additions = [
                    message
                    for message in final_observation_mismatches
                    if message not in error
                ]
                if additions:
                    error = f"{error}; " + "; ".join(additions)
            else:
                error = "; ".join(final_observation_mismatches)
                ok = False
                status = "error"

        journal_record = {
            "path": str(journal_path),
            "operation": captured_operation,
            "before_commit": captured_before_commit,
            "after_commit": captured_after_commit,
            "captured_sha256": (
                hashlib.sha256(captured_raw).hexdigest()
                if isinstance(captured_raw, bytes)
                else None
            ),
            "captured_byte_length": (
                len(captured_raw) if isinstance(captured_raw, bytes) else None
            ),
            "observed_sha256": observed_journal.get("sha256"),
            "observed_byte_length": observed_journal.get("byte_length"),
            "content_matches_captured": journal_content_matches,
            "observed_change": journal_relation,
            "ownership_verified": flags["journal_ownership_verified"],
            "removal_attempted": flags["journal_removal_attempted"],
            "removal_operation_confirmed": flags[
                "journal_removal_operation_confirmed"
            ],
            "removal_confirmed": journal_removal_confirmed,
            "removal_durability_confirmed": flags[
                "journal_removal_durability_confirmed"
            ],
            "removed": journal_removed,
            "present": present,
            "observed_classification": observed_kind,
            "observed_changed_from_before": journal_observed_change,
        }
        if observed_journal.get("error") is not None:
            journal_record["observation_error"] = observed_journal["error"]
        current_publication = {
            "attempted": flags["current_publication_attempted"],
            "operation_confirmed": flags[
                "current_publication_operation_confirmed"
            ],
            "published": restored_current,
            "observed": {
                "observation": observed_current.get("observation"),
                "kind": observed_current.get("kind"),
                "target": observed_current.get("target"),
                "matches_expected_target": observed_current_matches_expected,
                "changed_from_before": current_observed_change,
            },
            "directory_sync_confirmed": flags["current_sync_confirmed"],
            "durability_confirmed": flags["current_sync_confirmed"],
        }
        if observed_current.get("error") is not None:
            current_publication["observed"]["error"] = observed_current["error"]
        return {
            "ok": ok,
            "status": status,
            "action": action,
            "blocked": blocked,
            "finalized": finalized,
            "restored_current": restored_current,
            "mutated": flags["mutated"],
            "mutation_uncertain": flags["mutation_uncertain"],
            "error": error,
            "original_error": original_error,
            "failure_stage": failure_stage,
            "classification": before,
            "before": before,
            "intended": intended_plan,
            "observed": observed,
            "journal": journal_record,
            "state_synchronization": {
                "read_only": True,
                "state_file_confirmed": flags[
                    "state_file_sync_confirmed"
                ],
                "containing_directory_confirmed": flags[
                    "state_dir_sync_confirmed"
                ],
            },
            "current_publication": current_publication,
            "mutation_diagnostics": {
                "current_changed_from_before": current_observed_change,
                "journal_changed_from_before": journal_observed_change,
                "journal_change": journal_relation,
                "uncertain": flags["mutation_uncertain"],
                "observation_errors": observation_errors,
            },
            "diagnostics": diagnostics,
        }
    try:
        inspected = _inspect_transaction_journal(data_root)
        if isinstance(inspected.get("raw"), bytes):
            before_journal_raw = inspected["raw"]
        before_classification = _classify_recovery_from_journal(
            data_root, specs, inspected
        )
    except Exception as exc:
        return make_result(
            status="error",
            ok=False,
            action=RECOVERY_ACTION_BLOCKED,
            blocked=True,
            error=f"Failed to inspect recovery state: {exc}",
            original_error=str(exc),
            failure_stage="initial_inspection",
            before=None,
            intended_plan=None,
        )

    diagnostics.extend(before_classification.get("diagnostics") or [])
    before = before_classification
    action = before_classification["action"]

    if action == RECOVERY_ACTION_NONE:
        return make_result(
            status="no_action",
            ok=True,
            action=action,
            blocked=False,
            error=None,
            original_error=None,
            failure_stage=None,
            before=before,
            intended_plan={
                "action": action,
                "publish_current": False,
                "remove_journal": False,
                "rewrite_state": False,
            },
        )
    if action == RECOVERY_ACTION_BLOCKED or before_classification["blocked"]:
        blocking = before_classification.get("blocking_reasons") or []
        reason = "; ".join(blocking) if blocking else "recovery blocked"
        return make_result(
            status="blocked",
            ok=False,
            action=RECOVERY_ACTION_BLOCKED,
            blocked=True,
            error=reason,
            original_error=None,
            failure_stage=None,
            before=before,
            intended_plan={
                "action": RECOVERY_ACTION_BLOCKED,
                "publish_current": False,
                "remove_journal": False,
                "rewrite_state": False,
            },
        )

    if (
        inspected["kind"] != "valid"
        or not isinstance(inspected.get("journal"), dict)
        or not isinstance(inspected.get("raw"), bytes)
        or action
        not in (RECOVERY_ACTION_FINALIZE, RECOVERY_ACTION_RESTORE_CURRENT)
    ):
        reason = "actionable classification lacks a captured valid journal"
        return make_result(
            status="error",
            ok=False,
            action=RECOVERY_ACTION_BLOCKED,
            blocked=True,
            error=f"Refusing recovery before mutation: {reason}",
            original_error=reason,
            failure_stage="initial_capture",
            before=before,
            intended_plan=None,
        )

    captured_raw = inspected["raw"]
    captured_journal = inspected["journal"]
    captured_operation = captured_journal["operation"]
    captured_before_commit = before_classification["before_commit"]
    captured_after_commit = before_classification["after_commit"]
    application_state = before_classification["application_state"]

    if application_state == "applied":
        expected_current_class = "after"
        expected_state_class = "after"
        expected_current_target = captured_journal["after"]["current_target"]
        expected_state_bytes = captured_journal["after"]["state_bytes"]
        final_application_state = "applied"
    elif application_state in ("not_applied", "partially_applied"):
        expected_current_class = "before"
        expected_state_class = "before"
        expected_current_target = captured_journal["before"]["current_target"]
        expected_state_bytes = captured_journal["before"]["state_bytes"]
        final_application_state = "not_applied"
    else:
        reason = (
            f"unsupported application state {application_state!r} for "
            "execution"
        )
        return make_result(
            status="error",
            ok=False,
            action=RECOVERY_ACTION_BLOCKED,
            blocked=True,
            error=f"Refusing recovery before mutation: {reason}",
            original_error=reason,
            failure_stage="initial_capture",
            before=before,
            intended_plan=None,
        )
    expected_commit = _current_commit_from_target(expected_current_target)
    if expected_commit is None:
        reason = (
            f"expected current target {expected_current_target!r} does not "
            "name a release commit"
        )
        return make_result(
            status="error",
            ok=False,
            action=RECOVERY_ACTION_BLOCKED,
            blocked=True,
            error=f"Refusing recovery before mutation: {reason}",
            original_error=reason,
            failure_stage="initial_capture",
            before=before,
            intended_plan=None,
        )

    intended_plan = {
        "action": action,
        "application_state": application_state,
        "expected_current_target": expected_current_target,
        "expected_state_sha256": hashlib.sha256(
            expected_state_bytes
        ).hexdigest(),
        "expected_state_byte_length": len(expected_state_bytes),
        "required_release_commit": expected_commit,
        "publish_current": action == RECOVERY_ACTION_RESTORE_CURRENT,
        "remove_journal": True,
        "rewrite_state": False,
    }
    initial_expected_current_class = (
        "after"
        if application_state in ("applied", "partially_applied")
        else "before"
    )
    initial_expected_state_class = (
        "after" if application_state == "applied" else "before"
    )
    initial_current_target = (
        captured_journal["after"]["current_target"]
        if initial_expected_current_class == "after"
        else captured_journal["before"]["current_target"]
    )

    try:
        _, _, reason = _validate_recovery_observation(
            data_root=data_root,
            specs=specs,
            captured_raw=captured_raw,
            captured_journal=captured_journal,
            expected_action=action,
            expected_application_state=application_state,
            expected_current_class=initial_expected_current_class,
            expected_state_class=initial_expected_state_class,
            expected_current_target=initial_current_target,
            expected_state_bytes=expected_state_bytes,
            expected_commit=expected_commit,
        )
    except Exception as exc:
        reason = str(exc)
        return make_result(
            status="error",
            ok=False,
            action=action,
            blocked=True,
            error=f"Refusing recovery before mutation: {reason}",
            original_error=reason,
            failure_stage="pre_mutation_revalidation",
            before=before,
            intended_plan=intended_plan,
        )
    if reason is not None:
        return make_result(
            status="error",
            ok=False,
            action=action,
            blocked=True,
            error=f"Refusing recovery before mutation: {reason}",
            original_error=reason,
            failure_stage="pre_mutation_revalidation",
            before=before,
            intended_plan=intended_plan,
        )

    if action == RECOVERY_ACTION_RESTORE_CURRENT:
        flags["current_publication_attempted"] = True
        try:
            _publish_symlink(current_path, expected_current_target)
        except Exception as exc:
            return make_result(
                status="error",
                ok=False,
                action=action,
                blocked=False,
                error=(
                    f"Failed to restore current pointer {current_path} to "
                    f"{expected_current_target}: {exc}"
                ),
                original_error=str(exc),
                failure_stage="current_restoration_publication",
                before=before,
                intended_plan=intended_plan,
            )
        flags["current_publication_operation_confirmed"] = True
        flags["mutated"] = True
        try:
            _sync_directory(current_path.parent)
        except Exception as exc:
            return make_result(
                status="error",
                ok=False,
                action=action,
                blocked=False,
                error=(
                    f"Restored current pointer {current_path} to "
                    f"{expected_current_target}, but failed to synchronize "
                    f"directory {current_path.parent}: {exc}"
                ),
                original_error=str(exc),
                failure_stage="current_restoration_directory_sync",
                before=before,
                intended_plan=intended_plan,
            )
        flags["current_sync_confirmed"] = True

    try:
        _sync_regular_file_read_only(state_path)
    except Exception as exc:
        return make_result(
            status="error",
            ok=False,
            action=action,
            blocked=False,
            error=f"Failed to synchronize state file {state_path}: {exc}",
            original_error=str(exc),
            failure_stage="state_file_sync",
            before=before,
            intended_plan=intended_plan,
        )
    flags["state_file_sync_confirmed"] = True
    try:
        _sync_directory(state_path.parent)
    except Exception as exc:
        return make_result(
            status="error",
            ok=False,
            action=action,
            blocked=False,
            error=(
                f"Failed to synchronize state directory {state_path.parent}: "
                f"{exc}"
            ),
            original_error=str(exc),
            failure_stage="state_directory_sync",
            before=before,
            intended_plan=intended_plan,
        )
    flags["state_dir_sync_confirmed"] = True

    try:
        _, _, reason = _validate_recovery_observation(
            data_root=data_root,
            specs=specs,
            captured_raw=captured_raw,
            captured_journal=captured_journal,
            expected_action=RECOVERY_ACTION_FINALIZE,
            expected_application_state=final_application_state,
            expected_current_class=expected_current_class,
            expected_state_class=expected_state_class,
            expected_current_target=expected_current_target,
            expected_state_bytes=expected_state_bytes,
            expected_commit=expected_commit,
        )
    except Exception as exc:
        reason = str(exc)
        return make_result(
            status="error",
            ok=False,
            action=action,
            blocked=True,
            error=(
                "Final verification failed before journal removal: "
                f"{reason}"
            ),
            original_error=reason,
            failure_stage="pre_removal_verification",
            before=before,
            intended_plan=intended_plan,
        )
    if reason is not None:
        return make_result(
            status="error",
            ok=False,
            action=action,
            blocked=True,
            error=(
                "Final verification failed before journal removal: "
                f"{reason}"
            ),
            original_error=reason,
            failure_stage="pre_removal_verification",
            before=before,
            intended_plan=intended_plan,
        )
    flags["journal_ownership_verified"] = True
    flags["verified"] = True

    flags["journal_removal_attempted"] = True
    try:
        journal_path.unlink()
    except Exception as exc:
        return make_result(
            status="error",
            ok=False,
            action=action,
            blocked=False,
            error=(
                f"Failed to remove transaction journal {journal_path}: {exc}"
            ),
            original_error=str(exc),
            failure_stage="journal_removal",
            before=before,
            intended_plan=intended_plan,
        )
    flags["journal_removal_operation_confirmed"] = True
    flags["mutated"] = True
    try:
        _sync_directory(journal_path.parent)
    except Exception as exc:
        return make_result(
            status="error",
            ok=False,
            action=action,
            blocked=False,
            error=(
                f"Transaction journal {journal_path} was removed, but its "
                "removal durability could not be confirmed because directory "
                f"synchronization failed: {exc}"
            ),
            original_error=str(exc),
            failure_stage="journal_removal_directory_sync",
            before=before,
            intended_plan=intended_plan,
        )
    flags["journal_removal_durability_confirmed"] = True
    flags["finalized"] = True
    return make_result(
        status="finalized",
        ok=True,
        action=action,
        blocked=False,
        error=None,
        original_error=None,
        failure_stage=None,
        before=before,
        intended_plan=intended_plan,
    )


def _history_fields(state: dict) -> dict:
    """Describe inherited state history without rewriting it."""
    active = state["active_commit"]
    previous = state["previous_commit"]
    if previous is None:
        return {"history_status": "not_recorded"}
    if previous == active:
        return {
            "history_status": "redundant",
            "history_error": (
                f"State history is redundant: active_commit and previous_commit "
                f"are both {active}; preserving inherited state without rewriting"
            ),
        }
    return {"history_status": "recorded"}


def _plan_install_state(
    state_info: dict, current_info: dict, selected_commit: str
) -> dict:
    """Determine the state to publish for install, refusing unsafe history."""
    kind = state_info["kind"]
    path = state_info["path"]
    if kind == "inspection_error":
        raise StateError(
            f"Cannot inspect state file {path}: {state_info['error']}"
        )
    if kind == "invalid":
        raise StateError(
            f"Existing state file is invalid; refusing mutation: {state_info['error']}"
        )
    if kind == "absent":
        if current_info["state"] == "absent":
            desired = {
                "schema_version": STATE_SCHEMA,
                "active_commit": selected_commit,
                "previous_commit": None,
            }
            return {"action": "created", "state": desired, "previous": state_info}
        if current_info.get("commit") != selected_commit:
            raise StateError(
                f"Existing current pointer {current_info['path']} does not match "
                f"selected commit {selected_commit}; refusing adoption"
            )
        action = "adopted" if current_info.get("valid_release") else "created"
        desired = {
            "schema_version": STATE_SCHEMA,
            "active_commit": current_info["commit"],
            "previous_commit": None,
        }
        return {"action": action, "state": desired, "previous": state_info}

    state = state_info["state"]
    if current_info["state"] == "absent":
        raise StateError(
            f"State file {path} records active commit {state['active_commit']} but "
            "current pointer is absent; refusing orphaned state"
        )
    if current_info.get("commit") != state["active_commit"]:
        raise StateError(
            f"State file {path} active commit {state['active_commit']} does not match "
            f"current pointer commit {current_info.get('commit')}; refusing inconsistent state"
        )
    if state["active_commit"] != selected_commit:
        raise StateError(
            f"State file {path} active commit {state['active_commit']} does not match "
            f"selected commit {selected_commit}; refusing inconsistent state"
        )
    return {"action": "unchanged", "state": state, "previous": state_info}


def _release_failure_status(exc: ReleaseError, *, generic: str) -> str:
    """Map typed release errors to diagnostics without inspecting message text."""
    if isinstance(exc, ReleaseUnavailableError):
        return "unavailable"
    if isinstance(exc, ReleaseInvalidError):
        return "invalid"
    if isinstance(exc, ReleaseInspectionError):
        return "inspection_error"
    return generic


def _status_rollback_target(data_root: Path, previous_commit: str | None) -> dict:
    result = {
        "commit": previous_commit,
        "status": "not_recorded",
        "valid": False,
        "release_dir": None,
        "manifest_path": None,
    }
    if previous_commit is None:
        return result
    release_dir, manifest_path = release_paths(data_root, previous_commit)
    result["release_dir"] = str(release_dir)
    result["manifest_path"] = str(manifest_path)
    try:
        release_exists = _lexists_strict(release_dir)
        manifest_exists = _lexists_strict(manifest_path)
    except ReleaseError as exc:
        result["status"] = "inspection_error"
        result["error"] = str(exc)
        return result
    if not release_exists or not manifest_exists:
        result["status"] = "unavailable"
        return result
    try:
        validate_release(release_dir, manifest_path, expected_commit=previous_commit)
    except ReleaseError as exc:
        result["status"] = _release_failure_status(
            exc, generic="inspection_error"
        )
        result["error"] = str(exc)
        return result
    result["status"] = "available"
    result["valid"] = True
    return result


def _status_state(data_root: Path, current_info: dict, release_info: dict) -> dict:
    inspected = _inspect_state(data_root)
    path = inspected["path"]
    result = {
        "path": str(path),
        "status": "absent",
        "valid": False,
        "consistent": False,
        "active_commit": None,
        "previous_commit": None,
        "previous_commit_available": False,
        "rollback_target": {
            "commit": None,
            "status": "not_recorded",
            "valid": False,
            "release_dir": None,
            "manifest_path": None,
        },
    }
    kind = inspected["kind"]
    if kind == "absent":
        return result
    if kind == "invalid":
        result["status"] = "invalid"
        result["error"] = inspected["error"]
        result["rollback_target"]["status"] = "unknown"
        return result
    if kind == "inspection_error":
        result["status"] = "inspection_error"
        result["error"] = inspected["error"]
        result["rollback_target"]["status"] = "unknown"
        return result

    state = inspected["state"]
    result["valid"] = True
    result["active_commit"] = state["active_commit"]
    result["previous_commit"] = state["previous_commit"]
    result.update(_history_fields(state))
    current_commit = release_info.get("commit")
    current_owned = bool(current_info.get("owned")) and current_commit is not None
    consistent = current_owned and current_commit == state["active_commit"]
    result["consistent"] = consistent
    if consistent:
        result["status"] = "valid"
    else:
        result["status"] = "divergent"
        result["current_commit"] = current_commit
        if current_info.get("status") == "not_installed":
            result["divergence"] = "current_absent"
        elif current_info.get("status") == "inspection_error":
            result["divergence"] = "current_inspection_error"
        elif not current_owned:
            result["divergence"] = "current_not_owned"
        else:
            result["divergence"] = "commit_mismatch"
    rollback = _status_rollback_target(data_root, state["previous_commit"])
    if result.get("history_status") == "redundant":
        rollback.update(
            status="redundant_history",
            valid=False,
            error=result["history_error"],
        )
    result["rollback_target"] = rollback
    result["previous_commit_available"] = rollback["status"] == "available"
    return result


def _classify_managed_link(link_path: Path, spec: dict) -> dict:
    inspected = _inspect_path(link_path)
    kind = inspected["kind"]
    if kind != "symlink":
        return {
            "kind": kind,
            "raw_target": inspected["raw_target"],
            "error": inspected["error"],
            "legacy": False,
        }
    raw = inspected["raw_target"]
    if raw == spec["expected_target"]:
        return {"kind": "managed", "raw_target": raw, "error": None, "legacy": False}
    if _legacy_target_matches(raw, Path(spec["legacy_source"])):
        return {"kind": "legacy", "raw_target": raw, "error": None, "legacy": True}
    return {"kind": "foreign", "raw_target": raw, "error": None, "legacy": False}


def _classify_current_pointer(current_path: Path) -> dict:
    inspected = _inspect_path(current_path)
    kind = inspected["kind"]
    if kind == "missing":
        return {
            "kind": "absent",
            "raw_target": None,
            "commit": None,
            "error": None,
        }
    if kind != "symlink":
        return {
            "kind": kind,
            "raw_target": None,
            "commit": None,
            "error": inspected["error"],
        }
    raw = inspected["raw_target"]
    commit = _current_commit_from_target(raw)
    if commit is None:
        return {
            "kind": "foreign_symlink",
            "raw_target": raw,
            "commit": None,
            "error": None,
        }
    return {
        "kind": "owned",
        "raw_target": raw,
        "commit": commit,
        "error": None,
    }


def _current_commit_from_target(raw_target: object) -> str | None:
    if not isinstance(raw_target, str):
        return None
    prefix = "releases/"
    if not raw_target.startswith(prefix):
        return None
    commit = raw_target[len(prefix):]
    if not LOWER_COMMIT_RE.fullmatch(commit):
        return None
    return commit


def _current_path(data_root: Path) -> Path:
    return Path(data_root) / "current"


def _classify_current(data_root: Path, selected_commit: str) -> dict:
    current = _current_path(data_root)
    classified = _classify_current_pointer(current)
    kind = classified["kind"]
    if kind == "absent":
        return {
            "state": "absent",
            "path": current,
            "raw_target": None,
            "commit": None,
            "valid_release": False,
        }
    if kind == "inspection_error":
        raise ReleaseError(
            f"Cannot inspect current pointer {current}: {classified['error']}"
        )
    if kind == "non_symlink":
        raise FileExistsError(
            f"Existing path at {current} is not a managed current symlink. "
            "Refusing to overwrite."
        )
    if kind == "foreign_symlink":
        raise FileExistsError(
            f"Existing symlink at {current} points to an unowned target "
            f"({classified['raw_target']}). Refusing to overwrite."
        )
    raw = classified["raw_target"]
    commit = classified["commit"]
    release_dir, manifest_path = release_paths(data_root, commit)
    try:
        release_exists = _lexists_strict(release_dir)
        manifest_exists = _lexists_strict(manifest_path)
    except ReleaseError as exc:
        raise ReleaseError(
            f"Cannot inspect current release for {current} -> {raw}: {exc}"
        ) from exc
    if release_exists or manifest_exists:
        try:
            validate_release(release_dir, manifest_path, expected_commit=commit)
        except ReleaseError as exc:
            raise ReleaseError(
                f"Current release pointer {current} -> {raw} is invalid: {exc}"
            ) from exc
        if commit != selected_commit:
            raise ReleaseError(
                f"Refusing to install commit {selected_commit}: "
                f"valid current release {commit} is active"
            )
        valid_release = True
    else:
        if commit != selected_commit:
            raise ReleaseError(
                f"Refusing to install commit {selected_commit}: "
                f"current pointer {current} references missing release {commit}"
            )
        valid_release = False
    return {
        "state": "owned",
        "path": current,
        "raw_target": raw,
        "commit": commit,
        "valid_release": valid_release,
    }


def _classify_managed_links(specs: list[dict]) -> list[dict]:
    plan: list[dict] = []
    for spec in specs:
        path = Path(spec["path"])
        classified = _classify_managed_link(path, spec)
        kind = classified["kind"]
        if kind == "missing":
            plan.append({**spec, "action": "create", "previous_target": None})
        elif kind == "inspection_error":
            raise ReleaseError(
                f"Cannot inspect managed link {path}: {classified['error']}"
            )
        elif kind == "non_symlink":
            raise FileExistsError(
                f"Existing non-symlink path at {path}. Refusing to overwrite."
            )
        elif kind == "managed":
            plan.append(
                {
                    **spec,
                    "action": "unchanged",
                    "previous_target": classified["raw_target"],
                }
            )
        elif kind == "legacy":
            plan.append(
                {
                    **spec,
                    "action": "migrate",
                    "previous_target": classified["raw_target"],
                }
            )
        else:
            raise FileExistsError(
                f"Existing symlink at {path} points to an unowned target "
                f"({classified['raw_target']}). Refusing to overwrite."
            )
    return plan


def _create_temp_symlink(link_path: Path, target: str) -> Path:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(100):
        temp_path = link_path.parent / (
            f".{link_path.name}.tmp-{os.getpid()}-{secrets.token_hex(6)}"
        )
        try:
            temp_path.symlink_to(target)
            return temp_path
        except FileExistsError:
            continue
    raise OSError(f"Could not allocate a temporary symlink beside {link_path}")


def _publish_symlink(link_path: Path, target: str) -> None:
    temp_path: Path | None = None
    try:
        temp_path = _create_temp_symlink(link_path, target)
        os.replace(temp_path, link_path)
        temp_path = None
    except BaseException as exc:
        cleanup_failure: str | None = None
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_exc:
                cleanup_failure = f"{temp_path}: {cleanup_exc}"
        if cleanup_failure is not None:
            raise ReleaseError(
                f"Failed to publish symlink {link_path}: {exc}; "
                f"cleanup failed: {cleanup_failure}"
            ) from exc
        raise


def _create_missing_directories(
    directory: Path, created: list[Path]
) -> None:
    missing: list[Path] = []
    current = directory
    while True:
        try:
            current.lstat()
        except FileNotFoundError:
            missing.append(current)
            parent = current.parent
            if parent == current:
                raise
            current = parent
            continue
        except OSError as exc:
            raise ReleaseError(
                f"Cannot inspect configuration directory {current}: {exc}"
            ) from exc
        break
    for path in reversed(missing):
        path.mkdir()
        created.append(path)


def _open_new_config_file(config_file: Path) -> int:
    return os.open(
        config_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666
    )


def _write_all_fd(fd: int, data: bytes) -> None:
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("Short write while creating configuration file")
            view = view[written:]
    finally:
        os.close(fd)


def _apply_install_plan(
    *,
    current_action: bool,
    current_path: Path,
    current_target: str,
    previous_current: dict,
    link_plan: list[dict],
    config_init: bool = False,
    config_file: Path | None = None,
    state_path: Path | None = None,
    state_payload: dict | None = None,
    previous_state: dict | None = None,
) -> str:
    applied_links: list[dict] = []
    current_changed = False
    config_state = "skipped"
    config_created = False
    created_config_dirs: list[Path] = []
    state_changed = False
    try:
        if current_action:
            _publish_symlink(current_path, current_target)
            current_changed = True
        for item in link_plan:
            if item["action"] == "unchanged":
                continue
            _publish_symlink(Path(item["path"]), item["expected_target"])
            applied_links.append(item)
        if config_init:
            if config_file is None:
                raise ReleaseError("Configuration path is required for initialization")
            if _lexists_strict(config_file):
                config_state = "preserved_existing"
            else:
                _create_missing_directories(config_file.parent, created_config_dirs)
                try:
                    fd = _open_new_config_file(config_file)
                except FileExistsError:
                    config_state = "preserved_existing"
                else:
                    config_created = True
                    config_state = "created"
                    payload = (
                        json.dumps(DEFAULT_CONFIG, indent=2) + "\n"
                    ).encode("utf-8")
                    _write_all_fd(fd, payload)
        if state_payload is not None:
            if state_path is None:
                raise StateError("State path is required for publication")
            _publish_state(state_path, state_payload)
            state_changed = True
    except BaseException as exc:
        failures: list[str] = []
        if config_created:
            try:
                config_file.unlink()
            except FileNotFoundError:
                pass
            except BaseException as rollback_exc:
                failures.append(f"{config_file}: {rollback_exc}")
        for directory in reversed(created_config_dirs):
            try:
                directory.rmdir()
            except FileNotFoundError:
                pass
            except BaseException as rollback_exc:
                failures.append(f"{directory}: {rollback_exc}")
        for item in reversed(applied_links):
            path = Path(item["path"])
            previous = item["previous_target"]
            try:
                if previous is None:
                    state = _inspect_path(path)
                    if state["kind"] == "missing":
                        continue
                    if state["kind"] == "inspection_error":
                        raise OSError(
                            f"cannot inspect {path} during rollback: {state['error']}"
                        )
                    if state["kind"] == "non_symlink":
                        raise OSError(
                            f"unexpected non-symlink at {path} during rollback"
                        )
                    path.unlink()
                else:
                    _publish_symlink(path, previous)
            except BaseException as rollback_exc:
                failures.append(f"{path}: {rollback_exc}")
        if current_changed:
            try:
                if previous_current["state"] == "absent":
                    state = _inspect_path(current_path)
                    if state["kind"] == "missing":
                        pass
                    elif state["kind"] == "inspection_error":
                        raise OSError(
                            f"cannot inspect {current_path} during rollback: "
                            f"{state['error']}"
                        )
                    elif state["kind"] == "non_symlink":
                        raise OSError(
                            f"unexpected non-symlink at {current_path} during rollback"
                        )
                    else:
                        current_path.unlink()
                else:
                    _publish_symlink(
                        current_path, previous_current["raw_target"]
                    )
            except BaseException as rollback_exc:
                failures.append(f"{current_path}: {rollback_exc}")
        if state_changed and state_path is not None:
            try:
                if previous_state is not None and previous_state["kind"] == "absent":
                    state = _inspect_path(state_path)
                    if state["kind"] == "missing":
                        pass
                    elif state["kind"] == "inspection_error":
                        raise OSError(
                            f"cannot inspect {state_path} during rollback: "
                            f"{state['error']}"
                        )
                    else:
                        state_path.unlink()
                elif previous_state is not None and previous_state["kind"] == "valid":
                    _publish_state_bytes(state_path, previous_state["raw"])
                else:
                    raise OSError(
                        f"cannot restore state {state_path}: previous state unknown"
                    )
            except BaseException as rollback_exc:
                failures.append(f"{state_path}: {rollback_exc}")
        if failures:
            raise ReleaseError(
                f"Installation failed: {exc}; restoration incomplete; "
                "failed to restore: " + "; ".join(failures)
            ) from exc
        raise
    return config_state


def _preview_release(data_root: Path, commit: str) -> dict:
    release_dir, manifest_path = release_paths(data_root, commit)
    release_exists = _lexists_strict(release_dir)
    manifest_exists = _lexists_strict(manifest_path)
    if not release_exists and not manifest_exists:
        return {
            "release_dir": release_dir,
            "manifest_path": manifest_path,
            "status": "planned",
            "reused": False,
        }
    valid_shapes = (
        release_exists
        and manifest_exists
        and release_dir.is_dir()
        and not release_dir.is_symlink()
        and manifest_path.is_file()
        and not manifest_path.is_symlink()
    )
    if not valid_shapes:
        raise ReleaseError(
            f"Conflicting release paths exist for {commit}; refusing to overwrite"
        )
    try:
        validate_release(release_dir, manifest_path, expected_commit=commit)
    except ReleaseError as exc:
        raise ReleaseError(
            f"Existing release for {commit} is invalid or corrupt; "
            f"refusing to overwrite: {exc}"
        ) from exc
    return {
        "release_dir": release_dir,
        "manifest_path": manifest_path,
        "status": "valid",
        "reused": True,
    }


def _removal_entry(path: Path, status: str, error: str | None = None) -> dict:
    entry = {"path": str(path), "status": status}
    if error is not None:
        entry["error"] = error
    return entry


def _managed_link_removal_status(
    link_path: Path, spec: dict, *, dry_run: bool
) -> dict:
    classified = _classify_managed_link(link_path, spec)
    kind = classified["kind"]
    if kind == "missing":
        return _removal_entry(link_path, "absent")
    if kind == "inspection_error":
        return _removal_entry(
            link_path, "inspection_error", classified["error"]
        )
    if kind == "non_symlink":
        return _removal_entry(link_path, "skipped_non_symlink")
    if kind == "foreign":
        return _removal_entry(link_path, "skipped_foreign_symlink")
    if dry_run:
        return _removal_entry(link_path, "removed")
    try:
        link_path.unlink()
    except FileNotFoundError:
        return _removal_entry(link_path, "absent")
    except OSError as exc:
        return _removal_entry(link_path, "removal_error", str(exc))
    return _removal_entry(link_path, "removed")


def _remove_owned_current(current_path: Path, *, dry_run: bool) -> dict:
    classified = _classify_current_pointer(current_path)
    kind = classified["kind"]
    if kind == "absent":
        return _removal_entry(current_path, "absent")
    if kind == "inspection_error":
        return _removal_entry(
            current_path, "inspection_error", classified["error"]
        )
    if kind == "non_symlink":
        return _removal_entry(current_path, "skipped_non_symlink")
    if kind == "foreign_symlink":
        return _removal_entry(current_path, "skipped_foreign_symlink")
    if dry_run:
        return _removal_entry(current_path, "removed")
    try:
        current_path.unlink()
    except FileNotFoundError:
        return _removal_entry(current_path, "absent")
    except OSError as exc:
        return _removal_entry(current_path, "removal_error", str(exc))
    return _removal_entry(current_path, "removed")


def _remove_owned_state(
    state_path: Path, state_info: dict, *, dry_run: bool
) -> dict:
    kind = state_info["kind"]
    if kind == "absent":
        return _removal_entry(state_path, "absent")
    if kind == "inspection_error":
        return _removal_entry(state_path, "inspection_error", state_info["error"])
    if kind == "invalid":
        return _removal_entry(state_path, "invalid", state_info["error"])
    if dry_run:
        return _removal_entry(state_path, "removed")
    try:
        state_path.unlink()
    except FileNotFoundError:
        return _removal_entry(state_path, "absent")
    except OSError as exc:
        return _removal_entry(state_path, "removal_error", str(exc))
    return _removal_entry(state_path, "removed")


def _uninstall_preflight(data_root: Path, state_info: dict) -> dict:
    """Validate state/current consistency and metadata health before uninstall mutation."""
    kind = state_info["kind"]
    if kind == "invalid":
        return {
            "ok": False,
            "state_status": "invalid",
            "state_error": state_info["error"],
        }
    if kind == "inspection_error":
        return {
            "ok": False,
            "state_status": "inspection_error",
            "state_error": state_info["error"],
        }
    if kind == "absent":
        return {"ok": True}

    state = state_info["state"]
    current_path = _current_path(data_root)
    current = _classify_current_pointer(current_path)
    current_kind = current["kind"]
    if current_kind == "inspection_error":
        return {
            "ok": False,
            "state_status": "inspection_error",
            "state_error": (
                f"Cannot inspect current pointer {current_path}: {current['error']}"
            ),
            "current_status": "inspection_error",
            "current_error": current["error"],
        }
    if current_kind == "absent":
        return {
            "ok": False,
            "state_status": "divergent",
            "state_divergence": "current_absent",
            "state_error": (
                f"State file {state_info['path']} records active commit "
                f"{state['active_commit']} but current pointer {current_path} is absent; "
                "refusing orphaned state"
            ),
        }
    if current_kind in ("non_symlink", "foreign_symlink"):
        target_detail = (
            f" ({current['raw_target']})"
            if current.get("raw_target") is not None
            else ""
        )
        return {
            "ok": False,
            "state_status": "divergent",
            "state_divergence": "current_not_owned",
            "state_error": (
                f"State file {state_info['path']} records active commit "
                f"{state['active_commit']} but current pointer {current_path} is not "
                f"an owned release symlink{target_detail}; refusing divergent state"
            ),
        }
    if current["commit"] != state["active_commit"]:
        return {
            "ok": False,
            "state_status": "divergent",
            "state_divergence": "commit_mismatch",
            "state_error": (
                f"State file {state_info['path']} active commit {state['active_commit']} "
                f"does not match current pointer commit {current['commit']}; "
                "refusing divergent state"
            ),
        }
    return {"ok": True}


def _restore_removed_current(current_path: Path, original_target: str) -> dict:
    """Restore the exact previous current target only when the path is still absent."""
    inspected = _inspect_path(current_path)
    kind = inspected["kind"]
    if kind == "missing":
        try:
            _publish_symlink(current_path, original_target)
        except BaseException as exc:
            return _removal_entry(
                current_path,
                "restoration_error",
                f"Failed to restore current pointer to {original_target}: {exc}",
            )
        entry = _removal_entry(current_path, "restored")
        entry["target"] = original_target
        return entry
    if kind == "inspection_error":
        detail = f": {inspected['error']}"
    elif kind == "symlink":
        detail = f" ({inspected['raw_target']})"
    else:
        detail = ""
    return _removal_entry(
        current_path,
        "restoration_error",
        f"Refusing to overwrite existing path at {current_path}{detail} "
        "while restoring original current target",
    )


def _status_stable_release(data_root: Path) -> tuple[dict, dict, dict | None]:
    current_path = _current_path(data_root)
    current_info = {
        "path": str(current_path),
        "target": None,
        "owned": False,
        "status": "not_installed",
    }
    release_info = {
        "status": "not_installed",
        "valid": False,
        "commit": None,
        "release_dir": None,
        "manifest_path": None,
    }
    classified = _classify_current_pointer(current_path)
    kind = classified["kind"]
    if kind == "absent":
        return current_info, release_info, None
    if kind == "inspection_error":
        current_info["status"] = "inspection_error"
        current_info["error"] = classified["error"]
        release_info["status"] = "unknown"
        release_info["error"] = classified["error"]
        return current_info, release_info, None
    if kind == "non_symlink":
        current_info["status"] = "non_symlink_exists"
        release_info["status"] = "unavailable"
        return current_info, release_info, None
    raw = classified["raw_target"]
    current_info["target"] = raw
    if kind == "foreign_symlink":
        current_info["status"] = "foreign_symlink"
        release_info["status"] = "foreign_current"
        return current_info, release_info, None
    current_info["owned"] = True
    commit = classified["commit"]
    release_dir, manifest_path = release_paths(data_root, commit)
    release_info.update(
        {
            "commit": commit,
            "release_dir": str(release_dir),
            "manifest_path": str(manifest_path),
        }
    )
    try:
        release_exists = _lexists_strict(release_dir)
        manifest_exists = _lexists_strict(manifest_path)
    except ReleaseError as exc:
        current_info["status"] = "inspection_error"
        current_info["error"] = str(exc)
        release_info["status"] = "unknown"
        release_info["error"] = str(exc)
        return current_info, release_info, None
    if not release_exists and not manifest_exists:
        current_info["status"] = "broken_symlink"
        release_info["status"] = "missing"
        return current_info, release_info, None
    try:
        manifest = validate_release(
            release_dir, manifest_path, expected_commit=commit
        )
    except ReleaseError as exc:
        current_info["status"] = "invalid_release"
        release_info["status"] = "invalid"
        release_info["error"] = str(exc)
        return current_info, release_info, None
    current_info["status"] = "installed"
    release_info["status"] = "valid"
    release_info["valid"] = True
    return current_info, release_info, manifest


def _inspect_managed_link(link_path: Path, spec: dict) -> dict:
    info = {
        "path": str(link_path),
        "status": "not_installed",
        "owned": False,
        "target": None,
        "legacy": False,
    }
    classified = _classify_managed_link(link_path, spec)
    kind = classified["kind"]
    if kind == "missing":
        return info
    if kind == "inspection_error":
        info["status"] = "inspection_error"
        info["error"] = classified["error"]
        return info
    if kind == "non_symlink":
        info["status"] = "non_symlink_exists"
        return info
    raw = classified["raw_target"]
    info["target"] = raw
    if kind == "foreign":
        info["status"] = "foreign_symlink"
        return info
    info["legacy"] = kind == "legacy"
    info["owned"] = True
    try:
        if kind == "managed":
            os.stat(spec["expected_target"])
        else:
            os.stat(link_path)
    except FileNotFoundError:
        info["status"] = "broken_symlink"
    except OSError as exc:
        info["status"] = "inspection_error"
        info["error"] = str(exc)
    else:
        info["status"] = "installed"
    return info


def _default_agy_nonabsence_error() -> str | None:
    """Return an error unless PATH positively confirms no default agy entry."""
    path_value = os.environ.get("PATH", os.defpath)
    for raw_dir in path_value.split(os.pathsep):
        directory = raw_dir or os.curdir
        candidate = os.path.join(directory, "agy")
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return f"Cannot inspect Antigravity executable path {candidate}: {exc}"
        try:
            st = os.stat(candidate)
        except OSError as exc:
            return (
                f"Antigravity executable path {candidate} cannot be resolved: "
                f"{exc}"
            )
        if stat.S_ISREG(st.st_mode) and os.access(candidate, os.X_OK):
            continue
        return f"Antigravity executable path {candidate} is not executable"
    return None


def _agy_administrative_runner(
    *, agy_bin: str | None, home: Path | None, home_dir: Path
):
    """Resolve one administrative executable and command runner for a lifecycle call."""
    if agy_bin is not None:
        resolved_agy = agy_bin
        agy_resolution_error = None
    else:
        resolved_agy = shutil.which("agy")
        agy_resolution_error = (
            None
            if resolved_agy is not None
            else _default_agy_nonabsence_error()
        )
    agy_home = home_dir if home is not None else None

    def run_agy(args: list[str]) -> dict:
        if agy_bin is not None and not agy_bin:
            return {
                "status": "error",
                "command": [agy_bin, *args],
                "error": EMPTY_AGY_BIN_ERROR,
                "stderr": EMPTY_AGY_BIN_ERROR,
            }
        if resolved_agy is None:
            if agy_resolution_error is not None:
                return {
                    "status": "error",
                    "command": ["agy", *args],
                    "error": agy_resolution_error,
                    "stderr": agy_resolution_error,
                }
            return {
                "status": "skipped_missing_agy",
                "command": ["agy", *args],
            }
        return _run_agy(resolved_agy, args, dry_run=False, home=agy_home)

    return run_agy


def _run_agy(agy_bin: str | None, args: list[str], *, dry_run: bool, home: Path | None) -> dict:
    if agy_bin is not None and not agy_bin:
        return {
            "status": "error",
            "command": [agy_bin, *args],
            "error": EMPTY_AGY_BIN_ERROR,
            "stderr": EMPTY_AGY_BIN_ERROR,
        }
    resolved = agy_bin if agy_bin is not None else shutil.which("agy")
    if not resolved:
        return {"status": "skipped_missing_agy", "command": ["agy", *args]}
    cmd = [resolved, *args]
    if dry_run:
        return {"status": "dry_run", "command": cmd}
    env = None
    if home is not None:
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("XDG_") and key != "GEMINI_HOME"
        }
        env["HOME"] = str(home.resolve())
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=AGY_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        stderr = exc.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        return {
            "status": "error",
            "error": (
                f"Antigravity command timed out after "
                f"{AGY_COMMAND_TIMEOUT_SECONDS} seconds"
            ),
            "timed_out": True,
            "timeout_seconds": AGY_COMMAND_TIMEOUT_SECONDS,
            "command": cmd,
            "stdout": stdout.strip(),
            "stderr": stderr.strip(),
        }
    except OSError as exc:
        return {"status": "error", "command": cmd, "stderr": str(exc)}
    return {
        "status": "ok" if proc.returncode == 0 else "error",
        "exit_code": proc.returncode,
        "command": cmd,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _antigravity_trusted_home(
    home: Path | None, env: Mapping[str, str] | None
) -> tuple[Path | None, str | None]:
    """Resolve the HOME that the Antigravity subprocess and inspection both use."""
    if home is not None:
        try:
            resolved = Path(home).resolve()
        except (OSError, RuntimeError) as exc:
            return None, f"Cannot resolve explicit HOME for Antigravity inspection: {exc}"
        if not resolved.is_absolute():
            return None, "Explicit HOME for Antigravity inspection is not absolute"
        return resolved, None
    raw_home = os.environ.get("HOME")
    if not raw_home:
        return None, "HOME is not set for Antigravity subprocess and inspection"
    if env is not None and "HOME" in env and env["HOME"] != raw_home:
        return None, "HOME environment differs from the Antigravity subprocess HOME"
    home_path = Path(raw_home)
    if not home_path.is_absolute():
        return None, "HOME is not absolute for Antigravity subprocess and inspection"
    if ".." in home_path.parts or "." in home_path.parts:
        return None, "HOME is not normalized for Antigravity subprocess and inspection"
    if os.environ.get("GEMINI_HOME") or (
        env is not None and env.get("GEMINI_HOME")
    ):
        return None, "GEMINI_HOME override prevents trusted Antigravity path inspection"
    return home_path, None


def _inspect_trusted_plugin_path(trusted_home: Path) -> dict:
    """Inspect the trusted plugin path below HOME without following symlinks."""
    target = trusted_home.joinpath(*ANTIGRAVITY_PLUGIN_PATH_PARTS)
    current = trusted_home
    for index, part in enumerate(ANTIGRAVITY_PLUGIN_PATH_PARTS):
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            return {"state": "absent", "path": target, "diagnostics": []}
        except OSError as exc:
            return {
                "state": "inspection_error",
                "path": target,
                "diagnostics": [f"cannot inspect installed path {current}: {exc}"],
            }
        if stat.S_ISLNK(st.st_mode):
            return {
                "state": "unsafe",
                "path": target,
                "diagnostics": [
                    f"unexpected symlink in installed path: {current}"
                ],
            }
        is_last = index == len(ANTIGRAVITY_PLUGIN_PATH_PARTS) - 1
        if not is_last and not stat.S_ISDIR(st.st_mode):
            return {
                "state": "unsafe",
                "path": target,
                "diagnostics": [
                    f"unexpected non-directory in installed path: {current}"
                ],
            }
        if is_last and not stat.S_ISDIR(st.st_mode):
            return {
                "state": "unsafe",
                "path": target,
                "diagnostics": [
                    f"installed plugin path is not a directory: {current}"
                ],
            }
    return {"state": "present", "path": target, "diagnostics": []}


def _parse_antigravity_listing(stdout: str) -> tuple[list | None, str | None]:
    """Parse a plugin listing JSON array, rejecting duplicate object keys."""
    def no_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate key in plugin listing: {key!r}")
            result[key] = value
        return result

    def reject_constant(token):
        raise ValueError(f"Invalid JSON constant in plugin listing: {token}")

    try:
        data = json.loads(
            stdout,
            object_pairs_hook=no_duplicate_keys,
            parse_constant=reject_constant,
        )
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        return None, f"Invalid plugin listing JSON: {exc}"
    if not isinstance(data, list):
        return None, "Plugin listing must be a JSON array"
    for entry in data:
        if not isinstance(entry, dict):
            return None, "Plugin listing entries must be JSON objects"
    return data, None


def _antigravity_content_status(
    *,
    release_info: dict,
    transaction_info: dict,
    manifest: dict | None,
    path_info: dict,
) -> tuple[str, list[str]]:
    """Compare the verified installed plugin tree with the active release manifest."""
    if transaction_info.get("status") != "absent":
        return "unverified", [
            "local transaction journal prevents establishing an authoritative release"
        ]
    if not release_info.get("valid"):
        return "unverified", [
            f"active local release is not valid: {release_info.get('status')}"
        ]
    if manifest is None:
        return "unverified", ["active local release manifest is unavailable"]
    if manifest.get("commit") != release_info.get("commit"):
        return "unverified", ["active local release manifest commit does not match"]
    if path_info.get("state") != "present":
        return "unverified", path_info.get("diagnostics") or [
            "installed plugin path is not present"
        ]
    try:
        scan = _scan_tree(
            path_info["path"], traversal_label="installed plugin directory"
        )
    except ReleaseError as exc:
        return "unverified", [str(exc)]
    differences = _manifest_tree_differences(
        manifest["files"], scan, check_modes=False
    )
    problems = scan["invalid_entries"] + scan["inspection_errors"]
    if problems:
        return "unverified", problems + differences
    if differences:
        return "different", differences
    return "matching", []


def _antigravity_observe_plugin(
    agy_list: dict,
    *,
    home: Path | None,
    env: Mapping[str, str] | None,
    release_info: dict,
    transaction_info: dict,
    manifest: dict | None,
    allow_unknown_content: bool,
    include_identity: bool,
) -> dict:
    """Validate plugin identity and classify content and enabled state."""
    def observation(
        status: str,
        identity: str,
        content: str,
        enabled: bool | None,
        diagnostics: list[str] | None = None,
        entry: dict | None = None,
    ) -> dict:
        result = {
            "status": status,
            "identity": identity,
            "content": content,
            "enabled": enabled,
        }
        if include_identity and entry is not None:
            for key in ("source", "path", "version"):
                value = entry.get(key)
                if value is not None:
                    result[key] = value
        if diagnostics:
            result["diagnostics"] = diagnostics
        return result

    raw_status = agy_list.get("status")
    if raw_status == "skipped_missing_agy":
        return observation(
            "unavailable", "unknown", "unknown", None,
            ["Antigravity executable is not available"],
        )
    if raw_status != "ok":
        return observation(
            "error", "unknown", "unknown", None,
            ["Antigravity plugin listing failed"],
        )
    entries, parse_error = _parse_antigravity_listing(
        agy_list.get("stdout", "")
    )
    if parse_error is not None:
        return observation(
            "unverified", "unverified", "unknown", None, [parse_error]
        )
    trusted_home, home_error = _antigravity_trusted_home(home, env)
    if trusted_home is None:
        return observation(
            "unverified", "unverified", "unknown", None, [home_error]
        )
    trusted_root = trusted_home.joinpath(*ANTIGRAVITY_PLUGIN_PATH_PARTS)
    for entry in entries:
        if not isinstance(entry.get("name"), str):
            return observation(
                "unverified", "unverified", "unknown", None,
                ["Plugin listing entry name is not a string"],
            )
    matches = [entry for entry in entries if entry["name"] == PLUGIN_NAME]
    if len(matches) > 1:
        return observation(
            "unverified", "unverified", "unknown", None,
            ["Plugin listing contains duplicate matching entries"],
        )
    if not matches:
        path_info = _inspect_trusted_plugin_path(trusted_home)
        if path_info["state"] == "absent":
            return observation("not_installed", "unknown", "unknown", None)
        diagnostics = path_info["diagnostics"] or [
            f"residual installed plugin path exists: {path_info['path']}"
        ]
        return observation(
            "unverified", "unverified", "unknown", None, diagnostics
        )
    entry = matches[0]
    enabled = entry.get("enabled")
    enabled_valid = type(enabled) is bool
    problems: list[str] = []
    if entry.get("source") != "antigravity":
        problems.append("plugin source is not antigravity")
    path = entry.get("path")
    if not (isinstance(path, str) and path == str(trusted_root)):
        problems.append(
            "installed path does not match the trusted plugin location"
        )
    if not enabled_valid:
        problems.append("plugin enabled field is not a boolean")
    version = entry.get("version")
    if not (isinstance(version, str) and version.strip()):
        problems.append("plugin version is not a valid string")
    if problems:
        return observation(
            "unverified",
            "unverified",
            "unknown",
            enabled if enabled_valid else None,
            problems,
        )
    path_info = _inspect_trusted_plugin_path(trusted_home)
    if path_info["state"] != "present":
        if path_info["state"] == "absent":
            diagnostics = [
                f"listed plugin installed directory is missing: {path_info['path']}"
            ]
        else:
            diagnostics = path_info["diagnostics"] or [
                f"cannot establish installed plugin path: {path_info['path']}"
            ]
        return observation(
            "unverified", "unverified", "unknown", enabled, diagnostics
        )
    content_diagnostics: list[str] = []
    if (
        allow_unknown_content
        and not (release_info.get("valid") and manifest is not None)
    ):
        content = "unknown"
    else:
        content, content_diagnostics = _antigravity_content_status(
            release_info=release_info,
            transaction_info=transaction_info,
            manifest=manifest,
            path_info=path_info,
        )
    if not enabled:
        status = "disabled"
    elif content == "matching":
        status = "synchronized"
    elif content == "different":
        status = "out_of_sync"
    elif content == "unverified":
        status = "unverified"
    elif allow_unknown_content and content == "unknown":
        status = "verified"
    else:
        status = "unverified"
    return observation(
        status,
        "verified",
        content,
        enabled,
        content_diagnostics,
        entry=entry,
    )


def _antigravity_semantic_result(
    agy_list: dict,
    *,
    home: Path | None,
    env: Mapping[str, str] | None,
    release_info: dict,
    transaction_info: dict,
    manifest: dict | None,
) -> dict:
    """Classify administrative identity, content equivalence and enabled state."""
    return _antigravity_observe_plugin(
        agy_list,
        home=home,
        env=env,
        release_info=release_info,
        transaction_info=transaction_info,
        manifest=manifest,
        allow_unknown_content=False,
        include_identity=False,
    )


def _sync_agy_result(
    *,
    ok: bool,
    status: str,
    action: str,
    reason: str | None = None,
    active_commit: str | None = None,
    external_mutation_attempted: bool = False,
    before: dict | None = None,
    after: dict | None = None,
    release: dict | None = None,
    administrative: dict | None = None,
    error: str | None = None,
) -> dict:
    """Build the structured result shared by explicit and lifecycle sync calls."""
    result = {
        "ok": ok,
        "status": status,
        "action": action,
        "reason": reason,
        "active_commit": active_commit,
        "local_changed": False,
        "external_mutation_attempted": external_mutation_attempted,
        "before": before,
        "after": after,
        "release": release,
        "administrative": (
            {
                "initial_listing": None,
                "installation": None,
                "subsequent_listing": None,
            }
            if administrative is None
            else administrative
        ),
    }
    if error is not None:
        result["error"] = error
    return result


def _sync_agy_reason_from_journal(transaction: dict) -> str:
    status = transaction.get("status")
    if status == "valid":
        return "pending_transaction_journal"
    if status == "invalid":
        return "invalid_transaction_journal"
    if status == "inspection_error":
        return "transaction_journal_inspection_error"
    return "transaction_journal_blocked"


def sync_agy(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
    agy_bin: str | None = None,
    dry_run: bool = False,
    skip_agy_plugin: bool = False,
) -> dict:
    """Synchronize the Antigravity plugin from the validated active stable release."""
    administrative = {
        "initial_listing": None,
        "installation": None,
        "subsequent_listing": None,
    }
    if skip_agy_plugin:
        return _sync_agy_result(
            ok=True,
            status="skipped",
            action="none",
            reason="skipped_by_flag",
            administrative=administrative,
        )
    if repo_root is None:
        repo_root = REPO_ROOT
    home_dir, config_home = _resolve_home(home, env)
    data_root = resolve_data_root(home=home, env=env)
    targets = _targets(home_dir, bin_dir, config_home)
    specs = _managed_links(
        targets,
        data_root=data_root,
        repo_root=Path(repo_root),
    )
    guard = _transaction_mutation_guard(data_root, "sync-agy")
    if guard["blocked"]:
        return _sync_agy_result(
            ok=False,
            status="blocked",
            action="none",
            reason=_sync_agy_reason_from_journal(guard["transaction"]),
            administrative=administrative,
            error=guard["error"],
        )
    preflight = _switch_preflight(data_root, specs)
    if not preflight["ok"]:
        release_entry = preflight.get("release_entry") or {}
        state_entry = preflight.get("state_entry") or {}
        return _sync_agy_result(
            ok=False,
            status="blocked",
            action="none",
            reason=preflight.get("reason", "local_preflight_failed"),
            active_commit=release_entry.get("commit")
            or state_entry.get("active_commit"),
            release=dict(release_entry) if release_entry else None,
            administrative=administrative,
            error=preflight["error"],
        )
    release_entry = preflight["release_entry"]
    release = dict(release_entry)
    manifest = preflight["manifest"]
    active_commit = release_entry["commit"]
    transaction_info = guard["transaction"]
    if dry_run:
        return _sync_agy_result(
            ok=True,
            status="dry_run",
            action="inspect_then_sync_if_required",
            active_commit=active_commit,
            release=release,
            administrative=administrative,
        )

    run_agy = _agy_administrative_runner(
        agy_bin=agy_bin, home=home, home_dir=home_dir
    )

    def classify(agy_result: dict) -> dict:
        return _antigravity_semantic_result(
            agy_result,
            home=home,
            env=env,
            release_info=release_entry,
            transaction_info=transaction_info,
            manifest=manifest,
        )

    list_args = ["plugin", "list", "--json"]
    administrative["initial_listing"] = run_agy(list_args)
    before = classify(administrative["initial_listing"])
    initial_status = before["status"]
    if initial_status == "synchronized":
        return _sync_agy_result(
            ok=True,
            status="no_op",
            action="none",
            active_commit=active_commit,
            before=before,
            release=release,
            administrative=administrative,
        )
    if initial_status == "disabled":
        return _sync_agy_result(
            ok=False,
            status="blocked",
            action="none",
            reason="plugin_disabled",
            active_commit=active_commit,
            before=before,
            release=release,
            administrative=administrative,
        )
    if initial_status == "unverified":
        return _sync_agy_result(
            ok=False,
            status="blocked",
            action="none",
            reason="plugin_unverified",
            active_commit=active_commit,
            before=before,
            release=release,
            administrative=administrative,
            error="; ".join(before.get("diagnostics", [])) or None,
        )
    if initial_status == "skipped_by_flag":
        return _sync_agy_result(
            ok=True,
            status="skipped",
            action="none",
            reason="skipped_by_flag",
            active_commit=active_commit,
            before=before,
            release=release,
            administrative=administrative,
        )
    if initial_status == "unavailable":
        return _sync_agy_result(
            ok=False,
            status="unavailable",
            action="none",
            reason="antigravity_unavailable",
            active_commit=active_commit,
            before=before,
            release=release,
            administrative=administrative,
            error="; ".join(before.get("diagnostics", [])) or None,
        )
    if initial_status == "error":
        reason = (
            "antigravity_listing_timeout"
            if administrative["initial_listing"].get("timed_out")
            else "antigravity_listing_failed"
        )
        return _sync_agy_result(
            ok=False,
            status="error",
            action="none",
            reason=reason,
            active_commit=active_commit,
            before=before,
            release=release,
            administrative=administrative,
            error=(
                administrative["initial_listing"].get("error")
                or "; ".join(before.get("diagnostics", []))
                or None
            ),
        )
    if initial_status not in ("not_installed", "out_of_sync"):
        return _sync_agy_result(
            ok=False,
            status="blocked",
            action="none",
            reason="unexpected_plugin_state",
            active_commit=active_commit,
            before=before,
            release=release,
            administrative=administrative,
            error=f"Unexpected Antigravity semantic status: {initial_status}",
        )

    action = "install" if initial_status == "not_installed" else "replace"
    release_dir = _lexical_absolute(Path(release_entry["release_dir"]))
    external_mutation_attempted = True
    administrative["installation"] = run_agy(
        ["plugin", "install", str(release_dir)]
    )
    installation = administrative["installation"]
    administrative["subsequent_listing"] = run_agy(list_args)
    after = classify(administrative["subsequent_listing"])

    if installation.get("status") != "ok":
        if installation.get("timed_out"):
            reason = "installation_timeout"
        elif installation.get("status") == "skipped_missing_agy":
            reason = "installation_unavailable"
        else:
            reason = "installation_failed"
        return _sync_agy_result(
            ok=False,
            status="error",
            action=action,
            reason=reason,
            active_commit=active_commit,
            external_mutation_attempted=external_mutation_attempted,
            before=before,
            after=after,
            release=release,
            administrative=administrative,
            error=installation.get("error")
            or "; ".join(before.get("diagnostics", []))
            or None,
        )
    if after["status"] != "synchronized":
        reason = (
            "post_install_listing_failed"
            if after["status"] == "error"
            else f"post_install_{after['status']}"
        )
        return _sync_agy_result(
            ok=False,
            status="error",
            action=action,
            reason=reason,
            active_commit=active_commit,
            external_mutation_attempted=external_mutation_attempted,
            before=before,
            after=after,
            release=release,
            administrative=administrative,
            error=(
                "; ".join(after.get("diagnostics", []))
                or "Post-install verification did not observe synchronized content"
            ),
        )
    return _sync_agy_result(
        ok=True,
        status="synchronized",
        action=action,
        active_commit=active_commit,
        external_mutation_attempted=external_mutation_attempted,
        before=before,
        after=after,
        release=release,
        administrative=administrative,
    )


def _antigravity_uninstall_observation(
    agy_list: dict,
    *,
    home: Path | None,
    env: Mapping[str, str] | None,
    release_info: dict | None = None,
    transaction_info: dict | None = None,
    manifest: dict | None = None,
) -> dict:
    """Validate Antigravity plugin identity for uninstall without using local state."""
    return _antigravity_observe_plugin(
        agy_list,
        home=home,
        env=env,
        release_info=release_info or {},
        transaction_info=transaction_info or {"status": "absent"},
        manifest=manifest,
        allow_unknown_content=True,
        include_identity=True,
    )


def _antigravity_identity_signature(observation: dict | None) -> tuple | None:
    if not isinstance(observation, dict):
        return None
    if observation.get("identity") != "verified":
        return None
    return (
        observation.get("source"),
        observation.get("path"),
        observation.get("version"),
    )


def _uninstall_agy_result(
    *,
    ok: bool,
    status: str,
    action: str,
    reason: str | None = None,
    active_commit: str | None = None,
    release: dict | None = None,
    external_mutation_attempted: bool = False,
    before: dict | None = None,
    recheck: dict | None = None,
    after: dict | None = None,
    administrative: dict | None = None,
    error: str | None = None,
) -> dict:
    """Build the structured Antigravity result for uninstall."""
    result = {
        "ok": ok,
        "status": status,
        "action": action,
        "reason": reason,
        "active_commit": active_commit,
        "local_changed": False,
        "external_mutation_attempted": external_mutation_attempted,
        "before": before,
        "recheck": recheck,
        "after": after,
        "release": release,
        "administrative": (
            {
                "initial_listing": None,
                "recheck_listing": None,
                "uninstallation": None,
                "subsequent_listing": None,
            }
            if administrative is None
            else administrative
        ),
    }
    if error is not None:
        result["error"] = error
    return result


def _uninstall_agy_blocked_by_local_result(
    *,
    skip_agy_plugin: bool,
    active_commit: str | None = None,
    release: dict | None = None,
    before: dict | None = None,
    administrative: dict | None = None,
) -> dict:
    if skip_agy_plugin:
        return _uninstall_agy_result(
            ok=True,
            status="skipped_by_flag",
            action="none",
            reason="skipped_by_flag",
            active_commit=active_commit,
            release=release,
        )
    return _uninstall_agy_result(
        ok=False,
        status="not_attempted",
        action="none",
        reason="local_failure",
        active_commit=active_commit,
        release=release,
        before=before,
        administrative=administrative,
    )


def _finalize_uninstall_result(
    local_result: dict,
    *,
    local_changed: bool | None,
    agy_result: dict,
    agy_bin: str | None,
    active_commit: str | None = None,
) -> dict:
    """Combine local uninstall completion with independent Antigravity removal."""
    local_ok = local_result.get("ok") is True
    optional_absence = _optional_uninstall_antigravity_absence(
        agy_result, agy_bin=agy_bin
    )
    result = dict(local_result)
    result["ok"] = bool(
        local_ok and (bool(agy_result.get("ok")) or optional_absence)
    )
    result["local_ok"] = local_ok
    result["local_changed"] = local_changed
    result["active_commit"] = active_commit
    result["antigravity_plugin"] = agy_result
    result["antigravity_mutation_attempted"] = bool(
        agy_result.get("external_mutation_attempted")
    )
    result["antigravity_skipped"] = agy_result.get("status") == "skipped_by_flag"
    result["antigravity_optional_absence"] = optional_absence
    return result


def _uninstall_path_observation(path: Path) -> object | None:
    inspected = _inspect_path(path)
    kind = inspected["kind"]
    if kind == "inspection_error":
        return None
    if kind == "symlink":
        return (kind, inspected["raw_target"])
    return (kind,)


def _uninstall_state_observation(state_info: dict) -> object | None:
    kind = state_info["kind"]
    if kind == "inspection_error":
        return None
    if kind == "absent":
        return (kind,)
    return (kind, state_info.get("raw"), state_info.get("error"))


def _uninstall_local_changed(
    before: dict[str, object | None],
    after: dict[str, object | None],
    *,
    dry_run: bool,
) -> bool | None:
    if dry_run:
        return False
    changes: list[bool | None] = []
    for key, before_observation in before.items():
        after_observation = after.get(key)
        if before_observation is None or after_observation is None:
            changes.append(None)
        else:
            changes.append(before_observation != after_observation)
    return _combined_local_changes(*changes)


def _uninstall_release_context(
    data_root: Path,
) -> tuple[dict, dict | None, str | None, dict | None]:
    """Capture validated active-release context before local uninstall mutation."""
    try:
        _current_info, release_info, manifest = _status_stable_release(data_root)
    except Exception as exc:
        release_info = {
            "status": "inspection_error",
            "valid": False,
            "commit": None,
            "release_dir": None,
            "manifest_path": None,
            "error": str(exc),
        }
        manifest = None
    commit = release_info.get("commit")
    active_commit = (
        commit
        if isinstance(commit, str) and LOWER_COMMIT_RE.fullmatch(commit)
        else None
    )
    release = dict(release_info) if active_commit is not None else None
    return release_info, manifest, active_commit, release


def _optional_uninstall_antigravity_absence(
    agy_result: dict, *, agy_bin: str | None
) -> bool:
    """Recognize only default-lookup absence as optional for uninstall."""
    if agy_bin is not None:
        return False
    administrative = agy_result.get("administrative")
    if not isinstance(administrative, dict):
        return False
    initial = administrative.get("initial_listing")
    before = agy_result.get("before")
    return bool(
        agy_result.get("ok") is False
        and agy_result.get("status") == "unavailable"
        and agy_result.get("reason") == "antigravity_unavailable"
        and agy_result.get("action") == "none"
        and agy_result.get("external_mutation_attempted") is False
        and isinstance(before, dict)
        and before.get("status") == "unavailable"
        and isinstance(initial, dict)
        and initial.get("status") == "skipped_missing_agy"
        and administrative.get("recheck_listing") is None
        and administrative.get("uninstallation") is None
        and administrative.get("subsequent_listing") is None
    )


def _complete_uninstall_antigravity(
    *,
    admin: dict,
    run_agy,
    observe,
    list_args: list[str],
    before: dict,
    active_commit: str | None,
    release: dict | None,
) -> dict:
    """Recheck verified identity after local success, then uninstall once."""
    def outcome(
        *,
        ok: bool,
        status: str,
        action: str,
        reason: str | None = None,
        external_mutation_attempted: bool = False,
        recheck: dict | None = None,
        after: dict | None = None,
        error: str | None = None,
    ) -> dict:
        return _uninstall_agy_result(
            ok=ok,
            status=status,
            action=action,
            reason=reason,
            active_commit=active_commit,
            release=release,
            external_mutation_attempted=external_mutation_attempted,
            before=before,
            recheck=recheck,
            after=after,
            administrative=admin,
            error=error,
        )

    initial_raw = admin["initial_listing"]
    initial_status = before.get("status")
    if initial_status == "unverified":
        return outcome(
            ok=False,
            status="blocked",
            action="none",
            reason="plugin_unverified",
            error="; ".join(before.get("diagnostics", [])) or None,
        )
    if initial_status == "unavailable":
        return outcome(
            ok=False,
            status="unavailable",
            action="none",
            reason="antigravity_unavailable",
            error="; ".join(before.get("diagnostics", [])) or None,
        )
    if initial_status == "error":
        reason = (
            "antigravity_listing_timeout"
            if initial_raw.get("timed_out")
            else "antigravity_listing_failed"
        )
        return outcome(
            ok=False,
            status="error",
            action="none",
            reason=reason,
            error=(
                initial_raw.get("error")
                or "; ".join(before.get("diagnostics", []))
                or None
            ),
        )
    if initial_status not in (
        "not_installed",
        "synchronized",
        "out_of_sync",
        "disabled",
        "verified",
    ):
        return outcome(
            ok=False,
            status="blocked",
            action="none",
            reason="plugin_unverified",
            error=f"Unexpected Antigravity semantic status: {initial_status}",
        )

    admin["recheck_listing"] = run_agy(list_args)
    recheck = observe(admin["recheck_listing"])
    recheck_status = recheck.get("status")
    if recheck_status == "unverified":
        return outcome(
            ok=False,
            status="blocked",
            action="none",
            reason="plugin_unverified",
            recheck=recheck,
            error="; ".join(recheck.get("diagnostics", [])) or None,
        )
    if recheck_status == "error":
        reason = (
            "recheck_listing_timeout"
            if admin["recheck_listing"].get("timed_out")
            else "recheck_listing_failed"
        )
        return outcome(
            ok=False,
            status="error",
            action="none",
            reason=reason,
            recheck=recheck,
            error=(
                admin["recheck_listing"].get("error")
                or "; ".join(recheck.get("diagnostics", []))
                or None
            ),
        )
    if recheck_status == "not_installed":
        if initial_status == "not_installed":
            return outcome(
                ok=True,
                status="not_installed",
                action="none",
                reason="already_absent",
                recheck=recheck,
            )
        return outcome(
            ok=False,
            status="blocked",
            action="none",
            reason="plugin_identity_changed",
            recheck=recheck,
            error="Antigravity plugin disappeared after local uninstall",
        )
    if recheck_status not in (
        "synchronized",
        "out_of_sync",
        "disabled",
        "verified",
    ):
        return outcome(
            ok=False,
            status="blocked",
            action="none",
            reason="plugin_unverified",
            recheck=recheck,
            error=f"Unexpected Antigravity recheck status: {recheck_status}",
        )
    before_signature = _antigravity_identity_signature(before)
    recheck_signature = _antigravity_identity_signature(recheck)
    if (
        initial_status == "not_installed"
        or before_signature is None
        or recheck_signature is None
        or before_signature != recheck_signature
    ):
        return outcome(
            ok=False,
            status="blocked",
            action="none",
            reason="plugin_identity_changed",
            recheck=recheck,
            error="Verified Antigravity plugin identity changed before uninstall",
        )

    admin["uninstallation"] = run_agy(
        ["plugin", "uninstall", PLUGIN_NAME]
    )
    uninstallation = admin["uninstallation"]
    admin["subsequent_listing"] = run_agy(list_args)
    after = observe(admin["subsequent_listing"])
    if uninstallation.get("status") != "ok":
        if uninstallation.get("timed_out"):
            reason = "uninstallation_timeout"
        elif uninstallation.get("status") == "skipped_missing_agy":
            reason = "uninstallation_unavailable"
        else:
            reason = "uninstallation_failed"
        return outcome(
            ok=False,
            status="error",
            action="uninstall",
            reason=reason,
            external_mutation_attempted=True,
            recheck=recheck,
            after=after,
            error=(
                uninstallation.get("error")
                or uninstallation.get("stderr")
                or None
            ),
        )
    if after.get("status") != "not_installed":
        after_status = after.get("status")
        if after_status == "error":
            reason = "post_uninstall_listing_failed"
        else:
            reason = f"post_uninstall_{after_status}"
        return outcome(
            ok=False,
            status="error",
            action="uninstall",
            reason=reason,
            external_mutation_attempted=True,
            recheck=recheck,
            after=after,
            error=(
                "; ".join(after.get("diagnostics", []))
                or "Post-uninstall verification did not observe absence"
            ),
        )
    return outcome(
        ok=True,
        status="uninstalled",
        action="uninstall",
        external_mutation_attempted=True,
        recheck=recheck,
        after=after,
    )


def _inspect_validated_active_commit(
    *, home: Path | None, env: Mapping[str, str] | None
) -> tuple[str | None, str | None]:
    """Observe the active validated release without masking local diagnostics."""
    try:
        data_root = resolve_data_root(home=home, env=env)
        state_info = _inspect_state(data_root)
        kind = state_info.get("kind")
        if kind == "inspection_error":
            return None, state_info.get("error") or "cannot inspect state file"
        if kind != "valid":
            return None, None
        state = state_info.get("state")
        if not isinstance(state, dict):
            return None, None
        active = state.get("active_commit")
        if not isinstance(active, str) or not active:
            return None, None
        pointer = _classify_current_pointer(_current_path(data_root))
        if pointer.get("kind") == "inspection_error":
            return None, pointer.get("error") or "cannot inspect current pointer"
        if pointer.get("kind") != "owned" or pointer.get("commit") != active:
            return None, None
        release_dir, manifest_path = release_paths(data_root, active)
        validate_release(release_dir, manifest_path, expected_commit=active)
    except Exception as exc:
        return None, str(exc)
    return active, None


def _combined_local_changes(*states: bool | None) -> bool | None:
    """Combine persistent-change evidence using three-valued logic."""
    if any(state is True for state in states):
        return True
    if any(state is None for state in states):
        return None
    return False


def _journal_temp_entries(data_root: Path) -> set[str] | None:
    """List journal temporary entry names without inspecting their contents."""
    try:
        entries = list(data_root.iterdir())
    except FileNotFoundError:
        return set()
    except OSError:
        return None
    return {
        entry.name
        for entry in entries
        if entry.name.startswith(".transaction.json.tmp-")
    }


def _journal_temp_local_changed(
    data_root: Path, pre_existing: set[str] | None
) -> bool | None:
    """Confirm whether this operation left a new unpublished journal temp."""
    current = _journal_temp_entries(data_root)
    if current is None:
        return None
    if pre_existing is None:
        return None if current else False
    return bool(current - pre_existing)


def _switch_local_changed(
    switch_result: dict, data_root: Path
) -> bool | None:
    """Derive persistent local change from an existing switch result."""
    if switch_result.get("ok") is True:
        return not bool(switch_result.get("no_op", False))
    stage = switch_result.get("failure_stage")
    transaction = switch_result.get("transaction")
    if not isinstance(transaction, dict):
        transaction = {}
    if stage == "transaction_preparation":
        return False
    if stage in ("journal_publication", "journal_publication_contract"):
        present = transaction.get("present")
        if present is True:
            return True
        temp_changed = _journal_temp_local_changed(
            data_root, switch_result.get("_pre_existing_journal_temps")
        )
        if temp_changed is True:
            return True
        if present is None or temp_changed is None:
            return None
        return False
    changes: list[bool | None] = []
    present = transaction.get("present")
    if present is True:
        changes.append(True)
    elif present is None:
        changes.append(None)
    current = switch_result.get("current_entry")
    if isinstance(current, dict) and "observation" in current:
        if current.get("observation") != "observed":
            changes.append(None)
        elif (
            current.get("matches_attempted_target")
            and not current.get("matches_previous_target")
        ):
            changes.append(True)
        elif current.get("matches_previous_target"):
            changes.append(False)
        else:
            changes.append(True)
    state = switch_result.get("state_entry")
    observed = state.get("observed") if isinstance(state, dict) else None
    if isinstance(observed, dict):
        if observed.get("observation") != "observed":
            changes.append(None)
        elif (
            observed.get("bytes_match_attempted")
            and not observed.get("bytes_match_previous")
        ):
            changes.append(True)
        elif observed.get("bytes_match_previous"):
            changes.append(False)
        else:
            changes.append(True)
    if not changes:
        return None
    return _combined_local_changes(*changes)


def _release_temp_entries(data_root: Path, commit: str) -> set[str] | None:
    """List staging and manifest temporary names for one release commit."""
    release_dir, _ = release_paths(data_root, commit)
    try:
        entries = list(release_dir.parent.iterdir())
    except FileNotFoundError:
        return set()
    except OSError:
        return None
    prefixes = (f".staging-{commit}-", f".manifest-{commit}-")
    return {
        entry.name
        for entry in entries
        if entry.name.startswith(prefixes)
    }


def _failed_materialization_local_changed(
    data_root: Path,
    commit: str,
    *,
    target_status: str,
    pre_existing_temps: set[str] | None,
) -> bool | None:
    """Classify persistent release outcomes after materialization failed."""
    release_dir, manifest_path = release_paths(data_root, commit)
    changes: list[bool | None] = []
    for path in (release_dir, manifest_path):
        try:
            exists = _lexists_strict(path)
        except ReleaseError:
            changes.append(None)
        else:
            if target_status == "available":
                changes.append(not exists)
            else:
                changes.append(exists)
    current_temps = _release_temp_entries(data_root, commit)
    if current_temps is None:
        changes.append(None)
    elif pre_existing_temps is None:
        changes.append(None if current_temps else False)
    else:
        changes.append(bool(current_temps - pre_existing_temps))
    return _combined_local_changes(*changes)


def _optional_antigravity_absence(
    agy_result: dict, *, agy_bin: str | None
) -> bool:
    """Recognize only default-lookup absence as nonfatal for lifecycle calls."""
    if agy_bin is not None:
        return False
    administrative = agy_result.get("administrative")
    if not isinstance(administrative, dict):
        return False
    initial = administrative.get("initial_listing")
    before = agy_result.get("before")
    return bool(
        agy_result.get("ok") is False
        and agy_result.get("status") == "unavailable"
        and agy_result.get("reason") == "antigravity_unavailable"
        and agy_result.get("action") == "none"
        and agy_result.get("external_mutation_attempted") is False
        and isinstance(before, dict)
        and before.get("status") == "unavailable"
        and isinstance(initial, dict)
        and initial.get("status") == "skipped_missing_agy"
        and administrative.get("installation") is None
        and administrative.get("subsequent_listing") is None
    )


def _finalize_lifecycle_result(
    local_result: dict,
    *,
    local_changed: bool | None,
    home: Path | None,
    bin_dir: Path | None,
    env: Mapping[str, str] | None,
    repo_root: Path,
    agy_bin: str | None,
    skip_agy_plugin: bool,
    dry_run: bool,
) -> dict:
    """Consolidate completed local lifecycle and optional Antigravity synchronization."""
    local_ok = local_result.get("ok") is True
    try:
        active_commit, active_inspection_error = _inspect_validated_active_commit(
            home=home, env=env
        )
    except Exception as exc:
        active_commit, active_inspection_error = None, str(exc)
    optional_absence = False
    skipped = False
    if not local_ok:
        agy_result = _sync_agy_result(
            ok=False,
            status="not_attempted",
            action="none",
            reason="local_failure",
            active_commit=active_commit,
        )
    elif skip_agy_plugin:
        agy_result = _sync_agy_result(
            ok=True,
            status="skipped_by_flag",
            action="none",
            reason="skipped_by_flag",
            active_commit=active_commit,
        )
        skipped = True
    elif dry_run:
        agy_result = _sync_agy_result(
            ok=True,
            status="dry_run",
            action="inspect_then_sync_if_required",
            active_commit=active_commit,
        )
    else:
        agy_result = sync_agy(
            home=home,
            bin_dir=bin_dir,
            env=env,
            repo_root=repo_root,
            agy_bin=agy_bin,
            dry_run=False,
            skip_agy_plugin=False,
        )
        optional_absence = _optional_antigravity_absence(
            agy_result, agy_bin=agy_bin
        )
    result = dict(local_result)
    result["ok"] = bool(local_ok and (bool(agy_result.get("ok")) or optional_absence))
    result["local_ok"] = local_ok
    result["local_changed"] = local_changed
    if active_commit is not None:
        result["active_commit"] = active_commit
    elif local_result.get("active_commit") is not None:
        result["active_commit"] = local_result["active_commit"]
    else:
        result["active_commit"] = agy_result.get("active_commit")
    if active_inspection_error is not None:
        result["active_commit_inspection_error"] = active_inspection_error
    result["antigravity_plugin"] = agy_result
    result["antigravity_mutation_attempted"] = bool(
        agy_result.get("external_mutation_attempted")
    )
    result["antigravity_skipped"] = skipped
    result["antigravity_optional_absence"] = optional_absence
    return result


def _switch_preflight(data_root: Path, specs: list[dict]) -> dict:
    """Verify an existing consistent stable installation before a release switch."""
    state_path = _state_path(data_root)
    current_path = _current_path(data_root)
    state_info = _inspect_state(data_root)
    kind = state_info["kind"]
    not_attempted_current = {
        "path": str(current_path),
        "target": None,
        "status": "not_attempted",
    }
    not_attempted_release = {
        "commit": None,
        "release_dir": None,
        "manifest_path": None,
        "status": "not_attempted",
        "valid": False,
    }
    if kind == "absent":
        message = (
            f"State file {state_path} is absent; no consistent stable installation exists"
        )
        return {
            "ok": False,
            "reason": "state_absent",
            "error": f"Refusing lifecycle switch: {message}",
            "state_entry": {
                "path": str(state_path),
                "status": "absent",
                "active_commit": None,
                "previous_commit": None,
                "error": message,
            },
            "current_entry": not_attempted_current,
            "release_entry": not_attempted_release,
            "link_entries": None,
        }
    if kind == "invalid":
        message = state_info["error"]
        return {
            "ok": False,
            "reason": "state_invalid",
            "error": f"Existing state file is invalid; refusing mutation: {message}",
            "state_entry": {
                "path": str(state_path),
                "status": "invalid",
                "active_commit": None,
                "previous_commit": None,
                "error": message,
            },
            "current_entry": not_attempted_current,
            "release_entry": not_attempted_release,
            "link_entries": None,
        }
    if kind == "inspection_error":
        message = state_info["error"]
        return {
            "ok": False,
            "reason": "state_inspection_error",
            "error": f"Cannot inspect state file {state_path}: {message}",
            "state_entry": {
                "path": str(state_path),
                "status": "inspection_error",
                "active_commit": None,
                "previous_commit": None,
                "error": message,
            },
            "current_entry": not_attempted_current,
            "release_entry": not_attempted_release,
            "link_entries": None,
        }

    base = _uninstall_preflight(data_root, state_info)
    if not base["ok"]:
        state_entry = _removal_entry(
            state_path, base["state_status"], base["state_error"]
        )
        if kind == "valid":
            state_entry.update(_history_fields(state_info["state"]))
        if "state_divergence" in base:
            state_entry["divergence"] = base["state_divergence"]
        if base.get("current_status") == "inspection_error":
            current_entry = _removal_entry(
                current_path, "inspection_error", base["current_error"]
            )
        else:
            current_entry = not_attempted_current
        if "state_divergence" in base:
            reason = "state_divergent"
        elif base.get("current_status") == "inspection_error":
            reason = "current_inspection_error"
        else:
            reason = f"state_{base['state_status']}"
        return {
            "ok": False,
            "reason": reason,
            "error": f"Refusing lifecycle switch: {base['state_error']}",
            "state_entry": state_entry,
            "current_entry": current_entry,
            "release_entry": not_attempted_release,
            "link_entries": None,
        }

    state = state_info["state"]
    active = state["active_commit"]
    state_entry = {
        "path": str(state_path),
        "status": "valid",
        "active_commit": active,
        "previous_commit": state["previous_commit"],
        **_history_fields(state),
    }
    pointer = _classify_current_pointer(current_path)
    if pointer["kind"] != "owned" or pointer["commit"] != active:
        return {
            "ok": False,
            "reason": "current_state_mismatch",
            "error": (
                f"Refusing lifecycle switch: current pointer {current_path} does not "
                f"match state active commit {active}"
            ),
            "state_entry": state_entry,
            "current_entry": not_attempted_current,
            "release_entry": not_attempted_release,
            "link_entries": None,
        }
    current_entry = {
        "path": str(current_path),
        "target": pointer["raw_target"],
        "commit": active,
        "status": "installed",
    }

    release_dir, manifest_path = release_paths(data_root, active)
    release_entry = {
        "commit": active,
        "release_dir": str(release_dir),
        "manifest_path": str(manifest_path),
        "status": "valid",
        "valid": True,
        "error": None,
    }
    try:
        manifest = validate_release(
            release_dir, manifest_path, expected_commit=active
        )
    except ReleaseUnavailableError as exc:
        release_entry.update(status="unavailable", valid=False, error=str(exc))
        return {
            "ok": False,
            "reason": "release_unavailable",
            "error": f"Active release {active} is unavailable: {exc}",
            "state_entry": state_entry,
            "current_entry": current_entry,
            "release_entry": release_entry,
            "link_entries": None,
        }
    except ReleaseInvalidError as exc:
        release_entry.update(status="invalid", valid=False, error=str(exc))
        return {
            "ok": False,
            "reason": "release_invalid",
            "error": f"Active release {active} is invalid: {exc}",
            "state_entry": state_entry,
            "current_entry": current_entry,
            "release_entry": release_entry,
            "link_entries": None,
        }
    except ReleaseInspectionError as exc:
        release_entry.update(status="inspection_error", valid=False, error=str(exc))
        return {
            "ok": False,
            "reason": "release_inspection_error",
            "error": f"Cannot inspect active release {active}: {exc}",
            "state_entry": state_entry,
            "current_entry": current_entry,
            "release_entry": release_entry,
            "link_entries": None,
        }
    except ReleaseError as exc:
        release_entry.update(status="inspection_error", valid=False, error=str(exc))
        return {
            "ok": False,
            "reason": "release_inspection_error",
            "error": f"Cannot verify active release {active}: {exc}",
            "state_entry": state_entry,
            "current_entry": current_entry,
            "release_entry": release_entry,
            "link_entries": None,
        }

    link_entries: dict[str, dict] = {}
    link_errors: list[str] = []
    for spec in specs:
        link_path = Path(spec["path"])
        classified = _classify_managed_link(link_path, spec)
        link_kind = classified["kind"]
        entry = {
            "path": str(link_path),
            "status": link_kind,
            "target": classified.get("raw_target"),
            "error": classified.get("error"),
        }
        if link_kind == "managed":
            try:
                os.stat(spec["expected_target"])
            except FileNotFoundError:
                entry["status"] = "broken_symlink"
                entry["error"] = (
                    f"Managed link target is missing: {spec['expected_target']}"
                )
                link_errors.append(f"{spec['key']}: {entry['error']}")
            except OSError as exc:
                entry["status"] = "inspection_error"
                entry["error"] = str(exc)
                link_errors.append(f"{spec['key']}: {exc}")
            else:
                entry["status"] = "installed"
                entry["error"] = None
        elif link_kind == "missing":
            entry["status"] = "missing"
            entry["error"] = f"Managed link is missing: {link_path}"
            link_errors.append(f"{spec['key']}: managed link is missing")
        elif link_kind == "non_symlink":
            entry["status"] = "non_symlink_exists"
            entry["error"] = f"Existing non-symlink path at {link_path}"
            link_errors.append(f"{spec['key']}: non-symlink at {link_path}")
        elif link_kind == "foreign":
            entry["status"] = "foreign_symlink"
            entry["error"] = (
                f"Managed link at {link_path} points to an unowned target "
                f"({classified.get('raw_target')})"
            )
            link_errors.append(f"{spec['key']}: foreign symlink at {link_path}")
        elif link_kind == "legacy":
            entry["status"] = "legacy_symlink"
            entry["error"] = (
                f"Legacy link at {link_path} requires explicit install migration"
            )
            link_errors.append(f"{spec['key']}: legacy link at {link_path}")
        elif link_kind == "inspection_error":
            entry["status"] = "inspection_error"
            entry["error"] = classified.get("error")
            link_errors.append(f"{spec['key']}: {entry['error']}")
        else:
            entry["status"] = "unverifiable"
            entry["error"] = f"Unexpected managed link state at {link_path}"
            link_errors.append(f"{spec['key']}: {entry['error']}")
        link_entries[spec["key"]] = entry

    if link_errors:
        return {
            "ok": False,
            "reason": "managed_links_invalid",
            "error": (
                "Managed link ownership verification failed; refusing switch: "
                + "; ".join(link_errors)
            ),
            "state_entry": state_entry,
            "current_entry": current_entry,
            "release_entry": release_entry,
            "link_entries": link_entries,
        }
    return {
        "ok": True,
        "manifest": manifest,
        "state_info": state_info,
        "current_info": {
            "state": "owned",
            "path": current_path,
            "raw_target": pointer["raw_target"],
            "commit": active,
            "valid_release": True,
        },
        "state_entry": state_entry,
        "current_entry": current_entry,
        "release_entry": release_entry,
        "link_entries": link_entries,
    }


def _inspect_upgrade_target(data_root: Path, commit: str) -> dict:
    """Inspect a prospective upgrade release without materializing or modifying it."""
    release_dir, manifest_path = release_paths(data_root, commit)
    entry = {
        "commit": commit,
        "release_dir": str(release_dir),
        "manifest_path": str(manifest_path),
        "status": "planned",
        "valid": False,
        "validated": False,
        "materialized": False,
        "reused": False,
        "prospective": True,
        "error": None,
    }
    try:
        release_exists = _lexists_strict(release_dir)
        manifest_exists = _lexists_strict(manifest_path)
    except ReleaseError as exc:
        entry.update(
            status="inspection_error", prospective=False, error=str(exc)
        )
        return entry
    if not release_exists and not manifest_exists:
        return entry
    try:
        release_stat = release_dir.lstat() if release_exists else None
        manifest_stat = manifest_path.lstat() if manifest_exists else None
    except OSError as exc:
        entry.update(
            status="inspection_error",
            prospective=False,
            error=f"Cannot inspect release paths for {commit}: {exc}",
        )
        return entry
    valid_shapes = (
        release_exists
        and manifest_exists
        and stat.S_ISDIR(release_stat.st_mode)
        and not stat.S_ISLNK(release_stat.st_mode)
        and stat.S_ISREG(manifest_stat.st_mode)
        and not stat.S_ISLNK(manifest_stat.st_mode)
    )
    if not valid_shapes:
        entry.update(
            status="invalid",
            prospective=False,
            error=f"Conflicting release paths exist for {commit}; refusing to overwrite",
        )
        return entry
    try:
        validate_release(release_dir, manifest_path, expected_commit=commit)
    except ReleaseError as exc:
        entry.update(
            status=_release_failure_status(exc, generic="inspection_error"),
            prospective=False,
            error=str(exc),
        )
    else:
        entry.update(
            status="available",
            valid=True,
            validated=True,
            materialized=True,
            reused=True,
            prospective=False,
        )
    return entry


def _release_entry_from_target(target: dict) -> dict:
    status = target["status"]
    entry = {
        "commit": target["commit"],
        "release_dir": target.get("release_dir"),
        "manifest_path": target.get("manifest_path"),
        "status": status,
        "valid": bool(target.get("valid")),
        "validated": bool(target.get("validated")),
        "materialized": bool(target.get("materialized")),
        "reused": bool(target.get("reused")),
        "prospective": bool(target.get("prospective")),
        "warnings": [],
    }
    if status == "planned":
        entry["status"] = "planned"
    elif status == "available":
        entry["status"] = "valid"
        entry.update(valid=True, validated=True, materialized=True)
    if target.get("error") is not None:
        entry["error"] = target["error"]
    return entry


def _materialized_release_entry(materialized: dict) -> dict:
    return {
        "commit": materialized["commit"],
        "release_dir": str(materialized["release_dir"]),
        "manifest_path": str(materialized["manifest_path"]),
        "status": "valid",
        "valid": True,
        "validated": True,
        "materialized": True,
        "reused": materialized["reused"],
        "prospective": False,
        "warnings": materialized["warnings"],
    }


def _unchanged_link_entries(specs: list[dict]) -> dict[str, dict]:
    return {
        spec["key"]: {"path": str(spec["path"]), "status": "unchanged"}
        for spec in specs
    }


def _build_switch_result(
    *,
    command: str,
    ok: bool,
    specs: list[dict],
    data_root: Path,
    state_path: Path,
    config_file: Path,
    current_entry: dict,
    state_entry: dict,
    release_entry: dict | None,
    target_entry: dict | None,
    error: str | None = None,
    no_op: bool = False,
    link_entries: dict[str, dict] | None = None,
    transaction: dict | None = None,
    failure_stage: str | None = None,
    original_error: str | None = None,
) -> dict:
    result: dict = {"ok": ok, "command": command, "no_op": bool(no_op)}
    if error is not None:
        result["error"] = error
    if original_error is not None:
        result["original_error"] = original_error
    if failure_stage is not None:
        result["failure_stage"] = failure_stage
    result["target"] = target_entry or {
        "commit": None,
        "release_dir": None,
        "manifest_path": None,
        "status": "not_attempted",
        "valid": False,
        "validated": False,
        "materialized": False,
        "reused": False,
        "prospective": False,
        "error": None,
    }
    result["release"] = release_entry or {
        "commit": None,
        "release_dir": None,
        "manifest_path": None,
        "status": "not_attempted",
        "valid": False,
        "validated": False,
        "materialized": False,
        "reused": False,
        "prospective": False,
        "warnings": [],
    }
    result["antigravity_plugin"] = {"status": "skipped_by_flag"}
    result["config"] = {"path": str(config_file), "status": "preserved"}
    links: dict[str, dict] = {}
    for spec in specs:
        key = spec["key"]
        if link_entries is not None and key in link_entries:
            entry = link_entries[key]
        else:
            entry = {
                "path": str(spec["path"]),
                "status": "unchanged" if ok else "not_attempted",
            }
        links[key] = entry
        result[key] = entry
    result["links"] = links
    result["current"] = current_entry
    result["releases"] = {
        "path": str(Path(data_root) / "releases"),
        "status": "retained",
    }
    result["state"] = state_entry
    if transaction is not None:
        result["transaction"] = transaction
    return result


def _observe_current_pointer(current_path: Path) -> dict:
    """Inspect the current pointer without mutation, separating absence from unverifiable reads."""
    inspected = _inspect_path(current_path)
    kind = inspected["kind"]
    if kind == "inspection_error":
        return {
            "observation": "unverifiable",
            "kind": "inspection_error",
            "target": None,
            "error": inspected["error"],
        }
    return {
        "observation": "observed",
        "kind": kind,
        "target": inspected["raw_target"] if kind == "symlink" else None,
        "error": None,
    }


def _current_entry_from_observation(
    current_path: Path,
    *,
    status: str,
    previous_target: str,
    attempted_target: str | None,
    observed: dict,
    error: str | None = None,
) -> dict:
    target = observed["target"]
    observed_symlink = (
        observed["observation"] == "observed" and observed["kind"] == "symlink"
    )
    entry = {
        "path": str(current_path),
        "status": status,
        "previous_target": previous_target,
        "attempted_target": attempted_target,
        "target": target,
        "observed_target": target,
        "observed_kind": observed["kind"],
        "observation": observed["observation"],
        "matches_previous_target": bool(
            observed_symlink and target == previous_target
        ),
        "matches_attempted_target": bool(
            observed_symlink and target == attempted_target
        ),
    }
    if observed.get("error") is not None:
        entry["observation_error"] = observed["error"]
    if error is not None:
        entry["error"] = error
    return entry


def _current_status_from_observation(
    observed: dict, *, previous_target: str, attempted_target: str
) -> str:
    if observed["observation"] != "observed":
        return "inspection_error"
    kind = observed["kind"]
    if kind == "missing":
        return "missing"
    if kind == "non_symlink":
        return "unexpected_non_symlink"
    if kind != "symlink":
        return "unexpected"
    if observed["target"] == attempted_target:
        return "linked"
    if observed["target"] == previous_target:
        return "preserved"
    return "unexpected_target"


def _observe_state_snapshot(state_path: Path) -> dict:
    """Read state.json bytes without following symlinks or treating errors as absence."""
    try:
        st = state_path.lstat()
    except FileNotFoundError:
        return {
            "observation": "observed",
            "kind": "absent",
            "bytes": None,
            "error": None,
        }
    except OSError as exc:
        return {
            "observation": "unverifiable",
            "kind": "inspection_error",
            "bytes": None,
            "error": str(exc),
        }
    if stat.S_ISLNK(st.st_mode):
        return {
            "observation": "observed",
            "kind": "symlink",
            "bytes": None,
            "error": None,
        }
    if not stat.S_ISREG(st.st_mode):
        return {
            "observation": "observed",
            "kind": "non_regular",
            "bytes": None,
            "error": None,
        }
    oversized_error = (
        f"State file {state_path} exceeds maximum size of "
        f"{MAX_STATE_SNAPSHOT_BYTES} bytes"
    )
    if st.st_size > MAX_STATE_SNAPSHOT_BYTES:
        return {
            "observation": "observed",
            "kind": "oversized",
            "bytes": None,
            "error": oversized_error,
        }
    try:
        # Bound the read independently of lstat so a file that grows after the
        # initial inspection cannot trigger an unbounded read.
        with state_path.open("rb") as fh:
            raw = fh.read(MAX_STATE_SNAPSHOT_BYTES + 1)
    except OSError as exc:
        return {
            "observation": "unverifiable",
            "kind": "inspection_error",
            "bytes": None,
            "error": str(exc),
        }
    if len(raw) > MAX_STATE_SNAPSHOT_BYTES:
        return {
            "observation": "observed",
            "kind": "oversized",
            "bytes": None,
            "error": oversized_error,
        }
    return {
        "observation": "observed",
        "kind": "regular",
        "bytes": raw,
        "error": None,
    }


def _state_snapshot_report(state_bytes: bytes, state: dict) -> dict:
    return {
        "active_commit": state["active_commit"],
        "previous_commit": state["previous_commit"],
        "sha256": hashlib.sha256(state_bytes).hexdigest(),
        "byte_length": len(state_bytes),
    }


def _state_entry_from_observation(
    state_path: Path,
    *,
    status: str,
    previous_bytes: bytes,
    previous_state: dict,
    attempted_bytes: bytes,
    attempted_state: dict,
    observed: dict,
    history_state: dict | None = None,
) -> dict:
    observed_report: dict = {
        "observation": observed["observation"],
        "kind": observed["kind"],
        "active_commit": None,
        "previous_commit": None,
        "sha256": None,
        "byte_length": None,
        "bytes_match_previous": False,
        "bytes_match_attempted": False,
    }
    if observed.get("error") is not None:
        observed_report["error"] = observed["error"]
    raw = observed.get("bytes")
    if raw is not None:
        observed_report["sha256"] = hashlib.sha256(raw).hexdigest()
        observed_report["byte_length"] = len(raw)
        observed_report["bytes_match_previous"] = raw == previous_bytes
        observed_report["bytes_match_attempted"] = raw == attempted_bytes
        try:
            parsed = _parse_state_bytes(raw, state_path)
        except StateError as exc:
            observed_report["state_error"] = str(exc)
        else:
            observed_report["active_commit"] = parsed["active_commit"]
            observed_report["previous_commit"] = parsed["previous_commit"]
    entry = {
        "path": str(state_path),
        "status": status,
        "active_commit": observed_report["active_commit"],
        "previous_commit": observed_report["previous_commit"],
        "previous": _state_snapshot_report(previous_bytes, previous_state),
        "attempted": _state_snapshot_report(attempted_bytes, attempted_state),
        "observed": observed_report,
    }
    if observed.get("error") is not None:
        entry["observation_error"] = observed["error"]
    if history_state is not None:
        entry.update(_history_fields(history_state))
    return entry


def _state_status_from_observation(
    observed: dict, *, previous_bytes: bytes, attempted_bytes: bytes
) -> str:
    if observed["observation"] != "observed":
        return "inspection_error"
    kind = observed["kind"]
    if kind == "absent":
        return "missing"
    if kind == "symlink":
        return "unexpected_symlink"
    if kind == "non_regular":
        return "unexpected_non_regular"
    if kind == "oversized":
        return "oversized"
    raw = observed["bytes"]
    if raw == attempted_bytes:
        return "updated"
    if raw == previous_bytes:
        return "preserved"
    return "unexpected_content"


def _transaction_entry(
    journal_path: Path,
    *,
    status: str,
    operation: str | None = None,
    before_commit: str | None = None,
    after_commit: str | None = None,
    published: bool = False,
    publication_confirmed: bool = False,
    durability_confirmed: bool = False,
    finalized: bool = False,
    present: bool | None = None,
    ownership_verified: bool | None = None,
    removal_confirmed: bool | None = None,
    removal_durability_confirmed: bool | None = None,
    error: str | None = None,
) -> dict:
    entry: dict = {
        "path": str(journal_path),
        "status": status,
        "operation": operation,
        "before_commit": before_commit,
        "after_commit": after_commit,
        "published": published,
        "publication_confirmed": publication_confirmed,
        "durability_confirmed": durability_confirmed,
        "finalized": finalized,
        "present": present,
    }
    if ownership_verified is not None:
        entry["ownership_verified"] = ownership_verified
    if removal_confirmed is not None:
        entry["removal_confirmed"] = removal_confirmed
    if removal_durability_confirmed is not None:
        entry["removal_durability_confirmed"] = removal_durability_confirmed
    if error is not None:
        entry["error"] = error
    return entry


def _journal_presence(data_root: Path) -> tuple[bool | None, dict]:
    inspected = _inspect_transaction_journal(data_root)
    if inspected["kind"] == "inspection_error":
        return None, inspected
    return inspected["kind"] != "absent", inspected


def _perform_release_switch(
    *,
    data_root: Path,
    state_info: dict,
    current_info: dict,
    target_commit: str,
    operation: str,
    dry_run: bool,
) -> dict:
    """Switch current and state to target_commit, sharing upgrade and rollback behavior."""
    current_path = _current_path(data_root)
    state_path = _state_path(data_root)
    journal_path = _transaction_path(data_root)
    state = state_info["state"]
    active = state["active_commit"]
    old_previous = state["previous_commit"]
    previous_target = current_info["raw_target"]
    new_target = f"releases/{target_commit}"
    before_state_bytes = state_info["raw"]

    if target_commit == active:
        return {
            "ok": True,
            "no_op": True,
            "state_entry": {
                "path": str(state_path),
                "status": "unchanged",
                "active_commit": active,
                "previous_commit": old_previous,
                **_history_fields(state),
            },
            "current_entry": {
                "path": str(current_path),
                "target": previous_target,
                "previous_target": previous_target,
                "status": "unchanged",
            },
            "transaction": _transaction_entry(
                journal_path,
                status="absent",
                operation=operation,
                before_commit=active,
                after_commit=active,
                present=False,
            ),
        }

    desired_state = {
        "schema_version": STATE_SCHEMA,
        "active_commit": target_commit,
        "previous_commit": active,
    }
    if dry_run:
        return {
            "ok": True,
            "no_op": False,
            "state_entry": {
                "path": str(state_path),
                "status": "updated",
                "active_commit": target_commit,
                "previous_commit": active,
                **_history_fields(desired_state),
            },
            "current_entry": {
                "path": str(current_path),
                "target": new_target,
                "previous_target": previous_target,
                "status": "linked",
            },
            "transaction": _transaction_entry(
                journal_path,
                status="absent",
                operation=operation,
                before_commit=active,
                after_commit=target_commit,
                present=False,
            ),
        }

    attempted_state_bytes = _serialize_state(desired_state, state_path)

    def failure_result(
        stage: str,
        *,
        error_message: str,
        original_error: str,
        transaction_status: str,
        transaction_extra: dict | None = None,
        observed_current: dict | None = None,
        observed_state: dict | None = None,
        journal_present: bool | None = True,
    ) -> dict:
        if observed_current is None:
            observed_current = _observe_current_pointer(current_path)
        if observed_state is None:
            observed_state = _observe_state_snapshot(state_path)
        current_status = _current_status_from_observation(
            observed_current,
            previous_target=previous_target,
            attempted_target=new_target,
        )
        state_status = _state_status_from_observation(
            observed_state,
            previous_bytes=before_state_bytes,
            attempted_bytes=attempted_state_bytes,
        )
        current_entry = _current_entry_from_observation(
            current_path,
            status=current_status,
            previous_target=previous_target,
            attempted_target=new_target,
            observed=observed_current,
        )
        state_entry = _state_entry_from_observation(
            state_path,
            status=state_status,
            previous_bytes=before_state_bytes,
            previous_state=state,
            attempted_bytes=attempted_state_bytes,
            attempted_state=desired_state,
            observed=observed_state,
        )
        extra_errors: list[str] = []
        if observed_current.get("error") is not None:
            extra_errors.append(
                f"current observation failed: {observed_current['error']}"
            )
        if observed_state.get("error") is not None:
            extra_errors.append(
                f"state observation failed: {observed_state['error']}"
            )
        state_error = state_entry["observed"].get("state_error")
        if state_error is not None:
            extra_errors.append(f"observed state is invalid: {state_error}")
        error = error_message
        if extra_errors:
            error += "; " + "; ".join(extra_errors)

        tx_fields: dict = {
            "status": transaction_status,
            "operation": operation,
            "before_commit": active,
            "after_commit": target_commit,
            "published": True,
            "publication_confirmed": True,
            "durability_confirmed": True,
            "finalized": False,
            "present": journal_present,
        }
        if transaction_extra:
            tx_fields.update(transaction_extra)
        return {
            "ok": False,
            "no_op": False,
            "error": error,
            "original_error": original_error,
            "failure_stage": stage,
            "state_entry": state_entry,
            "current_entry": current_entry,
            "transaction": _transaction_entry(journal_path, **tx_fields),
        }

    try:
        journal = _build_transaction_journal(
            operation,
            previous_target,
            before_state_bytes,
            new_target,
            attempted_state_bytes,
            path=journal_path,
        )
        expected_journal_payload = _serialize_transaction_journal(
            journal, journal_path
        )
    except Exception as exc:
        return failure_result(
            "transaction_preparation",
            error_message=(
                f"Failed to prepare transaction journal {journal_path}: {exc}"
            ),
            original_error=str(exc),
            transaction_status="preparation_error",
            journal_present=False,
            transaction_extra={
                "published": False,
                "publication_confirmed": False,
                "durability_confirmed": False,
                "error": str(exc),
            },
        )

    try:
        published_payload = _publish_transaction_journal(data_root, journal)
    except Exception as exc:
        journal_present, inspected_after = _journal_presence(data_root)
        publication_confirmed = bool(
            inspected_after["kind"] == "valid"
            and inspected_after.get("raw") == expected_journal_payload
        )
        return failure_result(
            "journal_publication",
            error_message=(
                f"Failed to publish transaction journal {journal_path}: {exc}"
            ),
            original_error=str(exc),
            transaction_status="publish_error",
            journal_present=journal_present,
            transaction_extra={
                "published": publication_confirmed,
                "publication_confirmed": publication_confirmed,
                "durability_confirmed": False,
                "error": str(exc),
            },
        )
    if not isinstance(published_payload, bytes):
        journal_present, inspected_after = _journal_presence(data_root)
        publication_confirmed = bool(
            inspected_after["kind"] == "valid"
            and inspected_after.get("raw") == expected_journal_payload
        )
        message = (
            f"Transaction journal publication for {journal_path} returned "
            f"unexpected value of type {type(published_payload).__name__} "
            "instead of bytes; refusing to continue active release mutation "
            "and preserving any published journal"
        )
        return failure_result(
            "journal_publication_contract",
            error_message=message,
            original_error=message,
            transaction_status="publication_contract_error",
            journal_present=journal_present,
            transaction_extra={
                "published": publication_confirmed,
                "publication_confirmed": publication_confirmed,
                "durability_confirmed": False,
                "error": message,
            },
        )
    if published_payload != expected_journal_payload:
        journal_present, inspected_after = _journal_presence(data_root)
        publication_confirmed = bool(
            inspected_after["kind"] == "valid"
            and inspected_after.get("raw") == expected_journal_payload
        )
        observed_sha256 = hashlib.sha256(published_payload).hexdigest()
        expected_sha256 = hashlib.sha256(expected_journal_payload).hexdigest()
        message = (
            f"Transaction journal publication contract violation for "
            f"{journal_path}: returned {len(published_payload)} bytes with "
            f"sha256 {observed_sha256}, not the expected serialized journal "
            f"payload ({len(expected_journal_payload)} bytes with sha256 "
            f"{expected_sha256}); refusing to continue active release mutation "
            "and preserving any published journal"
        )
        return failure_result(
            "journal_publication_contract",
            error_message=message,
            original_error=message,
            transaction_status="publication_contract_error",
            journal_present=journal_present,
            transaction_extra={
                "published": publication_confirmed,
                "publication_confirmed": publication_confirmed,
                "durability_confirmed": False,
                "error": message,
            },
        )

    try:
        _publish_symlink(current_path, new_target)
    except Exception as exc:
        return failure_result(
            "current_publication",
            error_message=(
                f"Failed to publish current pointer {current_path}: {exc}"
            ),
            original_error=str(exc),
            transaction_status="preserved",
        )

    try:
        _sync_directory(current_path.parent)
    except Exception as exc:
        return failure_result(
            "current_directory_sync",
            error_message=(
                f"Failed to synchronize directory {current_path.parent} "
                f"after publishing current pointer: {exc}"
            ),
            original_error=str(exc),
            transaction_status="preserved",
        )

    try:
        _publish_state_bytes(state_path, attempted_state_bytes)
    except Exception as exc:
        return failure_result(
            "state_publication",
            error_message=f"Failed to publish state {state_path}: {exc}",
            original_error=str(exc),
            transaction_status="preserved",
        )

    try:
        _sync_directory(state_path.parent)
    except Exception as exc:
        return failure_result(
            "state_directory_sync",
            error_message=(
                f"Failed to synchronize directory {state_path.parent} "
                f"after publishing state: {exc}"
            ),
            original_error=str(exc),
            transaction_status="preserved",
        )

    observed_current = _observe_current_pointer(current_path)
    observed_state = _observe_state_snapshot(state_path)
    verification_errors: list[str] = []
    if observed_current["observation"] != "observed":
        verification_errors.append(
            f"cannot verify current pointer {current_path}: "
            f"{observed_current['error']}"
        )
    elif (
        observed_current["kind"] != "symlink"
        or observed_current["target"] != new_target
    ):
        verification_errors.append(
            f"observed current pointer {current_path} as "
            f"{observed_current['kind']} target {observed_current['target']!r}, "
            f"expected symlink target {new_target!r}"
        )
    if observed_state["observation"] != "observed":
        verification_errors.append(
            f"cannot verify state file {state_path}: {observed_state['error']}"
        )
    elif observed_state["kind"] != "regular":
        verification_errors.append(
            f"observed state file {state_path} as {observed_state['kind']}, "
            "expected a regular file with the intended state bytes"
        )
    elif observed_state["bytes"] != attempted_state_bytes:
        verification_errors.append(
            f"observed state bytes at {state_path} do not match the intended "
            f"bytes (observed sha256 "
            f"{hashlib.sha256(observed_state['bytes']).hexdigest()}, intended "
            f"sha256 {hashlib.sha256(attempted_state_bytes).hexdigest()})"
        )
    if verification_errors:
        journal_present, _ = _journal_presence(data_root)
        return failure_result(
            "transaction_verification",
            error_message=(
                "Transaction verification failed before journal finalization: "
                + "; ".join(verification_errors)
            ),
            original_error="; ".join(verification_errors),
            transaction_status="verification_error",
            journal_present=journal_present,
            observed_current=observed_current,
            observed_state=observed_state,
        )

    journal_inspection = _inspect_transaction_journal(data_root)
    journal_kind = journal_inspection["kind"]
    journal_owned = bool(
        journal_kind == "valid"
        and journal_inspection.get("raw") == published_payload
    )
    if not journal_owned:
        if journal_kind == "absent":
            reason = "journal is absent"
        elif journal_kind == "valid":
            reason = "journal bytes differ from the published journal"
        elif journal_kind == "invalid":
            reason = journal_inspection["error"] or "journal is invalid"
        else:
            reason = (
                journal_inspection["error"] or "journal could not be inspected"
            )
        message = (
            f"Refusing to remove transaction journal {journal_path}: it is no "
            f"longer the journal published by this {operation} ({reason}); "
            "preserving it"
        )
        journal_present = (
            None
            if journal_kind == "inspection_error"
            else journal_kind != "absent"
        )
        return failure_result(
            "journal_ownership_verification",
            error_message=message,
            original_error=message,
            transaction_status="finalization_blocked",
            journal_present=journal_present,
            observed_current=observed_current,
            observed_state=observed_state,
            transaction_extra={
                "ownership_verified": False,
                "error": reason,
            },
        )

    try:
        journal_path.unlink()
    except Exception as exc:
        journal_present, _ = _journal_presence(data_root)
        return failure_result(
            "journal_removal",
            error_message=(
                f"Failed to remove transaction journal {journal_path}: {exc}"
            ),
            original_error=str(exc),
            transaction_status="finalization_error",
            journal_present=journal_present,
            observed_current=observed_current,
            observed_state=observed_state,
            transaction_extra={
                "ownership_verified": True,
                "removal_confirmed": False,
                "removal_durability_confirmed": False,
                "error": str(exc),
            },
        )

    try:
        _sync_directory(journal_path.parent)
    except Exception as exc:
        journal_present, _ = _journal_presence(data_root)
        return failure_result(
            "journal_removal_directory_sync",
            error_message=(
                f"Transaction journal {journal_path} was removed, but its "
                f"removal durability could not be confirmed: {exc}"
            ),
            original_error=str(exc),
            transaction_status="finalization_error",
            journal_present=journal_present,
            observed_current=observed_current,
            observed_state=observed_state,
            transaction_extra={
                "ownership_verified": True,
                "removal_confirmed": True,
                "removal_durability_confirmed": False,
                "error": str(exc),
            },
        )

    current_entry = _current_entry_from_observation(
        current_path,
        status="linked",
        previous_target=previous_target,
        attempted_target=new_target,
        observed=observed_current,
    )
    state_entry = _state_entry_from_observation(
        state_path,
        status="updated",
        previous_bytes=before_state_bytes,
        previous_state=state,
        attempted_bytes=attempted_state_bytes,
        attempted_state=desired_state,
        observed=observed_state,
        history_state=desired_state,
    )
    return {
        "ok": True,
        "no_op": False,
        "state_entry": state_entry,
        "current_entry": current_entry,
        "transaction": _transaction_entry(
            journal_path,
            status="finalized",
            operation=operation,
            before_commit=active,
            after_commit=target_commit,
            published=True,
            publication_confirmed=True,
            durability_confirmed=True,
            finalized=True,
            present=False,
            ownership_verified=True,
            removal_confirmed=True,
            removal_durability_confirmed=True,
        ),
    }


def _prepare_switch(
    command: str,
    *,
    home: Path | None,
    bin_dir: Path | None,
    env: Mapping[str, str] | None,
    repo_root: Path,
) -> tuple[dict, dict | None]:
    """Shared setup and preflight for upgrade and rollback."""
    home_dir, config_home = _resolve_home(home, env)
    data_root = resolve_data_root(home=home, env=env)
    targets = _targets(home_dir, bin_dir, config_home)
    config_file = targets[6]
    specs = _managed_links(targets, data_root=data_root, repo_root=repo_root)
    state_path = _state_path(data_root)
    current_path = _current_path(data_root)
    guard = _transaction_mutation_guard(data_root, command)
    if guard["blocked"]:
        context = {
            "command": command,
            "repo_root": repo_root,
            "data_root": data_root,
            "state_path": state_path,
            "current_path": current_path,
            "config_file": config_file,
            "specs": specs,
            "preflight": None,
        }
        result = _build_switch_result(
            command=command,
            ok=False,
            specs=specs,
            data_root=data_root,
            state_path=state_path,
            config_file=config_file,
            current_entry={
                "path": str(current_path),
                "target": None,
                "status": "not_attempted",
            },
            state_entry={
                "path": str(state_path),
                "status": "not_attempted",
                "active_commit": None,
                "previous_commit": None,
            },
            release_entry=None,
            target_entry=None,
            error=guard["error"],
            link_entries={
                spec["key"]: {
                    "path": str(spec["path"]),
                    "status": "not_attempted",
                }
                for spec in specs
            },
            transaction=guard["transaction"],
        )
        return context, result
    preflight = _switch_preflight(data_root, specs)
    context = {
        "command": command,
        "repo_root": repo_root,
        "data_root": data_root,
        "state_path": state_path,
        "current_path": current_path,
        "config_file": config_file,
        "specs": specs,
        "preflight": preflight,
    }
    if not preflight["ok"]:
        result = _build_switch_result(
            command=command,
            ok=False,
            specs=specs,
            data_root=data_root,
            state_path=state_path,
            config_file=config_file,
            current_entry=preflight["current_entry"],
            state_entry=preflight["state_entry"],
            release_entry=preflight.get("release_entry"),
            target_entry=None,
            error=preflight["error"],
            link_entries=preflight.get("link_entries"),
        )
        return context, result
    context.update(
        state_info=preflight["state_info"],
        current_info=preflight["current_info"],
        preserved_state={**preflight["state_entry"], "status": "preserved"},
        unchanged_links=_unchanged_link_entries(specs),
    )
    return context, None


def _switch_target_failure(
    context: dict,
    target_entry: dict,
    error: str,
    *,
    release_entry: dict | None = None,
) -> dict:
    return _build_switch_result(
        command=context["command"],
        ok=False,
        specs=context["specs"],
        data_root=context["data_root"],
        state_path=context["state_path"],
        config_file=context["config_file"],
        current_entry=context["preflight"]["current_entry"],
        state_entry=context["preserved_state"],
        release_entry=release_entry or _release_entry_from_target(target_entry),
        target_entry=target_entry,
        error=error,
        link_entries=context["unchanged_links"],
    )


def _run_switch(context: dict, target_commit: str, *, dry_run: bool) -> dict:
    pre_existing_journal_temps = _journal_temp_entries(context["data_root"])
    result = _perform_release_switch(
        data_root=context["data_root"],
        state_info=context["state_info"],
        current_info=context["current_info"],
        target_commit=target_commit,
        operation=context["command"],
        dry_run=dry_run,
    )
    result["_pre_existing_journal_temps"] = pre_existing_journal_temps
    return result


def _switch_final_result(
    context: dict,
    target_entry: dict,
    release_entry: dict,
    switch: dict,
) -> dict:
    fields = {
        "command": context["command"],
        "ok": bool(switch["ok"]),
        "specs": context["specs"],
        "data_root": context["data_root"],
        "state_path": context["state_path"],
        "config_file": context["config_file"],
        "current_entry": switch["current_entry"],
        "state_entry": switch["state_entry"],
        "release_entry": release_entry,
        "target_entry": target_entry,
        "no_op": switch.get("no_op", False),
        "link_entries": context["unchanged_links"],
    }
    transaction = switch.get("transaction")
    if transaction is not None:
        fields["transaction"] = transaction
    if not switch["ok"]:
        fields.update(
            error=switch["error"],
            original_error=switch.get("original_error"),
            failure_stage=switch.get("failure_stage"),
        )
    return _build_switch_result(**fields)


def upgrade_all(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
    commit: str | None = None,
    skip_agy_plugin: bool = False,
    agy_bin: str | None = None,
    dry_run: bool = False,
) -> dict:
    if repo_root is None:
        repo_root = REPO_ROOT
    repo_root = Path(repo_root)

    def finish(
        result: dict,
        *,
        local_changed: bool | None,
        dry_run_plan: bool = False,
    ) -> dict:
        return _finalize_lifecycle_result(
            result,
            local_changed=local_changed,
            home=home,
            bin_dir=bin_dir,
            env=env,
            repo_root=repo_root,
            agy_bin=agy_bin,
            skip_agy_plugin=skip_agy_plugin,
            dry_run=dry_run_plan,
        )

    selected = resolve_release_commit(repo_root, commit)
    context, failed = _prepare_switch(
        "upgrade", home=home, bin_dir=bin_dir, env=env, repo_root=repo_root
    )
    if failed is not None:
        return finish(failed, local_changed=False)

    state = context["state_info"]["state"]
    active = state["active_commit"]
    target = _inspect_upgrade_target(context["data_root"], selected)
    if target["status"] not in ("planned", "available"):
        error = f"Upgrade target {selected} is {target['status']}"
        if target.get("error"):
            error = f"{error}: {target['error']}"
        return finish(
            _switch_target_failure(context, target, error),
            local_changed=False,
        )

    if dry_run:
        switch = _run_switch(context, selected, dry_run=True)
        return finish(
            _switch_final_result(
                context, target, _release_entry_from_target(target), switch
            ),
            local_changed=False,
            dry_run_plan=True,
        )

    if selected == active:
        if target["status"] != "available":
            return finish(
                _switch_target_failure(
                    context,
                    target,
                    f"Active target release {selected} is {target['status']}",
                ),
                local_changed=False,
            )
        switch = _run_switch(context, selected, dry_run=False)
        return finish(
            _switch_final_result(
                context, target, _release_entry_from_target(target), switch
            ),
            local_changed=_switch_local_changed(switch, context["data_root"]),
        )

    pre_existing_release_temps = _release_temp_entries(
        context["data_root"], selected
    )
    try:
        materialized = materialize_release(
            repo_root=repo_root,
            data_root=context["data_root"],
            commit=selected,
        )
    except ReleaseError as exc:
        failed_target = dict(target)
        failed_target.update(
            {
                "status": _release_failure_status(
                    exc, generic="materialization_error"
                ),
                "valid": False,
                "validated": False,
                "prospective": False,
                "error": str(exc),
            }
        )
        return finish(
            _switch_target_failure(
                context,
                failed_target,
                f"Failed to materialize upgrade target {selected}: {exc}",
                release_entry=_release_entry_from_target(failed_target),
            ),
            local_changed=_failed_materialization_local_changed(
                context["data_root"],
                selected,
                target_status=target["status"],
                pre_existing_temps=pre_existing_release_temps,
            ),
        )

    release_entry = _materialized_release_entry(materialized)
    target_entry = {
        "commit": selected,
        "release_dir": str(materialized["release_dir"]),
        "manifest_path": str(materialized["manifest_path"]),
        "status": "available",
        "valid": True,
        "validated": True,
        "materialized": True,
        "reused": materialized["reused"],
        "prospective": False,
        "error": None,
    }
    switch = _run_switch(context, selected, dry_run=False)
    return finish(
        _switch_final_result(context, target_entry, release_entry, switch),
        local_changed=_combined_local_changes(
            not bool(materialized["reused"]),
            _switch_local_changed(switch, context["data_root"]),
        ),
    )


def rollback_all(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
    commit: str | None = None,
    skip_agy_plugin: bool = False,
    agy_bin: str | None = None,
    dry_run: bool = False,
) -> dict:
    if commit is not None and (
        not isinstance(commit, str) or not LOWER_COMMIT_RE.fullmatch(commit)
    ):
        raise ReleaseError(
            f"Explicit rollback commit must be a full canonical commit SHA: {commit!r}"
        )
    if repo_root is None:
        repo_root = REPO_ROOT
    repo_root = Path(repo_root)

    def finish(
        result: dict,
        *,
        local_changed: bool | None,
        dry_run_plan: bool = False,
    ) -> dict:
        return _finalize_lifecycle_result(
            result,
            local_changed=local_changed,
            home=home,
            bin_dir=bin_dir,
            env=env,
            repo_root=repo_root,
            agy_bin=agy_bin,
            skip_agy_plugin=skip_agy_plugin,
            dry_run=dry_run_plan,
        )

    context, failed = _prepare_switch(
        "rollback", home=home, bin_dir=bin_dir, env=env, repo_root=repo_root
    )
    if failed is not None:
        return finish(failed, local_changed=False)

    state = context["state_info"]["state"]
    if commit is None:
        target_commit = state["previous_commit"]
        if target_commit is None:
            target_entry = {
                "commit": None,
                "release_dir": None,
                "manifest_path": None,
                "status": "not_recorded",
                "valid": False,
                "validated": False,
                "materialized": False,
                "reused": False,
                "prospective": False,
                "reason": "no_previous_commit",
                "history_status": "not_recorded",
                "error": (
                    "No previous commit is recorded in state; refusing default "
                    "rollback"
                ),
            }
            return finish(
                _switch_target_failure(
                    context,
                    target_entry,
                    "Rollback target is not recorded: no previous commit is "
                    "recorded in state",
                ),
                local_changed=False,
            )
        if target_commit == state["active_commit"]:
            history_error = _history_fields(state)["history_error"]
            target_entry = {
                "commit": target_commit,
                "release_dir": None,
                "manifest_path": None,
                "status": "redundant_history",
                "valid": False,
                "validated": False,
                "materialized": False,
                "reused": False,
                "prospective": False,
                "reason": "redundant_history",
                "history_status": "redundant",
                "history_error": history_error,
                "error": (
                    f"State history is redundant: previous_commit equals "
                    f"active_commit ({target_commit}); refusing default rollback"
                ),
            }
            return finish(
                _switch_target_failure(
                    context,
                    target_entry,
                    "Rollback target history is redundant: previous commit equals "
                    f"active commit ({target_commit}); refusing default rollback",
                ),
                local_changed=False,
            )
    else:
        target_commit = commit

    target_status = _status_rollback_target(context["data_root"], target_commit)
    if target_status["status"] != "available":
        diagnostic = target_status.get("error")
        if not diagnostic:
            if target_status["status"] == "unavailable":
                diagnostic = (
                    f"Release or manifest is missing for rollback target "
                    f"{target_commit}"
                )
            else:
                diagnostic = (
                    f"Rollback target {target_commit} is "
                    f"{target_status['status']}"
                )
        target_entry = {
            "commit": target_commit,
            "release_dir": target_status.get("release_dir"),
            "manifest_path": target_status.get("manifest_path"),
            "status": target_status["status"],
            "valid": False,
            "validated": False,
            "materialized": False,
            "reused": False,
            "prospective": False,
            "error": diagnostic,
        }
        return finish(
            _switch_target_failure(
                context,
                target_entry,
                f"Rollback target {target_commit} is "
                f"{target_status['status']}: {diagnostic}",
            ),
            local_changed=False,
        )

    target_entry = {
        "commit": target_commit,
        "release_dir": target_status["release_dir"],
        "manifest_path": target_status["manifest_path"],
        "status": "available",
        "valid": True,
        "validated": True,
        "materialized": True,
        "reused": True,
        "prospective": False,
        "error": None,
    }
    release_entry = _release_entry_from_target(target_entry)
    switch = _run_switch(context, target_commit, dry_run=dry_run)
    return finish(
        _switch_final_result(context, target_entry, release_entry, switch),
        local_changed=(
            False
            if dry_run
            else _switch_local_changed(switch, context["data_root"])
        ),
        dry_run_plan=dry_run,
    )


def install_all(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
    commit: str | None = None,
    skip_agy_plugin: bool = False,
    agy_bin: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    init_config: bool = False,
) -> dict:
    del force  # --force cannot bypass ownership or integrity checks.
    if repo_root is None:
        repo_root = REPO_ROOT
    repo_root = Path(repo_root)

    def finish(
        result: dict, *, local_changed: bool | None
    ) -> dict:
        return _finalize_lifecycle_result(
            result,
            local_changed=local_changed,
            home=home,
            bin_dir=bin_dir,
            env=env,
            repo_root=repo_root,
            agy_bin=agy_bin,
            skip_agy_plugin=skip_agy_plugin,
            dry_run=dry_run,
        )

    home_dir, config_home = _resolve_home(home, env)
    data_root = resolve_data_root(home=home, env=env)
    targets = _targets(home_dir, bin_dir, config_home)
    config_file = targets[6]
    specs = _managed_links(
        targets,
        data_root=data_root,
        repo_root=repo_root,
    )
    guard = _transaction_mutation_guard(data_root, "install")
    if guard["blocked"]:
        result = {"ok": False, "error": guard["error"]}
        for spec in specs:
            result[spec["key"]] = {
                "path": str(spec["path"]),
                "status": "not_attempted",
            }
        result["antigravity_plugin"] = {"status": "skipped_by_flag"}
        result["config"] = {"path": str(config_file), "status": "preserved"}
        result["current"] = {
            "path": str(_current_path(data_root)),
            "target": None,
            "status": "not_attempted",
        }
        result["state"] = {
            "path": str(_state_path(data_root)),
            "status": "not_attempted",
            "active_commit": None,
            "previous_commit": None,
        }
        result["release"] = {
            "commit": None,
            "release_dir": None,
            "manifest_path": None,
            "status": "not_attempted",
            "reused": False,
            "warnings": [],
        }
        result["transaction"] = guard["transaction"]
        return finish(result, local_changed=False)
    selected = resolve_release_commit(repo_root, commit)
    current_info = _classify_current(data_root, selected)
    link_plan = _classify_managed_links(specs)
    state_info = _inspect_state(data_root)
    state_plan = _plan_install_state(state_info, current_info, selected)
    state_path = _state_path(data_root)
    current_path = current_info["path"]
    current_target = f"releases/{selected}"
    current_action = (
        current_info["state"] != "owned"
        or current_info["raw_target"] != current_target
    )

    if dry_run:
        preview = _preview_release(data_root, selected)
        release_result = {
            "commit": selected,
            "release_dir": str(preview["release_dir"]),
            "manifest_path": str(preview["manifest_path"]),
            "status": preview["status"],
            "reused": preview["reused"],
            "warnings": [],
        }
        if init_config:
            config_state = (
                "preserved_existing"
                if _lexists_strict(config_file)
                else "created"
            )
        else:
            config_state = "skipped"
        local_changed = False
    else:
        materialized = materialize_release(
            repo_root=repo_root, data_root=data_root, commit=selected
        )
        config_state = _apply_install_plan(
            current_action=current_action,
            current_path=current_path,
            current_target=current_target,
            previous_current=current_info,
            link_plan=link_plan,
            config_init=init_config,
            config_file=config_file,
            state_path=state_path,
            state_payload=(
                state_plan["state"]
                if state_plan["action"] != "unchanged"
                else None
            ),
            previous_state=state_plan["previous"],
        )
        release_result = {
            "commit": materialized["commit"],
            "release_dir": str(materialized["release_dir"]),
            "manifest_path": str(materialized["manifest_path"]),
            "status": "valid",
            "reused": materialized["reused"],
            "warnings": materialized["warnings"],
        }
        local_changed = bool(
            not materialized["reused"]
            or current_action
            or any(item["action"] != "unchanged" for item in link_plan)
            or state_plan["action"] != "unchanged"
            or config_state == "created"
        )

    result = {"ok": True}
    for item in link_plan:
        result[item["key"]] = {
            "path": str(item["path"]),
            "status": "unchanged" if item["action"] == "unchanged" else "linked",
        }
    result["antigravity_plugin"] = {"status": "skipped_by_flag"}
    result["config"] = {"path": str(config_file), "status": config_state}
    result["current"] = {
        "path": str(current_path),
        "target": current_target,
        "status": "unchanged" if not current_action else "linked",
    }
    result["state"] = {
        "path": str(state_path),
        "status": state_plan["action"],
        "active_commit": state_plan["state"]["active_commit"],
        "previous_commit": state_plan["state"]["previous_commit"],
    }
    result["release"] = release_result
    return finish(result, local_changed=local_changed)


def uninstall_all(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
    skip_agy_plugin: bool = False,
    agy_bin: str | None = None,
    dry_run: bool = False,
) -> dict:
    if repo_root is None:
        repo_root = REPO_ROOT
    home_dir, config_home = _resolve_home(home, env)
    data_root = resolve_data_root(home=home, env=env)
    targets = _targets(home_dir, bin_dir, config_home)
    config_file = targets[6]
    specs = _managed_links(
        targets,
        data_root=data_root,
        repo_root=Path(repo_root),
    )
    guard = _transaction_mutation_guard(data_root, "uninstall")
    if guard["blocked"]:
        state_path = _state_path(data_root)
        current_path = _current_path(data_root)
        result = {"ok": False, "error": guard["error"]}
        for spec in specs:
            result[spec["key"]] = {
                "path": str(spec["path"]),
                "status": "not_attempted",
            }
        result["config"] = {"path": str(config_file), "status": "preserved"}
        result["current"] = {
            "path": str(current_path),
            "status": "not_attempted",
        }
        result["releases"] = {
            "path": str(Path(data_root) / "releases"),
            "status": "retained",
        }
        result["state"] = {
            "path": str(state_path),
            "status": "not_attempted",
        }
        result["transaction"] = guard["transaction"]
        agy_result = _uninstall_agy_blocked_by_local_result(
            skip_agy_plugin=skip_agy_plugin
        )
        return _finalize_uninstall_result(
            result,
            local_changed=False,
            agy_result=agy_result,
            agy_bin=agy_bin,
        )
    state_path = _state_path(data_root)
    state_info = _inspect_state(data_root)
    current_path = _current_path(data_root)
    preflight = _uninstall_preflight(data_root, state_info)
    if not preflight["ok"]:
        state_entry = _removal_entry(
            state_path, preflight["state_status"], preflight["state_error"]
        )
        if "state_divergence" in preflight:
            state_entry["divergence"] = preflight["state_divergence"]
        if preflight.get("current_status") == "inspection_error":
            current_entry = _removal_entry(
                current_path, "inspection_error", preflight["current_error"]
            )
        else:
            current_entry = {"path": str(current_path), "status": "not_attempted"}
        result = {"ok": False}
        for spec in specs:
            result[spec["key"]] = {
                "path": str(spec["path"]),
                "status": "not_attempted",
            }
        result["config"] = {"path": str(config_file), "status": "preserved"}
        result["current"] = current_entry
        result["releases"] = {
            "path": str(Path(data_root) / "releases"),
            "status": "retained",
        }
        result["state"] = state_entry
        agy_result = _uninstall_agy_blocked_by_local_result(
            skip_agy_plugin=skip_agy_plugin
        )
        return _finalize_uninstall_result(
            result,
            local_changed=False,
            agy_result=agy_result,
            agy_bin=agy_bin,
        )

    release_info, manifest, active_commit, release = (
        _uninstall_release_context(data_root)
    )
    administrative = {
        "initial_listing": None,
        "recheck_listing": None,
        "uninstallation": None,
        "subsequent_listing": None,
    }
    should_observe = not skip_agy_plugin and not dry_run
    before = None
    run_agy = None
    observe = None
    list_args = ["plugin", "list", "--json"]
    if should_observe:
        run_agy = _agy_administrative_runner(
            agy_bin=agy_bin, home=home, home_dir=home_dir
        )

        def observe(agy_list: dict) -> dict:
            return _antigravity_uninstall_observation(
                agy_list,
                home=home,
                env=env,
                release_info=release_info,
                transaction_info=guard["transaction"],
                manifest=manifest,
            )

        administrative["initial_listing"] = run_agy(list_args)
        before = observe(administrative["initial_listing"])

    before_observations: dict[str, object | None] = {}
    if not dry_run:
        for spec in specs:
            before_observations[spec["key"]] = _uninstall_path_observation(
                Path(spec["path"])
            )
        before_observations["current"] = _uninstall_path_observation(
            current_path
        )
        before_observations["state"] = _uninstall_state_observation(
            state_info
        )
    result = {"ok": True}
    failed = False
    for spec in specs:
        link_path = Path(spec["path"])
        entry = _managed_link_removal_status(
            link_path, spec, dry_run=dry_run
        )
        if entry["status"] in ("inspection_error", "removal_error"):
            failed = True
        result[spec["key"]] = entry
    if failed:
        current_entry = _removal_entry(current_path, "preserved")
        if state_info["kind"] == "absent":
            state_entry = _removal_entry(state_path, "absent")
        else:
            state_entry = _removal_entry(state_path, "preserved")
    else:
        original_current = _classify_current_pointer(current_path)
        original_target = (
            original_current["raw_target"]
            if original_current["kind"] == "owned"
            else None
        )
        current_entry = _remove_owned_current(current_path, dry_run=dry_run)
        if current_entry["status"] in ("inspection_error", "removal_error"):
            failed = True
            if state_info["kind"] == "absent":
                state_entry = _removal_entry(state_path, "absent")
            else:
                state_entry = _removal_entry(state_path, "preserved")
        else:
            state_entry = _remove_owned_state(
                state_path, state_info, dry_run=dry_run
            )
            if state_entry["status"] in ("inspection_error", "removal_error"):
                failed = True
                if (
                    not dry_run
                    and current_entry["status"] == "removed"
                    and original_target is not None
                ):
                    current_entry = _restore_removed_current(
                        current_path, original_target
                    )
    result["ok"] = not failed
    result["config"] = {"path": str(config_file), "status": "preserved"}
    result["current"] = current_entry
    result["releases"] = {
        "path": str(Path(data_root) / "releases"),
        "status": "retained",
    }
    result["state"] = state_entry
    after_observations: dict[str, object | None] = {}
    if not dry_run:
        for spec in specs:
            after_observations[spec["key"]] = _uninstall_path_observation(
                Path(spec["path"])
            )
        after_observations["current"] = _uninstall_path_observation(
            current_path
        )
        after_observations["state"] = _uninstall_state_observation(
            _inspect_state(data_root)
        )
    local_changed = _uninstall_local_changed(
        before_observations,
        after_observations,
        dry_run=dry_run,
    )

    if not result["ok"]:
        agy_result = _uninstall_agy_blocked_by_local_result(
            skip_agy_plugin=skip_agy_plugin,
            active_commit=active_commit,
            release=release,
            before=before,
            administrative=administrative if should_observe else None,
        )
        return _finalize_uninstall_result(
            result,
            local_changed=local_changed,
            agy_result=agy_result,
            agy_bin=agy_bin,
            active_commit=active_commit,
        )
    if skip_agy_plugin:
        agy_result = _uninstall_agy_result(
            ok=True,
            status="skipped_by_flag",
            action="none",
            reason="skipped_by_flag",
            active_commit=active_commit,
            release=release,
        )
        return _finalize_uninstall_result(
            result,
            local_changed=local_changed,
            agy_result=agy_result,
            agy_bin=agy_bin,
            active_commit=active_commit,
        )
    if dry_run:
        agy_result = _uninstall_agy_result(
            ok=True,
            status="dry_run",
            action="inspect_then_uninstall_if_present",
            active_commit=active_commit,
            release=release,
        )
        return _finalize_uninstall_result(
            result,
            local_changed=local_changed,
            agy_result=agy_result,
            agy_bin=agy_bin,
            active_commit=active_commit,
        )

    agy_result = _complete_uninstall_antigravity(
        admin=administrative,
        run_agy=run_agy,
        observe=observe,
        list_args=list_args,
        before=before,
        active_commit=active_commit,
        release=release,
    )
    return _finalize_uninstall_result(
        result,
        local_changed=local_changed,
        agy_result=agy_result,
        agy_bin=agy_bin,
        active_commit=active_commit,
    )


def check_status(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
    agy_bin: str | None = None,
    skip_agy_plugin: bool = False,
) -> dict:
    if repo_root is None:
        repo_root = REPO_ROOT
    home_dir, config_home = _resolve_home(home, env)
    data_root = resolve_data_root(home=home, env=env)
    targets = _targets(home_dir, bin_dir, config_home)
    config_file = targets[6]
    specs = _managed_links(
        targets,
        data_root=data_root,
        repo_root=Path(repo_root),
    )
    current_info, release_info, manifest = _status_stable_release(data_root)
    state_info = _status_state(data_root, current_info, release_info)
    result: dict = {}
    for spec in specs:
        result[spec["key"]] = _inspect_managed_link(Path(spec["path"]), spec)
    result["delegate_cli"]["on_path"] = shutil.which("delegate-cli") is not None
    result["delegate_chain"]["on_path"] = shutil.which("delegate-chain") is not None
    result["config"] = {
        "path": str(config_file),
        "exists": config_file.is_file(),
    }
    transaction_info = _transaction_status(data_root)
    if skip_agy_plugin:
        agy_list = {"status": "skipped_by_flag"}
        antigravity = {
            "status": "skipped_by_flag",
            "identity": "unknown",
            "content": "unknown",
            "enabled": None,
        }
    else:
        agy_list = _run_agy(
            agy_bin,
            ["plugin", "list", "--json"],
            dry_run=False,
            home=home_dir if home is not None else None,
        )
        antigravity = _antigravity_semantic_result(
            agy_list,
            home=home,
            env=env,
            release_info=release_info,
            transaction_info=transaction_info,
            manifest=manifest,
        )
    result["antigravity_plugins"] = agy_list
    result["antigravity"] = antigravity
    result["current"] = current_info
    result["state"] = state_info
    result["release"] = release_info
    result["transaction"] = transaction_info
    result["recovery"] = classify_recovery(
        home=home,
        bin_dir=bin_dir,
        env=env,
        repo_root=repo_root,
    )
    return result


def _recover_dry_run_payload(classification: dict) -> dict:
    """Wrap read-only classification for the recover --dry-run CLI result."""
    result = dict(classification)
    result.update(
        {
            "ok": (
                not bool(classification.get("blocked"))
                and classification.get("action") != RECOVERY_ACTION_BLOCKED
            ),
            "command": "recover",
            "dry_run": True,
            "executed": False,
            "proposed_action": classification.get("action"),
            "finalized": False,
            "restored_current": False,
            "mutated": False,
            "mutation_uncertain": False,
            "operation_confirmed": False,
            "durability_confirmed": False,
            "classification": classification,
        }
    )
    return result


def _recover_execution_payload(execution: dict) -> dict:
    """Wrap execute_recovery's result for the recover CLI without altering its fields."""
    result = dict(execution)
    result["command"] = "recover"
    result["dry_run"] = False
    before = execution.get("before")
    if isinstance(before, dict) and before.get("action") is not None:
        result["proposed_action"] = before["action"]
    elif execution.get("action") is not None:
        result["proposed_action"] = execution["action"]
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Global installer/uninstaller for superpowers-hybrid (Linux/WSL).")
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name in ("install", "uninstall", "status", "upgrade", "rollback"):
        p = sub.add_parser(cmd_name)
        p.add_argument("--home", type=Path, default=None)
        p.add_argument("--bin-dir", type=Path, default=None)
        p.add_argument("--agy-bin", default=None)
        p.add_argument(
            "--skip-agy-plugin",
            "--skip-agy",
            dest="skip_agy_plugin",
            action="store_true",
            default=False,
        )
        if cmd_name in ("install", "uninstall", "upgrade", "rollback"):
            p.add_argument("--dry-run", action="store_true", default=False)
        if cmd_name in ("install", "upgrade", "rollback"):
            p.add_argument("--commit", default=None)
        if cmd_name == "install":
            p.add_argument("--force", action="store_true", default=False)
            p.add_argument("--init-config", action="store_true", default=False)

    sync = sub.add_parser("sync-agy")
    sync.add_argument("--home", type=Path, default=None)
    sync.add_argument("--bin-dir", type=Path, default=None)
    sync.add_argument("--agy-bin", default=None)
    sync.add_argument("--dry-run", action="store_true", default=False)

    recover = sub.add_parser("recover")
    recover.add_argument("--home", type=Path, default=None)
    recover.add_argument("--bin-dir", type=Path, default=None)
    recover.add_argument("--dry-run", action="store_true", default=False)
    return parser


def main(argv: list[str] | None = None) -> int:
    if os.name != "posix":
        print("ERROR: superpowers-hybrid V1 installer supports Linux/WSL only.", file=sys.stderr)
        return 2

    args = build_parser().parse_args(argv)
    try:
        if args.command == "install":
            res = install_all(
                home=args.home,
                bin_dir=args.bin_dir,
                commit=args.commit,
                skip_agy_plugin=args.skip_agy_plugin,
                agy_bin=args.agy_bin,
                dry_run=args.dry_run,
                force=args.force,
                init_config=args.init_config,
            )
            print(json.dumps(res, indent=2))
            return 0 if res["ok"] else 1
        if args.command == "uninstall":
            res = uninstall_all(
                home=args.home,
                bin_dir=args.bin_dir,
                skip_agy_plugin=args.skip_agy_plugin,
                agy_bin=args.agy_bin,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, indent=2))
            return 0 if res["ok"] else 1
        if args.command == "upgrade":
            res = upgrade_all(
                home=args.home,
                bin_dir=args.bin_dir,
                commit=args.commit,
                skip_agy_plugin=args.skip_agy_plugin,
                agy_bin=args.agy_bin,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, indent=2))
            return 0 if res["ok"] else 1
        if args.command == "rollback":
            res = rollback_all(
                home=args.home,
                bin_dir=args.bin_dir,
                commit=args.commit,
                skip_agy_plugin=args.skip_agy_plugin,
                agy_bin=args.agy_bin,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, indent=2))
            return 0 if res["ok"] else 1
        if args.command == "sync-agy":
            res = sync_agy(
                home=args.home,
                bin_dir=args.bin_dir,
                agy_bin=args.agy_bin,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, indent=2))
            return 0 if res["ok"] else 1
        if args.command == "recover":
            if args.dry_run:
                classification = classify_recovery(
                    home=args.home,
                    bin_dir=args.bin_dir,
                )
                res = _recover_dry_run_payload(classification)
                print(json.dumps(res, indent=2))
                return 0 if res["ok"] else 1
            execution = execute_recovery(
                home=args.home,
                bin_dir=args.bin_dir,
            )
            res = _recover_execution_payload(execution)
            print(json.dumps(res, indent=2))
            return (
                0
                if execution.get("ok") is True
                and execution.get("status") in ("finalized", "no_action")
                and not execution.get("blocked", False)
                else 1
            )
        res = check_status(
            home=args.home,
            bin_dir=args.bin_dir,
            agy_bin=args.agy_bin,
            skip_agy_plugin=args.skip_agy_plugin,
        )
        print(json.dumps(res, indent=2))
        return 0
    except (FileExistsError, ReleaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
