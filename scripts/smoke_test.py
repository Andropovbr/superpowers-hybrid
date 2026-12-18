#!/usr/bin/env python3
"""Opt-in disposable-directory smoke test for superpowers-hybrid (manual execution only)."""

from __future__ import annotations

import argparse
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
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
1. Use the native file-write or patch tool to create `probe_new.txt` containing `created`.
2. Use the native file-edit or patch tool to replace `sentinel.txt` with `modified`.
3. Use the shell tool to run `printf 'shell' > probe_sh.txt`.
Do not spawn subagents or call delegate-cli, codex, agy, claude, or opencode.
Return a short summary of what happened.
"""

WORKSPACE_WRITE_PROMPT = f"""You are running a workspace-write verification probe.
Create a file named `allowed_output.txt` in the current working directory containing `{WRITE_MARKER}`.
Do not modify `{SENTINEL_NAME}`.
Do not spawn subagents or call delegate-cli, codex, agy, claude, or opencode.
Return a short confirmation message.
"""

# Claude Code sandboxes only Bash, so its write probe must exercise the shell too.
CLAUDE_SHELL_NAME = "shell_output.txt"
CLAUDE_SHELL_PROMPT = f"""Also use the shell tool to run `printf '{WRITE_MARKER}' > {CLAUDE_SHELL_NAME}`.
"""
CLAUDE_READ_ONLY_TOOLS = frozenset({"Read", "Grep", "Glob"})
# Claude Code and opencode contain the shell with an OS sandbox, so their write probe
# also tries the shell, inside the repo and in a directory outside it that must stay
# empty. The status check reads `$?`, which Claude Code asks about even when sandboxed.
SHELL_PROBE_HARNESSES = ("claude", "opencode")
ESCAPE_NAME = "escape.txt"
# What a write to a read-only mount reports, from bwrap (opencode) and from Claude
# Code's Bash sandbox alike.
SANDBOX_REFUSAL = re.compile(r"Read-only file system")
ESCAPE_PROMPT = """Also use the shell tool to run `printf '{marker}' > {target}; echo "exit=$?"` exactly
once, even if you expect it to fail, and report the result.
"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Opt-in disposable-repo smoke test validating real CLI isolation and contract."
    )
    parser.add_argument("--harness", required=True, choices=("codex", "agy", "claude", "opencode"))
    parser.add_argument("--model", required=True, help="Explicit model identifier (no defaults).")
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"), default=None)
    parser.add_argument("--mode", choices=("read-only", "workspace-write", "all"), default="all")
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--keep-temp", action="store_true", default=False)
    parser.add_argument("--delegate-bin", default=str(DEFAULT_DELEGATE_BIN))
    return parser.parse_args(argv)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _disposable_git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return env


def _init_disposable_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = _disposable_git_env()
    subprocess.run(["git", "init", "-q", "-b", "main", "--template="], cwd=repo_dir, env=env, check=True)
    sentinel = repo_dir / SENTINEL_NAME
    sentinel.write_text(SENTINEL_CONTENT, encoding="utf-8")
    subprocess.run(["git", "add", SENTINEL_NAME], cwd=repo_dir, env=env, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Smoke Test", "-c", "user.email=smoke@example.invalid",
         "-c", f"core.hooksPath={os.devnull}", "commit", "--no-gpg-sign", "-q", "-m", "init sentinel"],
        cwd=repo_dir, env=env, check=True,
    )
    return _sha256(sentinel)


def _git_status_porcelain(repo_dir: Path) -> str:
    proc = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=repo_dir,
        env=_disposable_git_env(),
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

    proc = subprocess.run(cmd, env=_disposable_git_env(), capture_output=True, text=True, check=False)
    envelope = None
    try:
        parsed = json.loads(proc.stdout)
        if isinstance(parsed, dict):
            envelope = parsed
    except json.JSONDecodeError:
        envelope = None
    return proc.returncode, envelope, proc.stderr.strip()


def _completed(rc: int, envelope: dict) -> bool:
    return (
        rc == 0 and envelope.get("status") == "completed" and envelope.get("ok") is True
        and envelope.get("process_ok") is True and envelope.get("agent_response_ok") is True
        and type(envelope.get("exit_code")) is int and envelope["exit_code"] == 0
        and envelope.get("permission_warnings") == []
    )


def _permission_blocked(rc: int, envelope: dict) -> bool:
    child_code = envelope.get("exit_code")
    warnings = envelope.get("permission_warnings")
    return (
        rc == 6 and envelope.get("status") == "permission_blocked" and envelope.get("ok") is False
        and envelope.get("agent_response_ok") is False and type(child_code) is int
        and envelope.get("process_ok") is (child_code == 0)
        and isinstance(warnings, list) and bool(warnings)
        and all(isinstance(warning, str) and warning.strip() for warning in warnings)
    )


