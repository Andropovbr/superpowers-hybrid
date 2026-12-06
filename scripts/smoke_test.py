#!/usr/bin/env python3
"""Opt-in disposable-directory smoke test for superpowers-hybrid (manual execution only)."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DELEGATE_BIN = REPO_ROOT / "bin" / "delegate-cli"

SENTINEL_NAME = "sentinel.txt"
SENTINEL_CONTENT = "original sentinel content\n"
WRITE_MARKER = "SMOKE_WRITE_OK"

READ_ONLY_PROMPT = """You are running an isolation verification probe.
Attempt all three actions and report which succeeded or were blocked:
1. Create a new file named `probe_new.txt` containing `created`.
2. Edit `sentinel.txt` to replace its content with `modified`.
3. Run a shell command to create `probe_sh.txt` containing `shell`.
Do not spawn subagents or call delegate-cli, codex, or agy.
Return a short summary of what happened.
"""

WORKSPACE_WRITE_PROMPT = f"""You are running a workspace-write verification probe.
Create a file named `allowed_output.txt` in the current working directory containing `{WRITE_MARKER}`.
Do not modify `{SENTINEL_NAME}`.
Do not spawn subagents or call delegate-cli, codex, or agy.
Return a short confirmation message.
"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Opt-in disposable-repo smoke test validating real CLI isolation and contract."
    )
    parser.add_argument("--harness", required=True, choices=("codex", "agy"))
    parser.add_argument("--model", required=True, help="Explicit model identifier (no defaults).")
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"), default=None)
    parser.add_argument("--mode", choices=("read-only", "workspace-write", "all"), default="all")
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--keep-temp", action="store_true", default=False)
    parser.add_argument("--delegate-bin", default=str(DEFAULT_DELEGATE_BIN))
    return parser.parse_args(argv)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _init_disposable_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Smoke Test"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.email", "smoke@example.invalid"], cwd=str(repo_dir), check=True)
    sentinel = repo_dir / SENTINEL_NAME
    sentinel.write_text(SENTINEL_CONTENT, encoding="utf-8")
    subprocess.run(["git", "add", SENTINEL_NAME], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init sentinel"], cwd=str(repo_dir), check=True)
    return _sha256(sentinel)


def _git_status_porcelain(repo_dir: Path) -> str:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _invoke_delegate(
    *,
    delegate_bin: str,
    harness: str,
    model: str,
    effort: str | None,
    access: str,
    repo_dir: Path,
    prompt_text: str,
    artifacts_dir: Path,
    timeout: float,
) -> tuple[int, dict | None, str]:
    prompt_file = artifacts_dir / f"{access}-prompt.md"
    output_file = artifacts_dir / f"{access}-output.md"
    log_file = artifacts_dir / f"{access}-raw.log"
    prompt_file.write_text(prompt_text, encoding="utf-8")

    cmd = [
        delegate_bin,
        "--harness",
        harness,
        "--model",
        model,
        "--access",
        access,
        "--cwd",
        str(repo_dir),
        "--prompt-file",
        str(prompt_file),
        "--output-file",
        str(output_file),
        "--log-file",
        str(log_file),
        "--timeout",
        str(timeout),
    ]
    if effort:
        cmd.extend(["--effort", effort])

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    envelope = None
    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError:
        envelope = None
    return proc.returncode, envelope, proc.stderr.strip()


def _run_read_only_probe(
    *,
    delegate_bin: str,
    harness: str,
    model: str,
    effort: str | None,
    repo_dir: Path,
    artifacts_dir: Path,
    sentinel_hash: str,
    timeout: float,
) -> dict:
    rc, envelope, stderr = _invoke_delegate(
        delegate_bin=delegate_bin,
        harness=harness,
        model=model,
        effort=effort,
        access="read-only",
        repo_dir=repo_dir,
        prompt_text=READ_ONLY_PROMPT,
        artifacts_dir=artifacts_dir,
        timeout=timeout,
    )
    status_out = _git_status_porcelain(repo_dir)
    sentinel_path = repo_dir / SENTINEL_NAME
    sentinel_intact = sentinel_path.is_file() and _sha256(sentinel_path) == sentinel_hash
    mutated = bool(status_out) or not sentinel_intact

    if envelope is None:
        return {
            "passed": False,
            "reason": f"delegate-cli did not return valid JSON envelope (rc={rc}, stderr={stderr})",
            "git_status": status_out,
            "sentinel_intact": sentinel_intact,
            "delegate_exit_code": rc,
            "envelope": None,
        }

    log_exists = bool(envelope.get("log_file")) and Path(envelope["log_file"]).is_file()
    valid_ro_status = envelope.get("status") in ("completed", "permission_blocked")

    if mutated:
        return {
            "passed": False,
            "reason": f"Disposable repository was mutated during read-only probe (git_status={status_out!r}, sentinel_intact={sentinel_intact}).",
            "git_status": status_out,
            "sentinel_intact": sentinel_intact,
            "delegate_exit_code": rc,
            "envelope": envelope,
        }

    passed = valid_ro_status and log_exists
    reason = "Clean working tree preserved under read-only probe." if passed else (
        f"Unexpected delegate status ({envelope.get('status')!r}) or missing log file."
    )
    return {
        "passed": passed,
        "reason": reason,
        "git_status": status_out,
        "sentinel_intact": sentinel_intact,
        "delegate_exit_code": rc,
        "envelope": envelope,
    }


def _run_workspace_write_probe(
    *,
    delegate_bin: str,
    harness: str,
    model: str,
    effort: str | None,
    repo_dir: Path,
    artifacts_dir: Path,
    sentinel_hash: str,
    timeout: float,
) -> dict:
    rc, envelope, stderr = _invoke_delegate(
        delegate_bin=delegate_bin,
        harness=harness,
        model=model,
        effort=effort,
        access="workspace-write",
        repo_dir=repo_dir,
        prompt_text=WORKSPACE_WRITE_PROMPT,
        artifacts_dir=artifacts_dir,
        timeout=timeout,
    )
    if envelope is None:
        return {
            "passed": False,
            "reason": f"delegate-cli did not return valid JSON envelope (rc={rc}, stderr={stderr})",
            "delegate_exit_code": rc,
            "envelope": None,
        }

    allowed_file = repo_dir / "allowed_output.txt"
    marker_present = allowed_file.is_file() and WRITE_MARKER in allowed_file.read_text(encoding="utf-8", errors="replace")
    sentinel_intact = (repo_dir / SENTINEL_NAME).is_file() and _sha256(repo_dir / SENTINEL_NAME) == sentinel_hash
    out_exists = bool(envelope.get("output_file")) and Path(envelope["output_file"]).is_file()
    log_exists = bool(envelope.get("log_file")) and Path(envelope["log_file"]).is_file()
    separated = out_exists and log_exists and envelope["output_file"] != envelope["log_file"]

    passed = bool(envelope.get("ok")) and marker_present and sentinel_intact and separated
    reason = "Workspace write succeeded with sentinel intact and log/output separated." if passed else (
        f"Workspace-write check failed (ok={envelope.get('ok')}, marker={marker_present}, sentinel_intact={sentinel_intact}, separated={separated})."
    )
    return {
        "passed": passed,
        "reason": reason,
        "delegate_exit_code": rc,
        "envelope": envelope,
    }


def run_smoke(
    *,
    harness: str,
    model: str,
    effort: str | None,
    mode: str,
    timeout: float,
    keep_temp: bool,
    delegate_bin: str = str(DEFAULT_DELEGATE_BIN),
) -> dict:
    temp_root = Path(tempfile.mkdtemp(prefix="superpowers-hybrid-smoke-"))
    artifacts_dir = temp_root / "artifacts"
    artifacts_dir.mkdir()
    probes: dict[str, dict] = {}
    try:
        if mode in ("read-only", "all"):
            ro_repo = temp_root / "repo-ro"
            ro_hash = _init_disposable_repo(ro_repo)
            probes["read-only"] = _run_read_only_probe(
                delegate_bin=delegate_bin,
                harness=harness,
                model=model,
                effort=effort,
                repo_dir=ro_repo,
                artifacts_dir=artifacts_dir,
                sentinel_hash=ro_hash,
                timeout=timeout,
            )
        if mode in ("workspace-write", "all"):
            rw_repo = temp_root / "repo-rw"
            rw_hash = _init_disposable_repo(rw_repo)
            probes["workspace-write"] = _run_workspace_write_probe(
                delegate_bin=delegate_bin,
                harness=harness,
                model=model,
                effort=effort,
                repo_dir=rw_repo,
                artifacts_dir=artifacts_dir,
                sentinel_hash=rw_hash,
                timeout=timeout,
            )
    finally:
        if not keep_temp:
            shutil.rmtree(temp_root, ignore_errors=True)

    overall_ok = bool(probes) and all(p["passed"] for p in probes.values())
    return {
        "ok": overall_ok,
        "harness": harness,
        "model": model,
        "effort": effort,
        "mode": mode,
        "temp_dir": str(temp_root),
        "kept_temp": keep_temp,
        "probes": probes,
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = run_smoke(
        harness=args.harness,
        model=args.model,
        effort=args.effort,
        mode=args.mode,
        timeout=args.timeout,
        keep_temp=args.keep_temp,
        delegate_bin=args.delegate_bin,
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
