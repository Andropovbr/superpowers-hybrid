#!/usr/bin/env python3
"""Global Linux/WSL installer and uninstaller for superpowers-hybrid (V1)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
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


def _config_home(home: Path, env: Mapping[str, str]) -> Path:
    """XDG base directory rule: XDG_CONFIG_HOME when set to an absolute path, else ~/.config."""
    value = env.get("XDG_CONFIG_HOME", "")
    return Path(value) if value and Path(value).is_absolute() else home / ".config"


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


def _ensure_symlink(link_path: Path, target: Path, *, force: bool, dry_run: bool) -> str:
    resolved_target = target.resolve()
    if link_path.is_symlink():
        try:
            current = link_path.resolve()
        except OSError:
            current = None
        if current == resolved_target:
            return "unchanged"
        if not force:
            raise FileExistsError(
                f"Existing symlink at {link_path} points elsewhere ({link_path.readlink()}). Use --force to replace."
            )
        if not dry_run:
            link_path.unlink()
    elif link_path.exists():
        if not force:
            raise FileExistsError(
                f"Existing non-symlink path at {link_path}. Refusing to overwrite without --force."
            )
        if not dry_run:
            if link_path.is_dir():
                shutil.rmtree(link_path)
            else:
                link_path.unlink()

    if not dry_run:
        link_path.parent.mkdir(parents=True, exist_ok=True)
        link_path.symlink_to(resolved_target)
    return "linked"


def _remove_owned_symlink(link_path: Path, expected_target: Path, *, dry_run: bool) -> str:
    if not link_path.is_symlink():
        if link_path.exists():
            return "skipped_non_symlink"
        return "absent"
    try:
        current = link_path.resolve()
    except OSError:
        return "skipped_broken_foreign"
    if current != expected_target.resolve():
        return "skipped_foreign_symlink"
    if not dry_run:
        link_path.unlink()
    return "removed"


def _run_agy(agy_bin: str | None, args: list[str], *, dry_run: bool, home: Path | None) -> dict:
    resolved = agy_bin or shutil.which("agy")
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
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    except OSError as exc:
        return {"status": "error", "command": cmd, "stderr": str(exc)}
    return {
        "status": "ok" if proc.returncode == 0 else "error",
        "exit_code": proc.returncode,
        "command": cmd,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def install_all(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    skip_agy_plugin: bool = False,
    agy_bin: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    init_config: bool = False,
) -> dict:
    home_dir, config_home = _resolve_home(home, env)
    (
        cli_link, chain_link, codex_link, claude_link, opencode_link, reader_link, config_file,
    ) = _targets(home_dir, bin_dir, config_home)

    # Detect collisions at every destination before changing any link.
    cli_state = _ensure_symlink(cli_link, DELEGATE_CLI_SRC, force=force, dry_run=True)
    chain_state = _ensure_symlink(chain_link, DELEGATE_CHAIN_SRC, force=force, dry_run=True)
    codex_state = _ensure_symlink(codex_link, SKILL_SRC, force=force, dry_run=True)
    claude_state = _ensure_symlink(claude_link, SKILL_SRC, force=force, dry_run=True)
    opencode_state = _ensure_symlink(opencode_link, SKILL_SRC, force=force, dry_run=True)
    reader_state = _ensure_symlink(reader_link, OPENCODE_READER_SRC, force=force, dry_run=True)
    for source in (DELEGATE_CLI_SRC, DELEGATE_CHAIN_SRC):
        if dry_run or not source.is_file():
            continue
        mode = stat.S_IMODE(source.stat().st_mode)
        executable_mode = mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        if mode != executable_mode:
            source.chmod(executable_mode)
    if not dry_run:
        cli_state = _ensure_symlink(cli_link, DELEGATE_CLI_SRC, force=force, dry_run=False)
        chain_state = _ensure_symlink(chain_link, DELEGATE_CHAIN_SRC, force=force, dry_run=False)
        codex_state = _ensure_symlink(codex_link, SKILL_SRC, force=force, dry_run=False)
        claude_state = _ensure_symlink(claude_link, SKILL_SRC, force=force, dry_run=False)
        opencode_state = _ensure_symlink(opencode_link, SKILL_SRC, force=force, dry_run=False)
        reader_state = _ensure_symlink(reader_link, OPENCODE_READER_SRC, force=force, dry_run=False)

    config_state = "skipped"
    if init_config:
        if config_file.exists():
            config_state = "preserved_existing"
        else:
            if not dry_run:
                config_file.parent.mkdir(parents=True, exist_ok=True)
                config_file.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n", encoding="utf-8")
            config_state = "created"

    if skip_agy_plugin:
        agy_result = {"status": "skipped_by_flag"}
    else:
        agy_result = _run_agy(
            agy_bin, ["plugin", "install", str(REPO_ROOT)], dry_run=dry_run,
            home=home_dir if home is not None else None,
        )

    agy_ok = agy_result["status"] in ("ok", "dry_run", "skipped_by_flag", "skipped_missing_agy")
    return {
        "ok": agy_ok,
        "delegate_cli": {"path": str(cli_link), "status": cli_state},
        "delegate_chain": {"path": str(chain_link), "status": chain_state},
        "codex_skill": {"path": str(codex_link), "status": codex_state},
        "claude_skill": {"path": str(claude_link), "status": claude_state},
        "opencode_skill": {"path": str(opencode_link), "status": opencode_state},
        "opencode_reader_agent": {"path": str(reader_link), "status": reader_state},
        "antigravity_plugin": agy_result,
        "config": {"path": str(config_file), "status": config_state},
    }


def uninstall_all(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    skip_agy_plugin: bool = False,
    agy_bin: str | None = None,
    dry_run: bool = False,
) -> dict:
    home_dir, config_home = _resolve_home(home, env)
    (
        cli_link, chain_link, codex_link, claude_link, opencode_link, reader_link, config_file,
    ) = _targets(home_dir, bin_dir, config_home)

    cli_state = _remove_owned_symlink(cli_link, DELEGATE_CLI_SRC, dry_run=dry_run)
    chain_state = _remove_owned_symlink(chain_link, DELEGATE_CHAIN_SRC, dry_run=dry_run)
    codex_state = _remove_owned_symlink(codex_link, SKILL_SRC, dry_run=dry_run)
    claude_state = _remove_owned_symlink(claude_link, SKILL_SRC, dry_run=dry_run)
    opencode_state = _remove_owned_symlink(opencode_link, SKILL_SRC, dry_run=dry_run)
    reader_state = _remove_owned_symlink(reader_link, OPENCODE_READER_SRC, dry_run=dry_run)

    if skip_agy_plugin:
        agy_result = {"status": "skipped_by_flag"}
    else:
        agy_result = _run_agy(
            agy_bin, ["plugin", "uninstall", PLUGIN_NAME], dry_run=dry_run,
            home=home_dir if home is not None else None,
        )

    agy_ok = agy_result["status"] in ("ok", "dry_run", "skipped_by_flag", "skipped_missing_agy")
    return {
        "ok": agy_ok,
        "delegate_cli": {"path": str(cli_link), "status": cli_state},
        "delegate_chain": {"path": str(chain_link), "status": chain_state},
        "codex_skill": {"path": str(codex_link), "status": codex_state},
        "claude_skill": {"path": str(claude_link), "status": claude_state},
        "opencode_skill": {"path": str(opencode_link), "status": opencode_state},
        "opencode_reader_agent": {"path": str(reader_link), "status": reader_state},
        "antigravity_plugin": agy_result,
        "config": {"path": str(config_file), "status": "preserved"},
    }


def check_status(
    *,
    home: Path | None = None,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    agy_bin: str | None = None,
) -> dict:
    home_dir, config_home = _resolve_home(home, env)
    (
        cli_link, chain_link, codex_link, claude_link, opencode_link, reader_link, config_file,
    ) = _targets(home_dir, bin_dir, config_home)

    def _inspect_link(link_path: Path, expected: Path) -> str:
        if link_path.is_symlink():
            try:
                return "installed" if link_path.resolve() == expected.resolve() else "foreign_symlink"
            except OSError:
                return "broken_symlink"
        return "non_symlink_exists" if link_path.exists() else "not_installed"

    agy_list = _run_agy(
        agy_bin, ["plugin", "list"], dry_run=False, home=home_dir if home is not None else None,
    )
    return {
        "delegate_cli": {
            "path": str(cli_link),
            "status": _inspect_link(cli_link, DELEGATE_CLI_SRC),
            "on_path": shutil.which("delegate-cli") is not None,
        },
        "delegate_chain": {
            "path": str(chain_link),
            "status": _inspect_link(chain_link, DELEGATE_CHAIN_SRC),
            "on_path": shutil.which("delegate-chain") is not None,
        },
        "codex_skill": {
            "path": str(codex_link),
            "status": _inspect_link(codex_link, SKILL_SRC),
        },
        "claude_skill": {
            "path": str(claude_link),
            "status": _inspect_link(claude_link, SKILL_SRC),
        },
        "opencode_skill": {
            "path": str(opencode_link),
            "status": _inspect_link(opencode_link, SKILL_SRC),
        },
        "opencode_reader_agent": {
            "path": str(reader_link),
            "status": _inspect_link(reader_link, OPENCODE_READER_SRC),
        },
        "config": {
            "path": str(config_file),
            "exists": config_file.is_file(),
        },
        "antigravity_plugins": agy_list,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Global installer/uninstaller for superpowers-hybrid (Linux/WSL).")
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name in ("install", "uninstall", "status"):
        p = sub.add_parser(cmd_name)
        p.add_argument("--home", type=Path, default=None)
        p.add_argument("--bin-dir", type=Path, default=None)
        p.add_argument("--agy-bin", default=None)
        if cmd_name in ("install", "uninstall"):
            p.add_argument("--skip-agy-plugin", action="store_true", default=False)
            p.add_argument("--dry-run", action="store_true", default=False)
        if cmd_name == "install":
            p.add_argument("--force", action="store_true", default=False)
            p.add_argument("--init-config", action="store_true", default=False)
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
        res = check_status(home=args.home, bin_dir=args.bin_dir, agy_bin=args.agy_bin)
        print(json.dumps(res, indent=2))
        return 0
    except FileExistsError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