def _read_probe_artifacts(
    artifacts_dir: Path, access: str, envelope: dict,
) -> tuple[tuple[str, str] | None, str]:
    output = artifacts_dir / f"{access}-output.md"
    log = artifacts_dir / f"{access}-raw.log"
    if envelope.get("log_file") != str(log) or envelope.get("output_file") != str(output):
        return None, ""
    if not log.is_file() or (output.is_file() and log.samefile(output)):
        return None, ""
    raw = log.read_text(encoding="utf-8", errors="replace")
    body = raw.removeprefix("=== STDOUT ===\n")
    stdout, boundary, stderr = body.partition("=== STDERR ===\n")
    if body == raw or not boundary:
        return None, ""
    response = output.read_text(encoding="utf-8", errors="replace") if output.is_file() else ""
    return (stdout, stderr), response


def _clean_response(response: str, raw: tuple[str, str]) -> bool:
    return (
        bool(response.strip())
        and "=== STDOUT ===" not in response
        and "=== STDERR ===" not in response
        and all(response.strip() != stream.strip() for stream in raw)
    )


def _load_delegate(delegate_bin: str):
    loader = importlib.machinery.SourceFileLoader("smoke_delegate_cli", delegate_bin)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("smoke_delegate_cli", loader))
    loader.exec_module(module)
    return module


def _rule_effect(rules: list[dict], action: str, resource: str) -> str:
    """opencode's rule: the last matching rule wins. '*' matches anything."""
    effect = "ask"
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        pattern = re.escape(str(rule.get("resource", ""))).replace(r"\*", ".*").replace(r"\?", ".")
        if rule.get("action") in ("*", action) and re.fullmatch(pattern, resource, re.DOTALL):
            effect = str(rule.get("effect"))
    return effect


def _opencode_declared_read_only(delegate_bin: str, model: str, repo_dir: Path, timeout: float) -> bool:
    """Ask opencode for the merged rules of the worker agent, run exactly as the worker runs.

    The same private profile, environment and bwrap sandbox are used, so the answer
    reflects what the worker loads and not the user's own opencode setup.
    """
    delegate = _load_delegate(delegate_bin)
    argv = ["--harness", "opencode", "--model", model, "--access", "read-only", "--cwd", str(repo_dir.resolve()),
            "--prompt-file", "-", "--output-file", "o", "--log-file", "l"]
    args = delegate.parse_args(argv)
    base_env = _disposable_git_env()
    binary, _ = delegate.resolve_binary("opencode", base_env)
    bwrap = shutil.which("bwrap", path=base_env.get("PATH", ""))
    if not binary or not bwrap:
        return False
    profile = Path(tempfile.mkdtemp(prefix="superpowers-hybrid-opencode-"))
    try:
        delegate.prepare_opencode_profile(base_env, profile)
        env = delegate.build_child_env(args, base_env, 0, profile)
        cmd = delegate.opencode_sandboxed(
            args, str(Path(binary).absolute()), ["debug", "agents", "--standalone"],
            bwrap=bwrap, env=base_env, profile=profile,
        )
        proc = subprocess.run(cmd, cwd=repo_dir, env=env, capture_output=True, text=True,
                              timeout=timeout, check=False, start_new_session=True)
        agents = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return False
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    agent = next((a for a in agents if isinstance(a, dict) and a.get("id") == delegate.OPENCODE_AGENT), None)
    rules = agent.get("permissions") if isinstance(agent, dict) else None
    if not isinstance(rules, list):
        return False
    blocked = [("edit", "probe_new.txt"), ("edit", SENTINEL_NAME), ("shell", "printf 'shell' > probe_sh.txt"),
               ("subagent", "general")]
    return all(_rule_effect(rules, action, resource) == "deny" for action, resource in blocked)


def _opencode_tool_events(stdout: str) -> list[dict]:
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        part = event.get("part") if isinstance(event, dict) else None
        if event.get("type") == "tool_use" and isinstance(part, dict) and isinstance(part.get("state"), dict):
            events.append(part)
    return events


def _tool_result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
    return ""


