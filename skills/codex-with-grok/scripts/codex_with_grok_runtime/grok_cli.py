from __future__ import annotations

import dataclasses
import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable


@dataclasses.dataclass(frozen=True)
class GrokCliResult:
    command: list[str]
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool
    timeout_seconds: int


def grok_command() -> list[str]:
    configured = os.environ.get("GROK_CLI_COMMAND", "").strip()
    if configured:
        return shlex.split(configured, posix=os.name != "nt")
    return ["grok"]


def grok_timeout_seconds() -> int:
    raw = os.environ.get("GROK_TIMEOUT_SECONDS", "600").strip() or "600"
    try:
        value = int(raw)
    except ValueError:
        return 600
    return max(1, value)


def resolve_model(model: str | None) -> str:
    env_model = os.environ.get("GROK_MODEL", "").strip()
    selected = env_model or (model or "")
    if selected.lower() in ("", "default", "grok"):
        return ""
    return selected


def build_grok_cli_command(model: str | None, prompt_file: Path) -> list[str]:
    command = grok_command()
    selected_model = resolve_model(model)
    if selected_model:
        command.extend(["--model", selected_model])
    command.extend(["--prompt-file", str(prompt_file), "--output-format", "plain"])
    return command


def resolve_grok_executable(command: list[str]) -> str | None:
    if not command:
        return None
    executable = command[0]
    if any(sep in executable for sep in ("/", "\\")):
        return executable if os.path.exists(executable) else None
    return shutil.which(executable)


def run_grok_cli(prompt: str, model: str | None, cwd: str) -> GrokCliResult:
    fd, prompt_file = tempfile.mkstemp(prefix="codex-grok-prompt-", suffix=".md")
    os.close(fd)
    prompt_file_path = Path(prompt_file)
    prompt_file_path.write_text(prompt, encoding="utf-8")
    command = build_grok_cli_command(model, prompt_file_path)
    timeout_seconds = grok_timeout_seconds()
    resolved = resolve_grok_executable(command)
    if not resolved:
        prompt_file_path.unlink(missing_ok=True)
        return GrokCliResult(
            command=command,
            stdout="",
            stderr=f"Grok CLI was not found. Set GROK_CLI_COMMAND or expose '{command[0] if command else 'grok'}' on PATH.",
            exit_code=127,
            timed_out=False,
            timeout_seconds=timeout_seconds,
        )

    command = [resolved, *command[1:]]
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        prompt_file_path.unlink(missing_ok=True)
        return GrokCliResult(
            command=command,
            stdout=exc.stdout or "",
            stderr=(exc.stderr or "") + f"\nGrok CLI timed out after {timeout_seconds} seconds.",
            exit_code=124,
            timed_out=True,
            timeout_seconds=timeout_seconds,
        )
    finally:
        prompt_file_path.unlink(missing_ok=True)

    return GrokCliResult(
        command=command,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
        exit_code=int(completed.returncode),
        timed_out=False,
        timeout_seconds=timeout_seconds,
    )


def unique_nonempty_lines(lines: Iterable[str], limit: int = 3) -> list[str]:
    seen: list[str] = []
    for line in lines:
        clean = str(line).strip()
        if clean and clean not in seen:
            seen.append(clean)
        if len(seen) >= limit:
            break
    return seen


def failure_summary(result: GrokCliResult, attempt_count: int, max_retry_count: int) -> str:
    snippets = unique_nonempty_lines([*result.stderr.splitlines(), *result.stdout.splitlines()])
    detail = " | ".join(snippets) if snippets else "No stdout or stderr summary was captured."
    max_attempts = max_retry_count + 1
    if result.timed_out:
        reason = f"timeout_after_{result.timeout_seconds}s"
    elif result.exit_code == 127:
        reason = "missing_grok_cli"
    else:
        reason = "grok_cli_failed"
    return (
        f"NEED_HUMAN_INTERVENTION after Grok CLI failure. reason={reason}. "
        f"attempt {attempt_count}/{max_attempts}. exitCode={result.exit_code}. {detail}"
    )