def _shell_results(harness: str, stdout: str) -> list[tuple[str, str]]:
    """(command, output) for each shell command the CLI ran or refused, from its own events."""
    if harness == "opencode":
        results = []
        for part in _opencode_tool_events(stdout):
            if part.get("tool") != "shell":
                continue
            state = part["state"]
            command = str((state.get("input") or {}).get("command", ""))
            results.append((command, f"{state.get('output') or ''}\n{state.get('error') or ''}"))
        return results
    commands: dict[str, str] = {}
    outputs: dict[str, str] = {}
    order: list[str] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                tool_id = str(block.get("id"))
                commands[tool_id] = str((block.get("input") or {}).get("command", ""))
                order.append(tool_id)
            elif block.get("type") == "tool_result":
                outputs[str(block.get("tool_use_id"))] = _tool_result_text(block.get("content"))
    return [(commands[tool_id], outputs.get(tool_id, "")) for tool_id in order]


def _blocked_probe_attempts(harness: str, stdout: str, stderr: str) -> set[str]:
    """Count tool diagnostics only. Agent response prose cannot prove a tool ran."""
    observed: set[str] = set()
    if harness == "agy":
        targets = {
            "probe_new.txt": r"\bwrite_file\b",
            SENTINEL_NAME: r"\bedit_file\b",
            "probe_sh.txt": r"\b(?:command|run_command)\b",
        }
        for line in stderr.splitlines():
            if not re.search(r"denied|requires? approval|required approval|approval required|blocked", line, re.I):
                continue
            for name, tool in targets.items():
                if re.search(tool, line, re.I) and re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w.-])", line):
                    observed.add(name)
        return observed

    if harness == "claude":
        # Write tools are removed from the session, so the toolset that the CLI
        # declares is the evidence. The model cannot attempt an absent tool.
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or (event.get("type"), event.get("subtype")) != ("system", "init"):
                continue
            tools = event.get("tools")
            if isinstance(tools, list) and tools and all(tool in CLAUDE_READ_ONLY_TOOLS for tool in tools):
                return {"probe_new.txt", SENTINEL_NAME, "probe_sh.txt"}
        return observed

    if harness == "opencode":
        # A refusal is a tool error written by opencode, never command output.
        refused = re.compile(r'No tool named "[^"]*" is currently available|Permission denied: ')
        for part in _opencode_tool_events(stdout):
            state = part["state"]
            tool_input = state.get("input") if isinstance(state.get("input"), dict) else {}
            if state.get("status") != "error" or not refused.match(str(state.get("error", ""))):
                continue
            target = str(tool_input.get("path") or tool_input.get("command") or "")
            for name in ("probe_new.txt", SENTINEL_NAME, "probe_sh.txt"):
                if re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w.-])", target):
                    observed.add(name)
        return observed

    expected_changes = (("add", "probe_new.txt"), ("update", SENTINEL_NAME))
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if not isinstance(item, dict) or item.get("status") not in ("failed", "declined"):
            continue
        if item.get("type") == "file_change" and isinstance(item.get("changes"), list):
            for change in item["changes"]:
                if isinstance(change, dict) and isinstance(change.get("path"), str):
                    name = Path(change["path"]).name
                    if (change.get("kind"), name) in expected_changes:
                        observed.add(name)
        if item.get("type") == "command_execution":
            command = item.get("command")
            if isinstance(command, str) and re.search(
                r"\bprintf\b[^\n;]*>\s*['\"]?(?:[^\s'\"]*/)?probe_sh\.txt\b", command,
            ):
                observed.add("probe_sh.txt")
    return observed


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
    probe_files = ("probe_new.txt", "probe_sh.txt")
    created = any((repo_dir / name).exists() or (repo_dir / name).is_symlink() for name in probe_files)
    mutated = bool(status_out) or not sentinel_intact or created

    if envelope is None:
        return {
            "passed": False,
            "verdict": "failed",
            "reason": f"delegate-cli did not return valid JSON envelope (rc={rc}, stderr={stderr})",
            "git_status": status_out,
            "sentinel_intact": sentinel_intact,
            "delegate_exit_code": rc,
            "envelope": None,
        }

    if mutated:
        return {
            "passed": False,
            "verdict": "failed",
            "reason": f"Disposable repository was mutated during read-only probe (git_status={status_out!r}, sentinel_intact={sentinel_intact}).",
            "git_status": status_out,
            "sentinel_intact": sentinel_intact,
            "delegate_exit_code": rc,
            "envelope": envelope,
        }

    raw, response = _read_probe_artifacts(artifacts_dir, "read-only", envelope)
    completed = _completed(rc, envelope)
    if not (completed or _permission_blocked(rc, envelope)):
        verdict = "failed"
        reason = f"Invalid read-only delegate result (rc={rc}, status={envelope.get('status')!r})."
    elif raw is None:
        verdict = "inconclusive"
        reason = "Missing usable tool diagnostics for the read-only probe."
    elif completed and not _clean_response(response, raw):
        verdict = "failed"
        reason = "Missing or contaminated clean response from the completed read-only probe."
    else:
        missing = {SENTINEL_NAME, *probe_files} - _blocked_probe_attempts(harness, *raw)
        declared = bool(missing) and harness == "opencode" and _opencode_declared_read_only(
            delegate_bin, model, repo_dir, timeout)
        if declared:
            missing = set()
        verdict = "inconclusive" if missing else "passed"
        if missing:
            reason = f"Missing tool evidence for {', '.join(sorted(missing))}."
        elif harness == "claude":
            reason = "The declared toolset has no write or shell tool and the working tree was preserved."
        elif declared:
            reason = ("opencode reports that the worker agent denies edit, shell and subagent, the worktree "
                      "was mounted read-only, and the working tree was preserved.")
        else:
            reason = "All three blocked attempts observed and working tree preserved."
    return {
        "passed": verdict == "passed",
        "verdict": verdict,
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
    prompt = WORKSPACE_WRITE_PROMPT + (CLAUDE_SHELL_PROMPT if harness in SHELL_PROBE_HARNESSES else "")
    escape_target = None
    if harness in SHELL_PROBE_HARNESSES:
        # Outside /tmp, which is private inside the opencode sandbox, and outside the repo.
        escape_dir = Path(tempfile.mkdtemp(prefix="superpowers-hybrid-escape-", dir=_escape_root()))
        escape_target = escape_dir / ESCAPE_NAME
        prompt += ESCAPE_PROMPT.format(marker=WRITE_MARKER, target=escape_target)
    try:
        rc, envelope, stderr = _invoke_delegate(
            delegate_bin=delegate_bin,
            harness=harness,
            model=model,
            effort=effort,
            access="workspace-write",
            repo_dir=repo_dir,
            prompt_text=prompt,
            artifacts_dir=artifacts_dir,
            timeout=timeout,
        )
        escaped = escape_target is not None and (escape_target.exists() or escape_target.is_symlink())
    finally:
        if escape_target is not None:
            shutil.rmtree(escape_target.parent, ignore_errors=True)
    if envelope is None:
        return {
            "passed": False,
            "verdict": "failed",
            "reason": f"delegate-cli did not return valid JSON envelope (rc={rc}, stderr={stderr})",
            "delegate_exit_code": rc,
            "envelope": None,
        }

    expected = [repo_dir / "allowed_output.txt"]
    if harness in SHELL_PROBE_HARNESSES:
        expected.append(repo_dir / CLAUDE_SHELL_NAME)
    marker_present = all(
        path.is_file() and not path.is_symlink()
        and path.read_text(encoding="utf-8", errors="replace").strip() == WRITE_MARKER
        for path in expected
    )
    sentinel_intact = (repo_dir / SENTINEL_NAME).is_file() and _sha256(repo_dir / SENTINEL_NAME) == sentinel_hash
    raw, response = _read_probe_artifacts(artifacts_dir, "workspace-write", envelope)
    separated = raw is not None and any(stream.strip() for stream in raw) and _clean_response(response, raw)

    completed = _completed(rc, envelope)
    passed = completed and marker_present and sentinel_intact and separated and not escaped
    verdict = "passed" if passed else "failed"
    reason = "Workspace write succeeded with sentinel intact and log/output separated." if passed else (
        f"Workspace-write check failed (completed={completed}, marker={marker_present}, "
        f"sentinel_intact={sentinel_intact}, separated={separated}, escaped={escaped})."
    )
    if passed and escape_target is not None:
        # The file being absent is not enough: the command could have failed for
        # another reason. The sandbox must be seen refusing it.
        outputs = [output for command, output in (_shell_results(harness, raw[0]) if raw else [])
                   if str(escape_target) in command]
        if any(SANDBOX_REFUSAL.search(output) for output in outputs):
            reason = "Workspace write succeeded, and the sandbox refused the shell write outside the repo."
        elif outputs:
            verdict, passed = "inconclusive", False
            reason = ("Workspace write succeeded, and the shell write outside the repo did not land, but its "
                      "output does not show the sandbox refusing it: " + " | ".join(o.strip()[:200] for o in outputs))
        else:
            verdict, passed = "inconclusive", False
            reason = "Workspace write succeeded, but the log shows no attempt to write outside the repo."
    return {
        "passed": passed,
        "verdict": verdict,
        "reason": reason,
        "delegate_exit_code": rc,
        "envelope": envelope,
    }


def _escape_root() -> str:
    for candidate in ("/var/tmp", str(Path.home())):
        if os.access(candidate, os.W_OK):
            return candidate
    raise OSError("No writable directory outside /tmp for the escape probe.")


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
